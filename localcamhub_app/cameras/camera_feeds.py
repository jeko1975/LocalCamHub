# Copyright (C) 2026 LocalCamHub contributors; SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Conversione H.264 condivisa dai lettori, con arresto a fine visione."""
import asyncio
from pathlib import Path
import subprocess
import re
import time
from localcamhub_app.cameras import ip_cameras
from localcamhub_app.server import video_engine


# Non appartiene al namespace cam- accettato dal gateway WebRTC.
SOURCE_PREFIX='source-ip-'


def source_name(name):
    if not re.fullmatch(r'cam-ip-[a-z0-9_-]{1,48}-[0-9]{1,2}',name):raise ValueError('Canale IP non valido.')
    return SOURCE_PREFIX+name[len(ip_cameras.PREFIX):]


def shared_url(config,name):
    return 'rtsp://'+video_engine.rtsp(config)+'/'+source_name(name)


def path_specs(config,channels):
    """Un ingresso originale, senza ricodifica, per tutti i consumatori locali."""
    result={}
    for name,channel in channels.items():
        raw={'source':ip_cameras.source_url(channel),'sourceOnDemand':True,'sourceOnDemandStartTimeout':'15s',
             'sourceOnDemandCloseAfter':'5s','rtspTransport':'tcp','record':False}
        # Inserimento della sorgente prima del percorso pubblico che la legge.
        result[source_name(name)]=(raw,name)
        public={'source':'publisher','overridePublisher':False,'record':False} if channel['row']['mode']=='compatible' else {**raw,'source':shared_url(config,name)}
        result[name]=(public,name)
    return result


class Feeds:
    def __init__(self, base,config=None):
        self.config=config if config is not None else {};self.suspended=False
        self.binary=Path(base)/'ffmpeg.exe'
        self.processes={}
        self.last_used={}
        self.locks={}
        self.job=None

    def start(self,name,channel):
        if self.suspended:raise RuntimeError('Motore video in riavvio.')
        if not self.binary.is_file():raise RuntimeError('Motore compatibilità video non installato sul server.')
        args=[str(self.binary),'-nostdin','-hide_banner','-loglevel','error','-rtsp_transport','tcp',
              '-timeout','8000000','-threads','1','-i',shared_url(self.config,name),
              '-map','0:v:0','-an','-sn','-dn','-vf',"scale=w='min(960,iw)':h=-2:force_divisible_by=2",
              '-r','12','-c:v','libx264','-preset','ultrafast','-tune','zerolatency','-profile:v','baseline',
              '-pix_fmt','yuv420p','-threads','1','-b:v','600k','-maxrate','800k','-bufsize','800k',
              '-g','24','-bf','0','-f','rtsp','-rtsp_transport','tcp','rtsp://'+video_engine.rtsp(self.config)+'/'+name]
        # Gli argomenti e l'output del decodificatore non entrano mai nei log.
        process=subprocess.Popen(args,stdin=subprocess.DEVNULL,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,
                                 creationflags=subprocess.CREATE_NO_WINDOW)
        try:
            import win32job
            if self.job is None:
                self.job=win32job.CreateJobObject(None,'')
                info=win32job.QueryInformationJobObject(self.job,win32job.JobObjectExtendedLimitInformation)
                info['BasicLimitInformation']['LimitFlags']=win32job.JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
                win32job.SetInformationJobObject(self.job,win32job.JobObjectExtendedLimitInformation,info)
            win32job.AssignProcessToJobObject(self.job,int(process._handle))
        except Exception:
            process.terminate();process.wait(timeout=5)
            raise RuntimeError('Impossibile avviare il motore compatibilità video.') from None
        self.processes[name]=process;self.last_used[name]=time.monotonic()

    def stop(self,name):
        process=self.processes.pop(name,None);self.last_used.pop(name,None)
        if process and process.poll() is None:
            process.terminate()
            try:process.wait(timeout=3)
            except subprocess.TimeoutExpired:process.kill();process.wait(timeout=3)

    async def ensure(self,name,channel,backend):
        async with self.locks.setdefault(name,asyncio.Lock()):
            process=self.processes.get(name)
            if process is None or process.poll() is not None:
                self.stop(name);self.start(name,channel)
            self.last_used[name]=time.monotonic()
            deadline=time.monotonic()+12
            while time.monotonic()<deadline:
                if self.suspended:raise RuntimeError('Motore video in riavvio.')
                process=self.processes.get(name)
                if process is None or process.poll() is not None:
                    raise RuntimeError('Video non disponibile: controllare IP, password e percorso video.')
                async with backend.get(video_engine.http(self.config,'api_port')+'/v3/paths/get/'+name) as response:
                    if response.status==200 and (await response.json()).get('ready'):return
                await asyncio.sleep(.25)
            raise RuntimeError('Il video non è ancora pronto. Nuovo tentativo in corso.')

    async def reap(self,backend,desired):
        if not self.processes:return
        async with backend.get(video_engine.http(self.config,'api_port')+'/v3/paths/list?itemsPerPage=1000') as response:
            if response.status!=200:return
            readers={p['name']:bool(p.get('readers')) for p in (await response.json()).get('items',[])}
        now=time.monotonic()
        for name in list(self.processes):
            if name not in desired:self.stop(name)
            elif readers.get(name):self.last_used[name]=now
            elif now-self.last_used[name]>20:self.stop(name)

    def close(self):
        for name in list(self.processes):self.stop(name)
        if self.job:self.job.Close();self.job=None
