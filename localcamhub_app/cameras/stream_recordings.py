# Copyright (C) 2026 LocalCamHub contributors; SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Registrazione RTSP sul server senza SDK, con quota continua separata dalla microSD."""
import asyncio
from datetime import datetime
import hashlib
import json
from pathlib import Path
import subprocess
import time
import uuid
from localcamhub_app.cameras import ip_cameras
from localcamhub_app.cameras import sd_recordings as sd
from localcamhub_app.server.camera_archive import ArchiveError
from localcamhub_app.server.video_engine import KillJob
from localcamhub_app.server.motion_recording import Optimizer

SEGMENT_SECONDS=60
SEGMENT_BUDGET=32*1024**2


def input_url(archive,name,channel):
    source=getattr(archive,'stream_source',None)
    return source(name,channel) if source else ip_cameras.source_url(channel)


def command(binary,channel,format,budget,source=None):
    args=[str(binary),'-nostdin','-hide_banner','-loglevel','error','-rtsp_transport','tcp','-timeout','8000000','-i',source if source is not None else ip_cameras.source_url(channel),'-map','0:v:0','-an','-sn','-dn','-t',str(SEGMENT_SECONDS)]
    if format=='mp4':
        args+=['-vf',r'scale=w=min(1280\,iw):h=-2','-c:v','libx264','-threads','1','-preset','ultrafast','-crf','25','-pix_fmt','yuv420p','-maxrate','2M','-bufsize','4M','-g','40','-movflags','+frag_keyframe+empty_moov+default_base_moof']
    else:args+=['-c:v','copy']
    return args+['-fs',str(max(1024,budget-1024**2)),'-f','mp4' if format=='mp4' else 'matroska','pipe:1']


async def stop_process(process):
    if process is None:return
    if process.returncode is None:
        try:process.terminate()
        except ProcessLookupError:pass
    try:await asyncio.wait_for(process.communicate(),5)
    except asyncio.TimeoutError:
        try:process.kill()
        except ProcessLookupError:pass
        await asyncio.wait_for(process.communicate(),5)


class Recorder:
    def __init__(self,archive):
        self.archive=archive;self.tasks={};self.states={};self.job=KillJob();self.closed=False;self.motion=Optimizer(archive)
    def desired(self):
        c=self.archive.config
        selected=set(c['live_cameras']) if c['live_enabled'] else set()
        selected.update(getattr(self.archive,'plate_recordings',lambda:())())
        if not selected or not c['directory']:return {}
        channels=ip_cameras.channels(self.archive.rows())
        return {name:ch for name,ch in channels.items() if name in selected and ip_cameras.connectable(ch)}
    def fingerprint(self,ch,name=None):
        return hashlib.sha256((ip_cameras.source_url(ch)+(input_url(self.archive,name,ch) if name else '')+json.dumps({k:self.archive.config[k] for k in ('directory','live_format')})).encode()).hexdigest()
    def public(self):
        plate_cameras=list(getattr(self.archive,'plate_recordings',lambda:())())
        return {'enabled':bool(self.archive.config['live_enabled'] or plate_cameras),'plate_cameras':plate_cameras,'items':list(self.states.values()),'motion':self.motion.public()}
    async def capture(self,name,channel):
        archive=self.archive;row=channel['row'];binary=archive.base/'ffmpeg.exe'
        while not self.closed and not archive.stop.is_set():
            ident=hashlib.sha256(('live:'+uuid.uuid4().hex).encode()).hexdigest();temp=None;process=None
            self.states[name]={'name':name,'label':row['label'],'state':'connecting','message':'Collegamento alla telecamera…'}
            try:
                if not binary.is_file():raise ArchiveError('FFmpeg non installato sul server.')
                c=dict(archive.config);root=await asyncio.to_thread(archive.prepare_directory,c,True)
                budget=await asyncio.to_thread(archive.reserve_space,root,ident,SEGMENT_BUDGET,kind='live')
                start=datetime.now(sd.UTC);camera,lens=name[7:].rsplit('-',1)
                relative=camera+'/'+start.strftime('%Y%m%d')+'/'+ident+'.'+c['live_format']
                target=archive.owned_path(root,relative);target.parent.mkdir(parents=True,exist_ok=True);temp=target.with_suffix('.capture.part')
                # Pipe -> scrittura limitata: FFmpeg non puo' superare la riserva su disco.
                process=await asyncio.create_subprocess_exec(*command(binary,channel,c['live_format'],budget,input_url(archive,name,channel)),stdin=asyncio.subprocess.DEVNULL,stdout=asyncio.subprocess.PIPE,stderr=asyncio.subprocess.DEVNULL,creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0),limit=128*1024)
                self.job.assign(process.pid)
                size=0;last=time.monotonic();deadline=last+SEGMENT_SECONDS+30
                with temp.open('xb') as output:
                    while True:
                        try:block=await asyncio.wait_for(process.stdout.read(64*1024),1)
                        except asyncio.TimeoutError:
                            if time.monotonic()-last>12 or time.monotonic()>deadline:raise ArchiveError('Flusso interrotto: nuovo tentativo in corso.')
                            continue
                        if not block:break
                        if size+len(block)>budget:raise ArchiveError('Segmento oltre lo spazio riservato.')
                        output.write(block);size+=len(block);last=time.monotonic()
                        self.states[name].update(state='recording',message='Registrazione diretta in corso')
                await asyncio.wait_for(process.wait(),5)
                if process.returncode or size<1024:raise ArchiveError('Video non disponibile: verificare collegamento e formato.')
                end=datetime.now(sd.UTC)
                def finish():
                    with archive.database() as db:return archive.finish_file(db,root,ident,camera,sd.stamp(start),sd.stamp(end),temp,relative,size,lens,lease=name in c['live_motion_cameras'] or name in getattr(archive,'motion_ocr_requested',lambda:())())
                finish_task=asyncio.create_task(asyncio.to_thread(finish))
                try:lease=await asyncio.shield(finish_task)
                except asyncio.CancelledError:
                    def release_finished(task):
                        try:token=task.result()
                        except BaseException:return
                        if token:archive.release_read_lease(token)
                    finish_task.add_done_callback(release_finished)
                    await asyncio.gather(finish_task,return_exceptions=True)
                    raise
                if lease:self.motion.submit(name,ident,sd.stamp(start),sd.stamp(end),lease)
            except (OSError,ValueError,asyncio.TimeoutError):
                self.states[name].update(state='retry',message='Registrazione sospesa: verificare collegamento, formato e quota. Nuovo tentativo tra 10 secondi.')
                await stop_process(process);process=None
                if temp:temp.unlink(missing_ok=True)
                archive.release_space(ident)
                await asyncio.sleep(10)
            finally:
                await stop_process(process)
                if temp:temp.unlink(missing_ok=True)
                archive.release_space(ident)
    async def run(self):
        motion_task=asyncio.create_task(self.motion.run())
        try:
            while not self.closed and not self.archive.stop.is_set():
                desired=self.desired()
                for name,(fingerprint,task) in list(self.tasks.items()):
                    if name not in desired or fingerprint!=self.fingerprint(desired[name],name) or task.done():
                        task.cancel();await asyncio.gather(task,return_exceptions=True);self.tasks.pop(name);self.states.pop(name,None)
                for name,ch in desired.items():
                    if name not in self.tasks:self.tasks[name]=(self.fingerprint(ch,name),asyncio.create_task(self.capture(name,ch)))
                self.archive.live_busy=bool(self.tasks)
                await asyncio.sleep(1)
        finally:
            self.closed=True
            self.motion.closed=True;motion_task.cancel()
            await asyncio.gather(motion_task,return_exceptions=True)
            for _,task in self.tasks.values():task.cancel()
            await asyncio.gather(*(task for _,task in self.tasks.values()),return_exceptions=True)
            self.tasks.clear();self.states.clear();self.archive.live_busy=False;self.job.close()


async def preview(binary,source,target,max_bytes,stop=None):
    """Anteprima H.264 limitata, senza caricare o contattare l'SDK."""
    args=[str(binary),'-nostdin','-hide_banner','-loglevel','error','-i',str(source),'-map','0:v:0','-an','-vf',r'scale=w=min(960\,iw):h=-2','-c:v','libx264','-threads','1','-preset','veryfast','-crf','25','-pix_fmt','yuv420p','-movflags','+frag_keyframe+empty_moov+default_base_moof','-f','mp4','pipe:1']
    process=None;job=KillJob();size=0;deadline=time.monotonic()+300
    try:
        process=await asyncio.create_subprocess_exec(*args,stdin=asyncio.subprocess.DEVNULL,stdout=asyncio.subprocess.PIPE,stderr=asyncio.subprocess.DEVNULL,creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0))
        job.assign(process.pid)
        with Path(target).open('wb') as output:
            while True:
                if stop and stop.is_set() or time.monotonic()>deadline:raise sd.RecordingError('Anteprima interrotta.')
                try:block=await asyncio.wait_for(process.stdout.read(64*1024),1)
                except asyncio.TimeoutError:continue
                if not block:break
                size+=len(block)
                if size>max_bytes:raise sd.RecordingError('Anteprima oltre lo spazio temporaneo disponibile.')
                output.write(block)
        await asyncio.wait_for(process.wait(),5)
        if process.returncode or size<1024:raise sd.RecordingError('Anteprima non disponibile: scaricare il file originale.')
    except BaseException:
        Path(target).unlink(missing_ok=True);raise
    finally:await stop_process(process);job.close()
    return size
