# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Bounded OCR of explicitly queued new moving live segments, separate from SD jobs."""
import asyncio
from contextlib import nullcontext
from datetime import datetime, timedelta, timezone
import hashlib
import json
import math
from pathlib import Path
import re
import sqlite3

from localcamhub_app.plates import plate_backfill
from localcamhub_app.plates import plate_secondpass
from localcamhub_app.server.video_engine import KillJob


class Revoked(ValueError):
    pass


# Frames past the catalog end but within this margin are skipped, not fatal
# (measured on real SD clips: files 1-8 s longer than their catalog entry).
CATALOG_TOLERANCE = timedelta(seconds=30)


class _Engine:
    # Reuse the established decoder, worker protocol and cancellation/drain code.
    worker = plate_backfill.Backfill.worker
    decode = plate_backfill.Backfill.decode
    analysis_spec = plate_backfill.Backfill.analysis_spec
    check_analysis_spec = plate_backfill.Backfill.check_analysis_spec
    record_frame = plate_backfill.Backfill.record_frame
    cleanup_ocr_processes = plate_backfill.Backfill.cleanup_ocr_processes

    def __init__(self, recognition, permit):
        self.recognition = recognition
        self.archive = recognition.archive
        self.base = recognition.base
        self.ocr_permit = permit
        self.process = self.decoder = None
        self.job = KillJob()
        self.worker_capabilities = {}
        self.worker_engine = ''
        self.decoder_native = False
        self.historical_detail = True
        self.cancelled = self.stopping = False


class LivePostprocess:
    def __init__(self, recognition):
        self.recognition = recognition
        self.archive = recognition.archive
        self.permit = recognition.backfill.ocr_permit
        self.queue = asyncio.Queue(maxsize=8)
        self.identities = set()
        self.sd_admissions = {}
        self.sd_available = self.archive is not None and hasattr(self.archive, "sd_postprocess_file")
        self.histories = {}
        self.closed = False
        self.task = None
        self.active = None
        self.available = False
        self.stats = dict(processed=0, frames=0, readings_saved=0, errors=0, skipped=0, sd_files=0, live_files=0, sd_frames=0, live_frames=0, sd_readings_saved=0, live_readings_saved=0, frames_beyond_catalog=0)
        self.message = 'Post-elaborazione delle nuove registrazioni.'
        self.engine_factory = _Engine
        if self.archive is None:
            self.message = 'Archivio non disponibile: post-elaborazione disattivata.'
            return
        try:
            with self.database() as db:
                db.execute('CREATE TABLE IF NOT EXISTS plate_live_ocr_queue (id TEXT PRIMARY KEY,channel TEXT NOT NULL,signature TEXT NOT NULL,status TEXT NOT NULL,attempts INTEGER NOT NULL DEFAULT 0,error TEXT NOT NULL DEFAULT \'\',created_at TEXT NOT NULL)')
                db.execute('CREATE TABLE IF NOT EXISTS plate_live_ocr_done (id TEXT NOT NULL,channel TEXT NOT NULL,signature TEXT NOT NULL,profile TEXT NOT NULL,completed_at TEXT NOT NULL,frames INTEGER NOT NULL,PRIMARY KEY(id,channel,signature))')
            if self.sd_available:
                with self.database() as db:
                    db.execute("CREATE TABLE IF NOT EXISTS plate_sd_ocr_queue (id TEXT PRIMARY KEY,channel TEXT NOT NULL,signature TEXT NOT NULL,status TEXT NOT NULL,attempts INTEGER NOT NULL DEFAULT 0,error TEXT NOT NULL DEFAULT '',created_at TEXT NOT NULL)")
                    db.execute('CREATE TABLE IF NOT EXISTS plate_sd_ocr_done (id TEXT NOT NULL,channel TEXT NOT NULL,signature TEXT NOT NULL,profile TEXT NOT NULL,completed_at TEXT NOT NULL,frames INTEGER NOT NULL,PRIMARY KEY(id,channel,signature))')
            self.available = True
            self.collect()
            self.restore()
        except (OSError, ValueError, sqlite3.Error):
            self.stats['errors'] += 1
            self.message = 'Coda di post-elaborazione non disponibile: i video sono conservati.'

    def database(self):
        # Submission runs on the event loop: never wait ten seconds for SQLite.
        class Database:
            def __enter__(inner):
                inner.db = sqlite3.connect(self.recognition.db, timeout=.1)
                try:
                    inner.db.execute('PRAGMA busy_timeout=100')
                    inner.db.__enter__()
                except BaseException:
                    inner.db.close()
                    raise
                return inner.db
            def __exit__(inner, *error):
                try:
                    return inner.db.__exit__(*error)
                finally:
                    inner.db.close()
        return Database()

    def public(self):
        return {**self.stats, 'files':self.stats['processed'], 'pending': self.queue.qsize(), 'active': self.active is not None, 'running': self.active is not None,
                'message': self.message, 'active_source': self.active.get('origin','live') if self.active is not None else ''}

    def note_skipped(self, name):
        camera = self.recognition.config.get('cameras', {}).get(name, {})
        if camera.get('enabled') is True and camera.get('postprocess_motion') is True:
            self.stats['skipped'] += 1
            self.message = 'Segmenti non analizzati per carico o movimento incerto; i filmati sono conservati.'

    @staticmethod
    def tables(origin='live'):
        if origin not in ('live','sd'):raise Revoked('Origine video non valida.')
        return ('plate_sd_ocr_queue','plate_sd_ocr_done') if origin=='sd' else ('plate_live_ocr_queue','plate_live_ocr_done')

    def history_key(self,item):
        return 'sd:'+item['name'] if item.get('origin')=='sd' else item['name']

    @staticmethod
    def sd_name(camera,event):
        explicit=event.get('lens')
        match=re.fullmatch(r'NativeRecording_(\d+)',str(event.get('token','')))
        lens=str(explicit) if explicit is not None else match[1] if match else '1'
        return 'cam-ip-'+camera+'-'+lens

    async def admit_sd(self,ident,camera,event):
        # Reserve one of the eight pending credits before SDK transfer; no lease
        # is held while waiting. Live submissions respect these reserved credits.
        lens=self.archive.periodic_lens(camera,event)
        if lens is None:
            self.stats['skipped']+=1;self.message='Video SD conservato senza OCR: obiettivo non identificato.'
            return None
        name='cam-ip-'+camera+'-'+lens
        while True:
            if self.closed or not self.available or self.archive.stop.is_set() or not self.archive.sd_selected(camera):return False
            try:signature=self.signature(name,'sd')
            except Revoked:return None  # Download remains useful without OCR consent.
            if self.queue.qsize()+len(self.sd_admissions)<8:
                self.sd_admissions[ident]={'name':name,'signature':signature}
                return True
            await asyncio.sleep(.1)

    def abandon_sd(self,ident):
        self.sd_admissions.pop(ident,None)

    def submit_sd(self,ident,camera,event,path,lease):
        admission=self.sd_admissions.pop(ident,None)
        if admission is None:
            self.archive.release_read_lease(lease)
            return False
        return self.submit(admission['name'],ident,lease,origin='sd',expected_signature=admission['signature'])

    def signature(self, name, origin='live'):
        config = self.recognition.config
        camera = config.get('cameras', {}).get(name, {})
        if camera.get('enabled') is not True or (origin=='live' and camera.get('postprocess_motion') is not True) or (origin=='sd' and (not self.sd_available or name not in self.recognition.sd_postprocess_channels())):
            raise Revoked('Post-elaborazione disattivata.')
        payload = {key: config[key] for key in ('interval', 'confidence', 'confirmations', 'retention_days')}
        payload.update(channel=name, roi=camera['roi'], directory=str(Path(self.archive.config['directory']).resolve()))
        if origin=='sd':payload['origin']='sd'
        return hashlib.sha256(json.dumps(payload, sort_keys=True, separators=(',', ':')).encode()).hexdigest()

    def record(self, item):
        if self.closed or self.signature(item['name'],item.get('origin','live')) != item['signature']:
            raise Revoked('Impostazioni cambiate.')
        record = (self.archive.sd_postprocess_file if item.get('origin')=='sd' else self.archive.motion_file)(item['ident'])
        if not record:
            raise Revoked('Video non disponibile.')
        path, camera, start, end, lens = record
        if item['name'] != 'cam-ip-' + camera + '-' + str(lens):
            raise Revoked('Canale video cambiato.')
        first, last = plate_secondpass.instant(start), plate_secondpass.instant(end)
        cutoff = self.recognition.retention_cutoff()
        if first >= last or last < cutoff or first > datetime.now(timezone.utc) + timedelta(minutes=2):
            raise Revoked('Intervallo video non disponibile.')
        with self.archive.storage_lock:
            if self.archive.read_leases.get(item['lease']) != item['ident']:
                raise Revoked('Protezione video non disponibile.')
        return path, camera, first, last, str(lens)

    def release(self, item):
        self.archive.release_read_lease(item['lease'])
        self.identities.discard(item['ident'])

    def drop(self, ident, origin='live'):
        queue,_=self.tables(origin)
        with self.database() as db:
            db.execute(f'DELETE FROM {queue} WHERE id=?', (ident,))

    def restore(self):
        records=[]
        with self.database() as db:
            for origin in (('live','sd') if self.sd_available else ('live',)):
                queue,_=self.tables(origin)
                records.extend((row,origin) for row in db.execute(f"SELECT id,channel,signature,status,attempts,created_at FROM {queue} WHERE status IN ('pending','running') ORDER BY rowid").fetchmany(129))
        for row,origin in sorted(records,key=lambda pair:pair[0][-1]):
            ident,name,signature,status,attempts,_=row;lease=None
            try:
                if self.queue.full() or not re.fullmatch('[a-f0-9]{64}',ident) or type(attempts) is not int:raise Revoked('Coda oltre limite.')
                lease=self.archive.acquire_read_lease(ident)
                item=dict(ident=ident,name=name,signature=signature,lease=lease,attempts=0,origin=origin,sd_revision=getattr(self.archive,'sd_revision',0))
                self.record(item)
                queue,_=self.tables(origin)
                with self.database() as db:db.execute(f"UPDATE {queue} SET status='pending',attempts=0,error='' WHERE id=?",(ident,))
                self.identities.add(ident);self.queue.put_nowait(item);lease=None
            except (OSError,ValueError,sqlite3.Error):
                self.stats['skipped']+=1
                try:self.drop(ident,origin)
                except sqlite3.Error:pass
            finally:
                if lease:self.archive.release_read_lease(lease)

    def submit(self, name, ident, lease, *, origin='live', expected_signature=None):
        if self.archive is None:
            self.stats['skipped']+=1;return False
        item=dict(ident=ident,name=name,lease=lease,attempts=0,origin=origin,sd_revision=getattr(self.archive,'sd_revision',0))
        try:
            if not self.available or self.closed or self.queue.qsize()+len(self.sd_admissions)>=8 or ident in self.identities or not re.fullmatch('[a-f0-9]{64}',ident or ''):raise Revoked('Coda non disponibile.')
            item['signature']=self.signature(name,origin)
            if expected_signature is not None and expected_signature!=item['signature']:raise Revoked('Impostazioni cambiate durante la copia.')
            with self.archive.storage_lock:
                if self.archive.read_leases.get(lease)!=ident:raise Revoked('Protezione video non disponibile.')
            queue,done=self.tables(origin)
            with self.database() as db:
                if db.execute(f'SELECT 1 FROM {done} WHERE id=? AND channel=? AND signature=?',(ident,name,item['signature'])).fetchone():raise Revoked('Video gia analizzato.')
                db.execute(f"INSERT OR REPLACE INTO {queue} VALUES (?,?,?,'pending',0,'',?)",(ident,name,item['signature'],datetime.now(timezone.utc).isoformat(timespec='seconds')))
            self.identities.add(ident);self.queue.put_nowait(item);return True
        except (OSError,ValueError,sqlite3.Error,asyncio.QueueFull):
            self.archive.release_read_lease(lease);self.stats['skipped']+=1
            self.message='Alcuni video non accodati: verificare attivazione e carico. I filmati sono conservati.'
            return False

    def collect(self):
        cutoff=self.recognition.retention_cutoff().isoformat(timespec='seconds')
        with self.database() as db:
            for origin in (('live','sd') if self.sd_available else ('live',)):
                queue,done=self.tables(origin)
                db.execute(f'DELETE FROM {done} WHERE rowid IN (SELECT rowid FROM {done} WHERE julianday(completed_at)<julianday(?) LIMIT 128)',(cutoff,))
                db.execute(f"DELETE FROM {queue} WHERE rowid IN (SELECT rowid FROM {queue} WHERE status='error' AND julianday(created_at)<julianday(?) LIMIT 128)",(cutoff,))

    def history(self, item, first, spec, revision):
        key=self.history_key(item)
        previous = self.histories.get(key)
        last = previous.get('_last_frame') if previous else None
        if previous is None or previous.get('analysis_pass') != spec.pass_token or previous.get('live_config_revision') != revision or (item.get('origin')=='sd' and previous.get('sd_config_revision')!=item['sd_revision']) or last is None or first < previous['_start'] or (first - last).total_seconds() >= 15:
            previous = {}
        previous.update(source=item['ident'], analysis_pass=spec.pass_token, analysis_engine=getattr(spec, 'engine', ''),
                        live_postprocess=True, live_config_revision=revision, _start=first)
        if item.get('origin')=='sd':
            previous.pop('live_postprocess',None);previous.update(sd_postprocess=True,sd_config_revision=item['sd_revision'])
        self.histories[key] = previous
        if len(self.histories) > 64:
            oldest = next(iter(self.histories))
            if oldest != key:
                self.histories.pop(oldest)
        return previous

    def check(self, item, revision):
        if self.closed or getattr(self.recognition, 'config_revision', 0) != revision or self.signature(item['name'],item.get('origin','live')) != item['signature']:
            raise Revoked('Post-elaborazione revocata o modificata.')
        if item.get('origin')=='sd' and (self.archive.stop.is_set() or getattr(self.archive,'sd_revision',0)!=item['sd_revision']):raise Revoked('Recupero periodico modificato.')

    def completed(self, item, revision, spec, frames):
        lock=getattr(self.recognition,'config_lock',None)
        sdlock=getattr(self.archive,'config_lock',None) if item.get('origin')=='sd' else None
        with lock if lock is not None else nullcontext():
            with sdlock if sdlock is not None else nullcontext():
                self.check(item,revision)
                queue,done=self.tables(item.get('origin','live'))
                with self.database() as db:
                    db.execute(f'INSERT OR IGNORE INTO {done} VALUES (?,?,?,?,?,?)',(item['ident'],item['name'],item['signature'],spec.pass_token,datetime.now(timezone.utc).isoformat(timespec='seconds'),frames))
                    db.execute(f'DELETE FROM {queue} WHERE id=?',(item['ident'],))
        try:self.collect()
        except (OSError,sqlite3.Error):self.stats['errors']+=1

    async def process(self, item):
        engine = None
        decoder = None
        cleaned = False
        async def close_engine():
            nonlocal cleaned
            if engine is None or cleaned:
                return
            cleaned = True
            try:
                await engine.cleanup_ocr_processes()
            finally:
                engine.job.close()
        # Low-priority permit covers every worker/decoder/late record-thread action.
        async with self.permit.hold('ordinary' if item.get('origin')=='sd' else 'replay'):
            try:
                path, camera, first, last, lens = await asyncio.to_thread(self.record, item)
                revision = getattr(self.recognition, 'config_revision', 0)
                self.check(item, revision)
                engine = self.engine_factory(self.recognition, self.permit)
                await engine.worker()
                self.check(item, revision)
                spec = engine.analysis_spec(item['name'], self.recognition.config)
                if spec.profile != plate_secondpass.DETAIL:raise ValueError('Motore OCR dettagliato non disponibile.')
                history = self.history(item, first, spec, revision)
                frames = 0
                detail_ok = True
                decoder = engine.decode(path).__aiter__()
                while True:
                    self.check(item, revision)
                    engine.check_analysis_spec(item['name'], spec)
                    try:
                        offset, image = await decoder.__anext__()
                    except StopAsyncIteration:
                        break
                    self.check(item, revision)
                    if type(offset) not in (int,float) or not math.isfinite(offset) or offset<0:raise ValueError('Orario fotogramma non valido.')
                    when = first + timedelta(seconds=offset)
                    if when >= last:
                        # FFmpeg decodes as many frames as the file holds: on SD
                        # clips 1-8 s longer than their catalog entry (and on a frame
                        # landing exactly on the end) the last instants fall outside
                        # the verified interval. They are neither analysed nor
                        # recorded, the decoder still runs to EOF and certifies the
                        # rest. A grossly longer file stays an error.
                        if when >= last + CATALOG_TOLERANCE:
                            raise ValueError('Fotogramma oltre intervallo.')
                        self.stats['frames_beyond_catalog'] += 1
                        continue
                    body, image = await asyncio.to_thread(plate_backfill.frame_body, image, spec.roi, native=getattr(engine, 'decoder_native', False),
                                                          detail=spec.profile == plate_secondpass.DETAIL, debug=engine.worker_capabilities.get('_debug_metrics') is True)
                    engine.process.stdin.write(json.dumps(body).encode() + b'\n')
                    await engine.process.stdin.drain()
                    result = json.loads(await asyncio.wait_for(engine.process.stdout.readline(), 30))
                    if not isinstance(result, dict) or 'error' in result or not isinstance(result.get('items'), list) or len(result['items']) > 32 or any(not isinstance(row, dict) for row in result['items']):
                        raise ValueError('Risposta OCR non valida.')
                    if spec.profile == plate_secondpass.DETAIL:
                        metrics = result.get('metrics')
                        if engine.worker_capabilities.get('_debug_metrics') is not True or not isinstance(metrics, dict):
                            detail_ok = False
                        elif type(metrics.get('detector_calls')) is not int or metrics['detector_calls'] != 5 or type(metrics.get('ocr_calls', 0)) is not int or not 0 <= metrics.get('ocr_calls', 0) <= 32 or any(type(metrics.get(key, 0)) is not int or metrics.get(key, 0) != 0 for key in ('detail_pass_errors', 'detail_ocr_errors')):
                            detail_ok = False
                    self.check(item, revision)
                    engine.check_analysis_spec(item['name'], spec)
                    previous = history.get('_last_frame')
                    if previous is None or when > previous:
                        counter = 'historical_saved:' + item['name']
                        before = getattr(self.recognition, 'metrics', {}).get(counter, 0)
                        await engine.record_frame(item['name'], result['items'], when.isoformat(timespec='seconds'), history, image)
                        new_readings = max(0, getattr(self.recognition, 'metrics', {}).get(counter, 0) - before)
                        self.stats['readings_saved'] += new_readings
                        self.stats['sd_readings_saved' if item.get('origin')=='sd' else 'live_readings_saved'] += new_readings
                        history['_last_frame'] = when
                    self.check(item, revision)
                    frames += 1
                    self.stats['frames'] += 1
                    self.stats['sd_frames' if item.get('origin')=='sd' else 'live_frames'] += 1
                closing_decoder, decoder = decoder, None
                await closing_decoder.aclose()
                self.check(item, revision)
                engine.check_analysis_spec(item['name'], spec)
                if not frames or not detail_ok:
                    raise ValueError('EOF o versione OCR non certificati.')
                # Cleanup is part of certification, not merely post-commit work.
                await close_engine()
                self.check(item, revision)
                await asyncio.to_thread(self.completed, item, revision, spec, frames)
                self.stats['processed'] += 1
                self.stats['sd_files' if item.get('origin')=='sd' else 'live_files'] += 1
                self.message = 'Post-elaborazione delle nuove registrazioni attiva.'
            except BaseException:
                self.histories.pop(self.history_key(item), None)
                raise
            finally:
                if engine is not None:
                    try:
                        if decoder is not None:
                            await decoder.aclose()
                    finally:
                        await close_engine()

    async def run(self):
        self.task = asyncio.current_task()
        if self.archive is None or not self.available:
            self.closed = True
            return
        try:
            while not self.closed and not self.archive.stop.is_set():
                try:
                    item = await asyncio.wait_for(self.queue.get(), 1)
                except asyncio.TimeoutError:
                    continue
                self.active = item
                release = True
                try:
                    await asyncio.to_thread(self.set_running, item)
                    await self.process(item)
                except asyncio.CancelledError:
                    await asyncio.to_thread(self.set_pending, item)
                    raise
                except Revoked:
                    self.stats['skipped'] += 1
                    try:
                        await asyncio.to_thread(self.drop, item['ident'],item.get('origin','live'))
                    except (OSError, sqlite3.Error):
                        self.stats['errors'] += 1
                except Exception as error:
                    self.stats['errors'] += 1
                    self.message = 'Un video non e stato analizzato: il filmato e conservato.'
                    item['attempts'] += 1
                    try:
                        self.record(item)
                        retry = item['attempts'] < 2 and not self.queue.full() and not self.closed
                    except (OSError, ValueError, sqlite3.Error):
                        retry = False
                    try:
                        await asyncio.to_thread(self.set_failure, item, retry, type(error).__name__)
                    except (OSError, sqlite3.Error):
                        retry = False
                        self.stats['errors'] += 1
                    if retry:
                        self.queue.put_nowait(item)
                        release = False
                finally:
                    if release:
                        self.release(item)
                    self.active = None
                    self.queue.task_done()
        finally:
            self.closed = True
            self.sd_admissions.clear()
            while not self.queue.empty():
                self.release(self.queue.get_nowait())
                self.queue.task_done()
            self.histories.clear()

    def set_running(self, item):
        queue,_=self.tables(item.get('origin','live'))
        with self.database() as db:db.execute(f"UPDATE {queue} SET status='running' WHERE id=?",(item['ident'],))

    def set_pending(self, item):
        try:
            queue,_=self.tables(item.get('origin','live'))
            with self.database() as db:db.execute(f"UPDATE {queue} SET status='pending' WHERE id=?",(item['ident'],))
        except sqlite3.Error:pass

    def set_failure(self, item, retry, error):
        queue,_=self.tables(item.get('origin','live'))
        with self.database() as db:db.execute(f'UPDATE {queue} SET status=?,attempts=?,error=? WHERE id=?',('pending' if retry else 'error',item['attempts'],error,item['ident']))

    async def close(self):
        self.closed = True
        self.sd_admissions.clear()
        if self.task is not None and self.task is not asyncio.current_task() and not self.task.done():
            self.task.cancel()
            await asyncio.gather(self.task, return_exceptions=True)
        while not self.queue.empty():
            self.release(self.queue.get_nowait())
            self.queue.task_done()
        self.histories.clear()
