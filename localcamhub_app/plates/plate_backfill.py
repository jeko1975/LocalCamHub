# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Bounded SD replay through the managed archive, one camera and clip at a time."""
import asyncio
import copy
from dataclasses import dataclass
from localcamhub_app.plates import plate_secondpass
from localcamhub_app.server.archive_maintenance import Maintenance
from localcamhub_app.plates.plate_replay_permit import HistoricalPermit
import base64
from datetime import datetime,timezone,timedelta
import hashlib
import json
import math
import logging
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import time
import uuid
from localcamhub_app.cameras import ip_cameras
from localcamhub_app.plates import plate_frame_prep
from localcamhub_app.cameras.stream_recordings import stop_process
from localcamhub_app.server.video_engine import KillJob

LOG=logging.getLogger('localcamhub.plate_backfill')
ACTIVE={'queued','running','waiting','interrupted'}
PROGRESS_POLL_SECONDS=5
REDUCED_FRAME_LIMIT=3*1024**2
# A worker declaring `image_hr` gets the native frame too (4K cameras): FFmpeg no
# longer scales, the server reduces each frame to 1920 px for detector and saved
# images, the worker reads the plate pixels from the native copy.
NATIVE_FRAME_LIMIT=plate_frame_prep.NATIVE_JPEG_BYTES
WORKER_LINE_LIMIT=24*1024**2
PIPELINE_NATIVE='native-hr-v1'
PIPELINE_REDUCED='reduced-1920-v1'
# Server-side reading rule bound to the engine fingerprint (plate_recognition.reading_score).
SCORING='ocr-weakest-char-v1'
_MODEL_HASHES={}


def worker_capabilities(ready):
    caps=ready.get('capabilities',{}) if isinstance(ready,dict) else {}
    return {name:True for name in ('_historical_detail','_debug_metrics','alternatives','image_hr') if isinstance(caps,dict) and caps.get(name) is True}


def _file_hash(path):
    try:
        stat=path.stat()
        if not path.is_file() or path.is_symlink():return None
    except OSError:return None
    key=(str(path),stat.st_size,stat.st_mtime_ns)
    if key not in _MODEL_HASHES:
        digest=hashlib.sha256()
        with path.open('rb') as source:
            for block in iter(lambda:source.read(1024**2),b''):digest.update(block)
        if len(_MODEL_HASHES)>32:_MODEL_HASHES.clear()
        _MODEL_HASHES[key]=digest.hexdigest()
    return _MODEL_HASHES[key]


def engine_fingerprint(models,ready,capabilities):
    """What decides the readings beyond plate_recognition.json, as 64 hex.

    Worker models and threshold (`ready.engine`), worker.json, the bytes of the
    model files, the frame pipeline and the server reading rule. An old worker
    (no `engine`, no `image_hr`) gets '' so that its historical hashes stay valid.
    """
    engine=ready.get('engine') if isinstance(ready,dict) else None
    names=('detector','ocr','ocr_config')
    valid=isinstance(engine,dict) and set(engine)<=set(names)|{'detector_threshold'} and all(isinstance(engine.get(key),str) and engine[key]==Path(engine[key]).name and engine[key] not in ('','.','..') for key in names) and type(engine.get('detector_threshold')) in (int,float) and math.isfinite(engine['detector_threshold'])
    native=capabilities.get('image_hr') is True
    if not valid and not native:return ''
    models=Path(models);files={}
    if valid:
        for key,kind in zip(names,('detector','ocr','ocr')):files[key]=_file_hash(models/kind/engine[key])
    payload={'schema':1,'pipeline':PIPELINE_NATIVE if native else PIPELINE_REDUCED,'scoring':SCORING,'engine':engine if valid else None,'alternatives':capabilities.get('alternatives') is True,'files':files,'worker_json':_file_hash(models/'worker.json')}
    return hashlib.sha256(json.dumps(payload,sort_keys=True,separators=(',',':')).encode()).hexdigest()


def frame_body(image,roi,*,native,detail=False,debug=False):
    """Worker request and the JPEG to save for one decoded frame.

    With `native` the frame comes from FFmpeg at full resolution: the reduced
    copy (<=1920 px) is both `image` and the saved full frame (3 MB limit), the
    native copy goes in `image_hr` only when it adds pixels."""
    hr=None
    if native:image,hr=plate_frame_prep.native_pair(image)
    elif len(image)>REDUCED_FRAME_LIMIT:raise ValueError('Fotogramma oltre limite.')
    body={'image':base64.b64encode(image).decode(),'roi':list(roi)}
    if hr is not None:body['image_hr']=base64.b64encode(hr).decode()
    if detail:body['_historical_detail']=True
    if debug:body['_debug_metrics']=True
    return body,image

@dataclass(frozen=True)
class ProcessOutcome:
    status:str
    reached_eof:bool=False
    frames:int=0
    errors:int=0
    spec:object=None
    detail_partial:bool=False
    attempted_spec:object=None
    version_recorded:bool=False

class ReplayCancelled(Exception):pass


class PostprocessQueue:
    """One consumer and one pending file; ACK means processing has started."""
    def __init__(self,archive,process,stopped,failed):
        self.archive=archive;self.process=process;self.stopped=stopped;self.failed=failed
        self.queue=asyncio.Queue(maxsize=1);self.fatal=None;self.wait_seconds=0.0
        self.task=asyncio.create_task(self.consume())
    def release(self,item):
        self.archive.release_read_lease(item['lease'])
        if not item['started'].done():item['started'].set_result(False)
    def abandon(self,item):
        if not item['started'].done() or not item['started'].result():self.release(item)
    def discard_pending(self):
        while True:
            try:item=self.queue.get_nowait()
            except asyncio.QueueEmpty:break
            if item is not None:self.release(item)
            self.queue.task_done()
    async def submit(self,ident,camera,event,path,lease):
        item={'ident':ident,'camera':camera,'event':event,'path':path,'lease':lease,'started':asyncio.get_running_loop().create_future()}
        began=time.monotonic()
        if self.stopped() or self.task.done():self.release(item);return False
        put=asyncio.create_task(self.queue.put(item))
        try:
            await asyncio.wait({put,self.task},return_when=asyncio.FIRST_COMPLETED)
            if self.task.done():
                put.cancel();await asyncio.gather(put,return_exceptions=True)
                self.discard_pending();self.release(item);return False
            await put
            await asyncio.wait({item['started'],self.task},return_when=asyncio.FIRST_COMPLETED)
            if not item['started'].done():self.release(item);return False
            return bool(item['started'].result())
        except BaseException:
            put.cancel();await asyncio.gather(put,return_exceptions=True)
            self.abandon(item);raise
        finally:self.wait_seconds+=time.monotonic()-began
    async def consume(self):
        try:
            while True:
                item=await self.queue.get()
                if item is None:self.queue.task_done();break
                try:
                    if self.stopped() or item['started'].done():
                        if not item['started'].done():item['started'].set_result(False)
                        continue
                    item['started'].set_result(True)
                    await self.process(item['ident'],item['camera'],item['event'],item['path'])
                except asyncio.CancelledError:raise
                except BaseException as error:
                    self.fatal=type(error).__name__;self.archive.cancel.set();self.failed(error);break
                finally:self.release(item);self.queue.task_done()
        finally:self.discard_pending()
    async def finish(self,cancel=False):
        if cancel:
            self.task.cancel();await asyncio.gather(self.task,return_exceptions=True);self.discard_pending();return
        if not self.task.done():
            await self.queue.join()
            if not self.task.done():await self.queue.put(None)
        await self.task


class Backfill:
    def __init__(self,recognition):
        self.ocr_permit=HistoricalPermit()
        self.recognition=recognition;self.archive=recognition.archive;self.base=recognition.base
        self.path=self.base/'plate_backfill_status.json';self.request=self.base/'plate_backfill_request.json'
        self.maintenance=Maintenance(self.archive,self.base,self.recognition.protect)
        self.state={'phase':'idle','files':0,'frames':0,'errors':0,'camera':'','message':'Nessun recupero storico richiesto'}
        self.process=None;self.decoder=None;self.job=KillJob();self.stopping=False;self.last_publish=0;self.cancelled=False;self.executing=False;self.downloaded_base=0;self.previous_cycle=None;self.awaiting_restart=False
        if self.path.is_file() and not self.path.is_symlink() and self.path.stat().st_size<=16384:
            try:
                old=json.loads(self.path.read_text(encoding='utf-8-sig'))
                if self.valid_job(old) and old.get('phase') in ACTIVE|{'completed','completed_with_errors','cancelled','error'}:
                    if old['phase'] in ACTIVE:old['phase']='queued'
                    self.state=old
            except (OSError,ValueError,TypeError):LOG.warning('plate_replay_invalid_checkpoint')
        self.postprocess=None;self.worker_capabilities={};self.worker_engine='';self.decoder_native=False;self.historical_detail=True;self.resume_pending=[];self.reset_history()
        try:
            with recognition.database() as db:
                db.execute('BEGIN IMMEDIATE')
                plate_secondpass.migrate(db)
                db.execute('CREATE TABLE IF NOT EXISTS plate_replay_files (id TEXT PRIMARY KEY, completed_at TEXT NOT NULL)')
                db.execute('CREATE TABLE IF NOT EXISTS plate_replay_pending (job TEXT NOT NULL,id TEXT PRIMARY KEY,camera TEXT NOT NULL,lens TEXT NOT NULL)')
            self.restore_pending()
        except (OSError,ValueError,sqlite3.Error) as error:self.pending_restore_failed(error)
    @staticmethod
    def valid_job(value):
        try:
            return bool(re.fullmatch('[a-f0-9]{32}',value['id']) and type(value['days']) is int and 1<=value['days']<=7 and isinstance(value['channels'],list) and value['channels'] and len(value['channels'])<=64 and all(isinstance(n,str) and re.fullmatch(r'cam-ip-[a-z0-9_-]{1,80}-\d{1,2}',n) for n in value['channels']) and datetime.fromisoformat(value['start']).tzinfo and datetime.fromisoformat(value['end']).tzinfo and timedelta(0)<datetime.fromisoformat(value['end'])-datetime.fromisoformat(value['start'])<=timedelta(days=7))
        except (KeyError,ValueError,TypeError):return False
    def publish(self,force=False):
        now=time.monotonic()
        if not force and now-self.last_publish<15:return
        self.last_publish=now;self.state['updated_at']=datetime.now(timezone.utc).isoformat()
        if self.archive and self.executing and self.archive.state.get('cycle_id')!=self.previous_cycle and self.archive.state.get('slot')=='plate-replay:'+self.state['id']:
            self.state['downloaded']=self.downloaded_base+self.archive.state['downloaded']
            self.state['download_errors']=self.archive.state['errors']
            self.state['errors']=self.state.get('analysis_errors',0)+self.state['download_errors']
        temp=self.path.with_name(self.path.name+'.tmp')
        try:
            temp.touch(exist_ok=True);self.recognition.protect(temp);temp.write_text(json.dumps(self.state),encoding='utf-8');temp.replace(self.path)
        except OSError as error:LOG.warning('plate_replay_status_write error_class=%s',type(error).__name__)
        LOG.info('plate_replay phase=%s camera=%s files=%d frames=%d errors=%d',self.state['phase'],self.state.get('camera',''),self.state['files'],self.state['frames'],self.state['errors'])
    def start(self,days=7,ident=None):
        if self.executing or self.state['phase'] in ACTIVE:raise ValueError('Recupero storico gia in corso.')
        if type(days) is not int or not 1<=days<=7:raise ValueError('Scegliere da 1 a 7 giorni.')
        if self.archive is None:raise ValueError('Archivio non disponibile.')
        channels=[name for name,ch in ip_cameras.channels(self.recognition.rows()).items() if self.recognition.config['cameras'].get(name,{}).get('enabled') and ip_cameras.connectable(ch) and ch['row'].get('provider','hikvision')=='hikvision']
        if not channels:raise ValueError('Abilitare il riconoscimento targhe su almeno una telecamera collegabile.')
        if not self.archive.config['directory']:self.archive.save({'directory':str((self.base/'recordings').resolve())})
        now=datetime.now(timezone.utc)
        for pending in self.resume_pending:self.archive.release_read_lease(pending[-1])
        self.resume_pending=[];self.reset_history()
        self.state={'id':ident or uuid.uuid4().hex,'phase':'queued','days':days,'start':(now-timedelta(days=days)).isoformat(),'end':(now-timedelta(minutes=2)).isoformat(),'channels':channels,'directory_hash':self.directory_hash(),'files':0,'frames':0,'errors':0,'camera':'','message':'Recupero storico accodato'}
        with self.recognition.database() as db:db.execute('DELETE FROM plate_replay_pending WHERE job<>?',(self.state['id'],))
        self.cancelled=False;self.publish(True);return dict(self.state)
    def directory_hash(self):return hashlib.sha256(str(Path(self.archive.config['directory']).resolve()).encode()).hexdigest()
    def cancel(self):
        self.cancelled=True
        if self.archive:self.archive.cancel.set()
        if not self.executing:
            for pending in self.resume_pending:self.archive.release_read_lease(pending[-1])
            self.resume_pending=[]
        self.state.update(phase='cancelled',message='Recupero storico interrotto');self.publish(True)
    def retry_failed(self,ident):
        if self.executing or self.state['phase'] not in ACTIVE|{'completed_with_errors'} or not self.valid_job(self.state) or ident!=self.state['id'] or self.archive is None:raise ValueError('Richiesta recupero non valida.')
        if self.state.get('directory_hash')!=self.directory_hash():raise ValueError('Cartella archivio cambiata: avviare un nuovo recupero.')
        if not self.archive.transfer.acquire(blocking=False):raise ValueError('Trasferimento archivio in corso.')
        slot='plate-replay:'+ident;prefix='replay_cursor:'+slot+':'
        try:
            with self.archive.database() as db:
                db.execute('BEGIN IMMEDIATE')
                failures=db.execute('SELECT slot,id,reason FROM replay_failures WHERE slot=?',(slot,)).fetchmany(4097)
                cursors=db.execute('SELECT key,value FROM meta WHERE substr(key,1,?)=?',(len(prefix),prefix)).fetchmany(4097)
                if len(failures)>4096 or len(cursors)>4096:raise ValueError('Copia recupero oltre limite.')
                payload=json.dumps({'schema':1,'id':ident,'checkpoint':self.state,'replay_failures':failures,'cursors':cursors},ensure_ascii=True).encode('utf-8')
                if len(payload)>1024**2:raise ValueError('Copia recupero oltre limite.')
                backup=self.base/('plate_backfill_retry-'+ident+'-'+uuid.uuid4().hex+'.json');temp=backup.with_suffix('.tmp')
                try:
                    with temp.open('xb') as output:
                        self.recognition.protect(temp);output.write(payload);output.flush();os.fsync(output.fileno())
                    temp.replace(backup)
                finally:temp.unlink(missing_ok=True)
                db.execute('DELETE FROM replay_failures WHERE slot=?',(slot,))
                db.execute('DELETE FROM meta WHERE substr(key,1,?)=?',(len(prefix),prefix))
            self.state.setdefault('analysis_errors',max(0,self.state.get('errors',0)-self.state.get('download_errors',0)))
            self.state.update(phase='queued',download_errors=0,errors=self.state['analysis_errors'],message='Ripresa dei trasferimenti falliti accodata')
            self.cancelled=False;self.publish(True)
            LOG.info('plate_replay_retry_failed backup_saved=true')
        finally:self.archive.transfer.release()
    def consume_request(self):
        # The independent cleanup watcher owns only its typed file action. Avoid
        # blocking the event loop behind its filesystem/SQLite work.
        if not self.maintenance.lock.acquire(blocking=False):return
        try:
            if self.maintenance.is_request(self.request):return
            self._consume_replay_request()
        finally:self.maintenance.lock.release()
    def _consume_replay_request(self):
        if not self.request.exists():return
        if self.request.is_symlink() or self.request.is_junction() or self.request.stat().st_size>4096:raise ValueError('Richiesta recupero non valida.')
        self.recognition.protect(self.request)
        value=json.loads(self.request.read_text(encoding='utf-8-sig'))
        if not isinstance(value,dict) or type(value.get('schema')) is not int or value['schema']!=1 or not isinstance(value.get('id'),str) or not re.fullmatch('[a-f0-9]{32}',value['id']):raise ValueError('Richiesta recupero non valida.')
        if value.get('action')=='retry_failed' and set(value)=={'schema','action','id'}:self.retry_failed(value['id'])
        elif value.get('action')=='start' and set(value)=={'schema','action','days','id'}:
            if value['id']!=self.state.get('id'):self.start(value['days'],value['id'])
        else:raise ValueError('Richiesta recupero non valida.')
        self.request.unlink()
    async def worker(self):
        if self.process is not None and self.process.returncode is None:return
        self.worker_capabilities={};self.worker_engine=''
        binary=self.base/'plate-worker'/'plate_worker.exe'
        self.process=await asyncio.create_subprocess_exec(str(binary),'--models',str(self.base/'plate-models'),limit=WORKER_LINE_LIMIT,stdin=asyncio.subprocess.PIPE,stdout=asyncio.subprocess.PIPE,stderr=asyncio.subprocess.DEVNULL,creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0)|getattr(subprocess,'BELOW_NORMAL_PRIORITY_CLASS',0))
        self.job.assign(self.process.pid)
        ready=json.loads(await asyncio.wait_for(self.process.stdout.readline(),30))
        if not ready.get('ready'):raise ValueError('Motore OCR storico non pronto.')
        self.worker_capabilities=worker_capabilities(ready)
        self.worker_engine=await asyncio.to_thread(engine_fingerprint,self.base/'plate-models',ready,self.worker_capabilities)
    async def decode(self,path):
        interval=self.recognition.config['interval']
        # Decided once per video from the running worker; frame_body follows it.
        native=self.decoder_native=self.worker_capabilities.get('image_hr') is True
        scale='' if native else r',scale=w=min(1920\,iw):h=-2';limit=NATIVE_FRAME_LIMIT if native else REDUCED_FRAME_LIMIT
        self.decoder=await asyncio.create_subprocess_exec(str(self.base/'ffmpeg.exe'),'-nostdin','-hide_banner','-loglevel','error','-threads','1','-i',str(path),'-map','0:v:0','-an','-vf',r'fps=1/'+str(interval)+scale,'-threads','1','-c:v','mjpeg','-q:v','3','-f','image2pipe','pipe:1',stdin=asyncio.subprocess.DEVNULL,stdout=asyncio.subprocess.PIPE,stderr=asyncio.subprocess.DEVNULL,creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0)|getattr(subprocess,'BELOW_NORMAL_PRIORITY_CLASS',0))
        self.job.assign(self.decoder.pid);buffer=b'';index=0
        try:
            while not self.cancelled and not self.stopping:
                chunk=await asyncio.wait_for(self.decoder.stdout.read(65536),30)
                if not chunk:break
                buffer+=chunk
                if len(buffer)>limit:raise ValueError('Fotogramma storico oltre limite.')
                while b'\xff\xd9' in buffer:
                    end=buffer.index(b'\xff\xd9')+2;image,buffer=buffer[:end],buffer[end:]
                    if image.startswith(b'\xff\xd8'):yield index*interval,image;index+=1
            if not self.cancelled and not self.stopping:
                code=await asyncio.wait_for(self.decoder.wait(),10)
                if code or not index or buffer:raise ValueError('Video non decodificabile.')
        finally:await stop_process(self.decoder);self.decoder=None
    @staticmethod
    def event_lens(event):
        explicit=event.get('lens')
        if explicit is not None:return str(explicit)
        token=re.fullmatch(r'NativeRecording_(\d+)',str(event.get('token','')))
        return token[1] if token else '1'
    def channel_for_event(self,camera,event):
        lens=self.event_lens(event)
        return next((name for name in self.state['channels'] if name[7:].rsplit('-',1)[0]==camera and name.rsplit('-',1)[-1]==lens),None)
    def reset_history(self):
        self.history_channel=None;self.history_start=None;self.history_state=None
        self.channel_histories={};self.history_job=self.state.get('id')
    def history_for(self,name,ident,start):
        if self.history_job!=self.state.get('id'):self.reset_history()
        allowed=self.state.get('channels',[])
        if not isinstance(allowed,list) or len(allowed)>64 or name not in allowed:raise ValueError('Canale storico non previsto dal recupero.')
        for old in set(self.channel_histories)-set(allowed):self.channel_histories.pop(old)
        previous_start,previous=self.channel_histories.get(name,(None,None))
        last=previous.get('_last_frame') if previous else None
        if previous_start is None or start<previous_start or last is None or (start-last).total_seconds()>=15:
            previous={'source':ident}
        else:previous['source']=ident
        self.channel_histories[name]=(start,previous)
        # Compatibility aliases describe only the channel most recently selected.
        self.history_channel=name;self.history_start=start;self.history_state=previous
        return previous

    def restore_pending(self):
        previous=getattr(self,'resume_pending',[])
        self.pending_unavailable=False
        if self.archive is None:return
        if not self.valid_job(self.state) or self.state.get('phase') not in ACTIVE|{'completed_with_errors'}:
            for item in previous:self.archive.release_read_lease(item[-1])
            self.resume_pending=[];return
        if self.state.get('directory_hash')!=self.directory_hash():
            for item in previous:self.archive.release_read_lease(item[-1])
            self.resume_pending=[];raise ValueError('Cartella archivio cambiata: avviare un nuovo recupero.')
        with self.recognition.database() as db:
            pending=db.execute('SELECT id,camera,lens FROM plate_replay_pending WHERE job=? AND NOT EXISTS(SELECT 1 FROM plate_replay_files f WHERE f.id=plate_replay_pending.id)',(self.state['id'],)).fetchmany(3)
        if len(pending)>2:raise ValueError('Coda storica oltre limite.')
        inventory=[]
        for ident,camera,lens in pending:
            with self.archive.database() as db:row=db.execute('SELECT start,end,path,size,removed FROM files WHERE id=? AND camera=?',(ident,camera)).fetchone()
            inventory.append((ident,camera,lens,row))
        # Nessuna query sul DB targhe con lo storage lock acquisito: evita inversioni
        # rispetto alla pulizia Recognition -> Archive. Lo scambio delle lease e' atomico.
        with self.archive.config_lock,self.archive.storage_lock:
            for item in previous:self.archive.release_read_lease(item[-1])
            self.resume_pending=[]
            try:
                if self.state.get('directory_hash')!=self.directory_hash():raise ValueError('Cartella archivio cambiata: avviare un nuovo recupero.')
                for ident,camera,lens,row in inventory:
                    path=self.archive.owned_path(Path(self.archive.config['directory']),row[2]) if row and not row[4] else None
                    if path is None or not path.is_file() or path.stat().st_size!=row[3]:
                        self.pending_unavailable=True
                        self.pipeline_failed(ValueError('Video storico in attesa non disponibile.'))
                        self.state.update(phase='completed_with_errors',message='Un video in attesa non e disponibile: verificare archivio e quota');continue
                    lease=self.archive.acquire_read_lease(ident)
                    self.resume_pending.append((ident,camera,{'start':row[0],'end':row[1],'lens':lens},path,lease))
            except BaseException:
                for item in self.resume_pending:self.archive.release_read_lease(item[-1])
                self.resume_pending=[];raise
    def pending_restore_failed(self,error):
        for item in getattr(self,'resume_pending',[]):self.archive.release_read_lease(item[-1])
        self.resume_pending=[];self.pending_unavailable=True
        self.state['analysis_errors']=self.state.get('analysis_errors',0)+1
        self.state['errors']=self.state['analysis_errors']+self.state.get('download_errors',0)
        self.state.update(phase='error',message='Recupero storico sospeso: verificare archivio e configurazione.')
        self.recognition.failure('historical_restore','',error);self.publish(True)
    async def enqueue_file(self,ident,camera,event,path,lease):
        if self.channel_for_event(camera,event) is None:
            self.archive.release_read_lease(lease);return False
        try:
            with self.recognition.database() as db:
                db.execute('INSERT OR REPLACE INTO plate_replay_pending VALUES (?,?,?,?)',(self.state['id'],ident,camera,self.event_lens(event)))
        except (OSError,ValueError,sqlite3.Error) as error:
            self.pipeline_failed(error);self.archive.release_read_lease(lease);return False
        return await self.postprocess.submit(ident,camera,event,path,lease)
    def pipeline_failed(self,error):
        self.state['analysis_errors']=self.state.get('analysis_errors',0)+1
        self.state['errors']=self.state['analysis_errors']+self.state.get('download_errors',0)
        self.archive.cancel.set();self.recognition.failure('historical_pipeline','',error)
    def performance_file(self,frames,started,decode_wait,inference):
        metrics=self.state.setdefault('performance',{})
        for key,value in (('files',1),('frames',frames),('analysis_seconds',time.monotonic()-started),('decode_wait_seconds',decode_wait),('inference_seconds',inference)):
            metrics[key]=round(metrics.get(key,0)+value,6)
        if self.postprocess:metrics['queue_wait_seconds']=round(self.postprocess.wait_seconds,6)
        LOG.info('plate_replay_performance frames=%d analysis_seconds=%.6f decode_wait_seconds=%.6f inference_seconds=%.6f',frames,time.monotonic()-started,decode_wait,inference)
    def worker_metrics(self,value):
        if not isinstance(value,dict):return
        totals=self.state.setdefault('performance',{}).setdefault('worker',{})
        for key in ('legacy_alpr_calls','detector_calls','ocr_calls','native_ocr_calls','detail_pass_errors','invalid_detector_proposals','detail_ocr_errors','nonfinite_confidence','invalid_confidence','invalid_boxes'):
            amount=value.get(key)
            if type(amount) is int and 0<=amount<=1000000:totals[key]=totals.get(key,0)+amount
        for key in ('detector','ocr'):
            group=value.get(key)
            if not isinstance(group,dict):continue
            count=group.get('count');below=group.get('below_0_8');low=group.get('minimum');high=group.get('maximum');summed=group.get('sum')
            if type(count) is not int or not 0<=count<=1000000 or type(below) is not int or not 0<=below<=count:continue
            if any(type(n) not in (int,float) or not math.isfinite(n) for n in (low,high,summed)) or not 0<=low<=high<=1 or not 0<=summed<=count:continue
            previous=totals.setdefault(key,{'count':0,'below_0_8':0,'minimum':1,'maximum':0,'sum':0})
            previous.update(count=previous['count']+count,below_0_8=previous['below_0_8']+below,minimum=min(previous['minimum'],low),maximum=max(previous['maximum'],high),sum=round(previous['sum']+summed,6))
    def analysis_spec(self,name,config):
        return plate_secondpass.AnalysisSpec.from_config(name,config,requested_profile=plate_secondpass.DETAIL,capabilities=self.worker_capabilities,detail_enabled=self.historical_detail,engine=getattr(self,'worker_engine',''))
    def frame_request(self,image,roi,profile):
        return frame_body(image,roi,native=getattr(self,'decoder_native',False),detail=profile==plate_secondpass.DETAIL,debug=self.worker_capabilities.get('_debug_metrics') is True)
    def check_analysis_spec(self,name,frozen):
        if self.analysis_spec(name,self.recognition.config)!=frozen:raise ValueError('Parametri OCR cambiati durante il video.')
    async def record_frame(self,*args):
        task=asyncio.create_task(asyncio.to_thread(self.recognition.record,*args))
        cancelled=None
        while not task.done():
            try:await asyncio.shield(task)
            except asyncio.CancelledError as error:
                if cancelled is None:cancelled=error
            except BaseException:break
        if cancelled is not None:
            try:task.result()
            except BaseException:pass  # Retrieve late error, preserve original cancellation.
            raise cancelled
        return task.result()
    async def cleanup_ocr_processes(self,cancelled=None):
        async def close():
            for attr in ('decoder','process'):
                process=getattr(self,attr)
                await stop_process(process)
                setattr(self,attr,None)
        cleanup=asyncio.create_task(close())
        # Retain the permit through repeated task cancellation during cleanup.
        while not cleanup.done():
            try:await asyncio.shield(cleanup)
            except asyncio.CancelledError as error:
                if cancelled is None:cancelled=error
            except BaseException:break
        try:cleanup.result()
        except BaseException:
            self.ocr_permit.close()  # Unknown child state: never grant another OCR.
            if cancelled is not None:raise cancelled
            raise
        if cancelled is not None:raise cancelled
    async def process_file(self,ident,camera,event,path):
        async with self.ocr_permit.hold('ordinary'):
            try:
                outcome=await self._process_file(ident,camera,event,path)
                if outcome.status in ('cancelled','error'):await self.cleanup_ocr_processes()
                return outcome
            except BaseException as error:
                await self.cleanup_ocr_processes(error if isinstance(error,asyncio.CancelledError) else None)
                raise
    async def _process_file(self,ident,camera,event,path):
        if self.cancelled or self.stopping:return ProcessOutcome('cancelled')
        with self.recognition.database() as db:
            done=bool(db.execute('SELECT 1 FROM plate_replay_files WHERE id=?',(ident,)).fetchone())
            versioned=done and plate_secondpass.has_table(db,'plate_replay_versions') and bool(db.execute('SELECT 1 FROM plate_replay_versions WHERE id=?',(ident,)).fetchone())
        name=self.channel_for_event(camera,event)
        if done:
            # A video certified by another engine (models, worker.json, frame
            # pipeline) is analysed again; anything else keeps the permanent skip.
            again=False
            if versioned and name and self.recognition.config['cameras'].get(name,{}).get('enabled'):
                try:
                    await self.worker()
                    spec=self.analysis_spec(name,self.recognition.config)
                    with self.recognition.database() as db:again=plate_secondpass.outdated(db,ident,spec)
                except (OSError,ValueError,asyncio.TimeoutError,sqlite3.Error,BrokenPipeError) as error:
                    self.recognition.failure('historical',camera,error);await stop_process(self.process);self.process=None
            if not again:
                with self.recognition.database() as db:db.execute('DELETE FROM plate_replay_pending WHERE job=? AND id=?',(self.state['id'],ident))
                return ProcessOutcome('skipped')
            self.recognition.count('historical_engine_reanalysis',name)
        if not name:return ProcessOutcome('skipped')
        if not self.recognition.config['cameras'].get(name,{}).get('enabled'):self.cancel();return ProcessOutcome('cancelled')
        self.state['camera']=camera;self.state['message']='Analisi del video storico';self.publish(True)
        start=datetime.fromisoformat(event['start'].replace('Z','+00:00'));history=self.history_for(name,ident,start)
        began=time.monotonic();decode_wait=0.0;inference=0.0;frames=0;frozen=None;reached_eof=False;decoder=None;detail_verified=True
        config=copy.deepcopy(self.recognition.config)
        try:
            decoder=self.decode(path).__aiter__()
            while not self.cancelled and not self.stopping:
                # The worker runs before the decoder starts: its `image_hr`
                # capability chooses native or reduced FFmpeg output.
                await self.worker()
                # decode captures interval on first iteration, before its first await.
                initial=self.analysis_spec(name,config)
                self.check_analysis_spec(name,frozen or initial)
                tick=time.monotonic()
                try:offset,image=await decoder.__anext__()
                except StopAsyncIteration:reached_eof=True;break
                decode_wait+=time.monotonic()-tick
                tick=time.monotonic()
                actual=self.analysis_spec(name,config)
                if frozen is None:frozen=actual
                if actual!=frozen:raise ValueError('Modalita OCR cambiata durante il video.')
                self.check_analysis_spec(name,frozen)
                body,image=await asyncio.to_thread(self.frame_request,image,frozen.roi,frozen.profile)
                self.process.stdin.write(json.dumps(body).encode()+b'\n');await self.process.stdin.drain()
                result=json.loads(await asyncio.wait_for(self.process.stdout.readline(),30));inference+=time.monotonic()-tick
                if not isinstance(result,dict) or not isinstance(result.get('items'),list) or len(result['items'])>32 or any(not isinstance(item,dict) for item in result['items']):raise ValueError('Risposta OCR storica non valida.')
                if 'error' in result:raise ValueError('Analisi del video storico non disponibile.')
                if frozen.profile==plate_secondpass.DETAIL:
                    metrics=result.get('metrics')
                    if self.worker_capabilities.get('_debug_metrics') is not True or not isinstance(metrics,dict):detail_verified=False
                    else:
                        calls=metrics.get('detector_calls');ocr_calls=metrics.get('ocr_calls',0)
                        if type(calls) is not int or calls!=5 or type(ocr_calls) is not int or not 0<=ocr_calls<=32:detail_verified=False
                        for key in ('detail_pass_errors','detail_ocr_errors'):
                            amount=metrics.get(key,0)
                            if type(amount) is not int or not 0<=amount<=1000000 or amount:detail_verified=False
                self.check_analysis_spec(name,frozen)
                self.worker_metrics(result.get('metrics'))
                when=start+timedelta(seconds=offset);stamp=when.isoformat(timespec='seconds')
                before={kind:self.recognition.metrics.get(kind+':'+name,0) for kind in ('historical_saved','historical_expired')}
                last=history.get('_last_frame')
                if last is None or when>last:
                    await self.record_frame(name,result.get('items',[]),stamp,history,image)
                    history['_last_frame']=when
                else:self.recognition.count('historical_duplicate_timestamp',name)
                self.check_analysis_spec(name,frozen)
                for kind,key in (('historical_saved','readings_saved'),('historical_expired','readings_expired')):
                    self.state[key]=self.state.get(key,0)+max(0,self.recognition.metrics.get(kind+':'+name,0)-before[kind])
                if self.state.get('readings_expired'):self.state['message']='Analisi del video storico: alcune letture sono oltre i '+str(self.recognition.config['retention_days'])+' giorni di conservazione'
                frames+=1;self.state['frames']+=1;self.recognition.count('historical_analysed',name);self.publish()
            # Decoder finalization is part of EOF validation, before any checkpoint.
            closing,decoder=decoder,None
            await closing.aclose()
            if self.cancelled or self.stopping:return ProcessOutcome('cancelled',frames=frames)
            if not reached_eof or not frames or frozen is None:raise ValueError('Video storico senza EOF valido.')
            self.check_analysis_spec(name,frozen)
            partial=frozen.profile==plate_secondpass.DETAIL and not detail_verified
            certified=None if partial else frozen
            with self.recognition.database() as db:
                db.execute('BEGIN IMMEDIATE')
                if certified is not None and not plate_secondpass.mark_completed(db,ident,certified,reached_eof=True,cancelled=False,error_count=0,capabilities=self.worker_capabilities,detail_executed=certified.profile==plate_secondpass.DETAIL,completed_at=datetime.now(timezone.utc)):raise ValueError('Versione OCR non confermata.')
                db.execute('INSERT OR IGNORE INTO plate_replay_files VALUES (?,?)',(ident,datetime.now(timezone.utc).isoformat()))
                db.execute('DELETE FROM plate_replay_pending WHERE job=? AND id=?',(self.state['id'],ident))
                self.check_analysis_spec(name,frozen)
                if self.cancelled or self.stopping:raise ReplayCancelled()
            self.state['files']+=1;self.publish(True)
            return ProcessOutcome('completed',reached_eof=True,frames=frames,spec=certified,detail_partial=partial,attempted_spec=frozen,version_recorded=certified is not None)
        except ReplayCancelled:return ProcessOutcome('cancelled',frames=frames)
        except (OSError,ValueError,asyncio.TimeoutError,sqlite3.Error,BrokenPipeError) as error:
            self.state['analysis_errors']=self.state.get('analysis_errors',0)+1;self.state['errors']=self.state['analysis_errors']+self.state.get('download_errors',0)
            self.state['message']='Un video non e stato analizzato: riprovare il recupero';self.recognition.failure('historical',camera,error)
            self.reset_history();self.archive.cancel.set();await stop_process(self.process);self.process=None;self.publish(True)
            return ProcessOutcome('error',frames=frames,errors=1)
        finally:
            if decoder is not None:await decoder.aclose()
            self.performance_file(frames,began,decode_wait,inference)

    async def execute(self):
        if not self.valid_job(self.state) or self.archive is None:raise ValueError('Recupero storico non valido.')
        if self.state.get('directory_hash')!=self.directory_hash():raise ValueError('Cartella archivio cambiata: avviare un nuovo recupero.')
        if self.cancelled or self.stopping or self.awaiting_restart:return
        try:self.restore_pending()
        except (OSError,ValueError,sqlite3.Error) as error:self.pending_restore_failed(error);return
        if self.pending_unavailable:self.publish(True);return
        # Una sola cancellazione reset prima del consumer: cycle non deve cancellare
        # un errore/cancel emesso in parallelo durante l'analisi di un file ripristinato.
        self.archive.cancel.clear()
        self.executing=True;self.downloaded_base=self.state.get('downloaded',0);self.previous_cycle=self.archive.state.get('cycle_id')
        self.state.setdefault('analysis_errors',max(0,self.state.get('errors',0)-self.state.get('download_errors',0)))
        self.state.update(phase='running',message='Scaricamento e analisi in corso');self.publish(True);loop=asyncio.get_running_loop()
        self.reset_history();self.postprocess=PostprocessQueue(self.archive,self.process_file,lambda:self.cancelled or self.stopping,self.pipeline_failed)
        def callback(ident,camera,event,path,lease):
            return asyncio.run_coroutine_threadsafe(self.enqueue_file(ident,camera,event,path,lease),loop).result()
        cameras={name[7:].rsplit('-',1)[0] for name in self.state['channels']};task=None
        try:
            for args in self.resume_pending:
                if not await self.enqueue_file(*args):break
            self.resume_pending=[]
            task=asyncio.create_task(asyncio.to_thread(self.archive.cycle,'plate-replay:'+self.state['id'],cameras=cameras,start_at=datetime.fromisoformat(self.state['start']),end_at=datetime.fromisoformat(self.state['end']),on_file=callback,deferred_on_file=True))
            while not task.done():await asyncio.wait({task},timeout=PROGRESS_POLL_SECONDS);self.publish()
            obtained=task.result()
            await self.postprocess.finish()
            if obtained:self.state['downloaded']=self.downloaded_base+self.archive.state['downloaded']
            if self.cancelled:self.state.update(phase='cancelled',message='Recupero storico interrotto')
            elif not obtained and self.archive.state.get('cycle_id')!=self.previous_cycle and self.archive.state.get('slot')=='plate-replay:'+self.state['id'] and self.archive.state.get('deployment_interrupted'):
                self.awaiting_restart=True;self.state.update(phase='interrupted',message='Recupero sospeso per aggiornamento: riprendera al riavvio')
            elif not obtained:self.state.update(phase='waiting',message='In attesa del trasferimento in corso')
            elif not self.stopping:
                self.state['download_errors']=self.archive.state['errors'];self.state['errors']=self.state['analysis_errors']+self.state['download_errors']
                self.state.update(phase='completed_with_errors' if self.state['errors'] else 'completed',camera='',message='Recupero completato con video da riprovare' if self.state['errors'] else 'Recupero e analisi completati')
                if self.state.get('readings_expired'):self.state['message']+=' · '+str(self.state['readings_expired'])+' letture non conservate perché oltre i '+str(self.recognition.config['retention_days'])+' giorni impostati'
        except asyncio.CancelledError:
            self.stopping=True;self.archive.cancel.set();self.state.update(phase='interrupted',message='Recupero sospeso: riprendera al riavvio');self.publish(True)
            # Sblocca l'ACK del callback del produttore prima di attenderne l'uscita.
            await self.postprocess.finish(cancel=True)
            if task is not None:
                try:await asyncio.wait_for(asyncio.shield(task),35)
                except (asyncio.TimeoutError,asyncio.CancelledError):pass
            raise
        finally:
            await self.postprocess.finish(cancel=True)
            self.state.setdefault('performance',{})['queue_wait_seconds']=round(self.postprocess.wait_seconds,6)
            await stop_process(self.decoder);self.decoder=None;await stop_process(self.process);self.process=None
            self.publish(True);self.executing=False


    async def run(self):
        maintenance_task=asyncio.create_task(self.maintenance.watch(self.request,lambda:self.stopping))
        try:
            while not self.stopping:
                try:
                    self.consume_request()
                    if self.state['phase'] in ACTIVE and not self.awaiting_restart:await self.execute()
                except (OSError,ValueError,sqlite3.Error) as error:
                    if self.request.is_file() and not self.request.is_symlink() and not self.request.is_junction():
                        try:self.request.rename(self.request.with_name('plate_backfill_request.rejected-'+uuid.uuid4().hex+'.json'))
                        except OSError:pass
                    self.state.update(phase='error',message='Recupero non disponibile: verificare cartella, modelli e spazio');self.state['errors']+=1;self.recognition.failure('replay','',error);self.publish(True)
                await asyncio.sleep(5)
        finally:
            self.stopping=True
            maintenance_task.cancel();await asyncio.gather(maintenance_task,return_exceptions=True)
            for pending in self.resume_pending:self.archive.release_read_lease(pending[-1])
            self.resume_pending=[]
            await stop_process(self.decoder);await stop_process(self.process);self.job.close()
