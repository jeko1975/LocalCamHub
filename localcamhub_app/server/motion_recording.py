"""Bounded, fail-open motion pruning of newly closed continuous segments only.

No SDK, camera connection, OCR or persistent image buffer. Unknown means KEEP.
"""
import asyncio
from dataclasses import dataclass
from datetime import timedelta
import logging
from pathlib import Path
import subprocess
import time

from localcamhub_app.cameras import sd_recordings as sd
from localcamhub_app.server.video_engine import KillJob

LOG = logging.getLogger('video_server.motion')
WIDTH, HEIGHT, FPS = 320, 180, 2
FRAME_BYTES = WIDTH * HEIGHT
MAX_PENDING = 16
GRACE_SECONDS = 90


def changed(first, second, sensitivity):
    """A deliberately sensitive pixel-area test; lighting/noise may retain video."""
    if len(first) != FRAME_BYTES or len(second) != FRAME_BYTES:
        raise ValueError('Invalid motion frame')
    limit = max(1, int(FRAME_BYTES * (101 - sensitivity) * .00005))
    count = 0
    for before, after in zip(first, second):
        if abs(before - after) >= 18:
            count += 1
            if count >= limit:
                return True
    return False


@dataclass
class Analysis:
    motion: bool | None
    first: bytes = b''
    last: bytes = b''


async def stop_process(process):
    if process is None:
        return
    if process.returncode is None:
        try:
            process.terminate()
        except ProcessLookupError:
            pass
    try:
        await asyncio.wait_for(process.communicate(), 3)
    except asyncio.TimeoutError:
        try:
            process.kill()
        except ProcessLookupError:
            pass
        await asyncio.wait_for(process.communicate(), 3)


async def analyse(binary, path, duration, sensitivity):
    """Only a complete, bounded static decode can authorize later pruning."""
    if not 5 <= duration <= 90:
        return Analysis(None)
    process = None
    job = KillJob()
    try:
        args = [str(binary), '-nostdin', '-hide_banner', '-loglevel', 'error',
                '-xerror', '-err_detect', 'explode', '-threads', '1',
                '-filter_threads', '1', '-protocol_whitelist', 'file,pipe',
                '-i', str(path), '-map', '0:v:0', '-an', '-sn', '-dn',
                '-vf', f'fps={FPS},scale={WIDTH}:{HEIGHT}', '-pix_fmt', 'gray',
                '-threads', '1', '-f', 'rawvideo', 'pipe:1']
        process = await asyncio.create_subprocess_exec(
            *args, stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL, limit=2 * FRAME_BYTES,
            creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0) |
                          getattr(subprocess, 'BELOW_NORMAL_PRIORITY_CLASS', 0))
        job.assign(process.pid)
        first = previous = b''
        frames = 0
        deadline = time.monotonic() + 20
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return Analysis(None)
            try:
                frame = await asyncio.wait_for(process.stdout.readexactly(FRAME_BYTES), remaining)
            except asyncio.IncompleteReadError as error:
                if error.partial:
                    return Analysis(None)
                break
            frames += 1
            if frames > int(duration * FPS) + 20:
                return Analysis(None)
            if previous and await asyncio.to_thread(changed, previous, frame, sensitivity):
                # Keeping a moving segment never requires a destructive decision.
                return Analysis(True)
            if not first:
                first = frame
            previous = frame
        await asyncio.wait_for(process.wait(), 3)
        tolerance = max(8, int(duration * FPS * .1))
        if process.returncode or frames < 2 or abs(frames - duration * FPS) > tolerance:
            return Analysis(None)
        return Analysis(False, first, previous)
    except (OSError, ValueError, asyncio.TimeoutError):
        return Analysis(None)
    finally:
        try:
            await stop_process(process)
        finally:
            job.close()


class Optimizer:
    def __init__(self, archive, detector=analyse, clock=time.monotonic):
        self.archive = archive
        self.detector = detector
        self.clock = clock
        self.queue = asyncio.Queue(maxsize=8)
        self.pending = []
        self.last = {}
        self.gaps = {}
        self.stats = dict(processed=0, kept=0, removed=0, errors=0, saved_bytes=0)
        self.closed = False

    def public(self):
        return {**self.stats, 'pending': len(self.pending) + self.queue.qsize(),
                'message': 'Analisi dei nuovi segmenti; in caso di dubbio il video viene conservato.'}

    def watched(self, name):
        return name in self.archive.config['live_motion_cameras'] or name in getattr(self.archive,'motion_ocr_requested',lambda:())()

    def notify_ocr(self, item):
        callback=getattr(self.archive,'on_live_motion',None)
        if item.get('ocr_notified') or not callback or item['name'] not in getattr(self.archive,'motion_ocr_requested',lambda:())():return
        item['ocr_notified']=True
        lease=self.archive.acquire_read_lease(item['ident'])
        try:
            accepted=callback(item['name'],item['ident'],lease)
            if accepted is False:self.archive.release_read_lease(lease)
        except BaseException:
            self.archive.release_read_lease(lease)
            raise

    def notify_event(self, item):
        # Aggancio per l'API v1 (eventi in tempo reale e webhook): mai bloccante.
        callback=getattr(self.archive,'on_motion_event',None)
        if item.get('event_notified') or not callable(callback):return
        item['event_notified']=True
        try:callback(item['name'],item['start'],item['end'])
        except Exception as error:LOG.warning('motion_event_callback_failed error_class=%s',type(error).__name__)

    def submit(self, name, ident, start, end, lease):
        config = self.archive.config
        item = dict(name=name, ident=ident, start=sd.instant(start), end=sd.instant(end),
                    lease=lease, revision=self.archive.motion_revision,
                    sensitivity=config['live_motion_sensitivity'],
                    padding=config['live_motion_padding'], created=self.clock(),
                    future=False, keep=False, event=False, result=Analysis(None),
                    prune=name in config['live_motion_cameras'])
        if self.closed or not self.watched(name) or self.queue.full():
            if self.queue.full() and name in getattr(self.archive,'motion_ocr_requested',lambda:())():getattr(self.archive,'on_live_motion_skipped',lambda name:None)(name)
            self.gaps[name] = (item['start'], item['end'])
            for old in self.pending:
                if old['name'] == name:
                    old['keep'] = True
            self.archive.release_read_lease(lease)
            self.stats['kept'] += 1
            return False
        self.queue.put_nowait(item)
        return True

    def release(self, item, kept=True):
        self.archive.release_read_lease(item['lease'])
        if kept:
            self.stats['kept'] += 1

    def current(self, item):
        return (item['revision'] == self.archive.motion_revision and
                self.watched(item['name']))

    async def process(self, item):
        if not self.current(item):
            self.release(item)
            return
        record = await asyncio.to_thread(self.archive.motion_file, item['ident'])
        if not record:
            self.release(item)
            return
        path, _, _, _, _ = record
        result = await self.detector(self.archive.base / 'ffmpeg.exe', path,
                                     (item['end'] - item['start']).total_seconds(),
                                     item['sensitivity'])
        item['result'] = result
        self.stats['processed'] += 1
        LOG.info('motion_analysis_result state=%s processed=%d',
                 'moving' if result.motion else 'static' if result.motion is False else 'unknown',
                 self.stats['processed'])
        if result.motion is None:
            self.stats['errors'] += 1
            if item['name'] in getattr(self.archive,'motion_ocr_requested',lambda:())():getattr(self.archive,'on_live_motion_skipped',lambda name:None)(item['name'])
        # Whole motion/unknown intervals protect neighbours, not just sampled frames.
        item['keep'] = item['event'] = result.motion is not False
        if result.motion is True:self.notify_ocr(item);self.notify_event(item)
        gap_interval = self.gaps.get(item['name'])
        if gap_interval:
            if item['start'] <= gap_interval[1] + timedelta(seconds=item['padding']):
                item['keep'] = True
            if item['start'] > gap_interval[1] + timedelta(seconds=120):
                self.gaps.pop(item['name'], None)
        previous = self.last.get(item['name'])
        boundary = False
        if previous and previous['revision'] == item['revision']:
            gap = (item['start'] - previous['end']).total_seconds()
            boundary = False
            if 0 <= gap <= 5 and previous['result'].last and result.first:
                boundary = await asyncio.to_thread(changed, previous['result'].last,
                                                    result.first, item['sensitivity'])
            if boundary:
                previous['keep'] = item['keep'] = True
                previous['event'] = item['event'] = True
                self.notify_ocr(previous);self.notify_ocr(item)
            # A gap/unknown future is never proof of a quiet margin.
            if gap > 5 or gap < 0:
                previous['keep'] = item['keep'] = True
                item['event'] = True
                for old in self.pending:
                    if old['name'] == item['name'] and old['end'] + timedelta(seconds=old['padding']) >= previous['end']:
                        old['keep'] = True
        for old in self.pending:
            if old['name'] != item['name'] or old['revision'] != item['revision']:
                continue
            margin = timedelta(seconds=max(old['padding'], item['padding']))
            if item['start'] <= old['end'] + margin and old['start'] <= item['end'] + margin:
                if result.motion is not False or boundary:
                    old['keep'] = True
                if old['event']:
                    item['keep'] = True
            if item['end'] >= old['end'] + margin:
                old['future'] = True
        self.last[item['name']] = item
        self.pending.append(item)
        while len(self.pending) > MAX_PENDING:
            self.release(self.pending.pop(0))
        # Keep only a bounded frame pair for each actively pending camera.
        pending_names = {row['name'] for row in self.pending}
        self.last = {name: row for name, row in self.last.items() if name in pending_names}
        await self.settle()

    async def settle(self):
        for item in list(self.pending):
            age = self.clock() - item['created']
            if not self.current(item) or (item['keep'] and item['future']) or age > 300 or (not item['prune'] and item['future']):
                self.pending.remove(item)
                self.release(item)
            elif item['future'] and age >= GRACE_SECONDS:
                try:
                    size = await asyncio.to_thread(self.archive.prune_motion_file,
                                                   item['ident'], item['lease'], item['revision'],
                                                   item['name'], item['padding'])
                except Exception as error:
                    size = 0
                    self.stats['errors'] += 1
                    LOG.warning('motion_pruning_skipped error_class=%s', type(error).__name__)
                self.pending.remove(item)
                self.release(item, kept=not bool(size))
                if size:
                    self.stats['removed'] += 1
                    self.stats['saved_bytes'] += size
        pending_names = {row['name'] for row in self.pending}
        self.last = {name: row for name, row in self.last.items() if name in pending_names}

    async def run(self):
        active = None
        try:
            while not self.closed and not self.archive.stop.is_set():
                try:
                    active = await asyncio.wait_for(self.queue.get(), 1)
                except asyncio.TimeoutError:
                    await self.settle()
                    continue
                try:
                    await self.process(active)
                except Exception as error:
                    self.stats['errors'] += 1
                    self.release(active)
                    LOG.warning('motion_analysis_failed error_class=%s', type(error).__name__)
                finally:
                    active = None
                    self.queue.task_done()
        finally:
            self.closed = True
            if active:
                self.release(active)
            for item in self.pending:
                self.release(item)
            self.pending.clear()
            self.last.clear()
            self.gaps.clear()
            while not self.queue.empty():
                self.release(self.queue.get_nowait())
                self.queue.task_done()
