# Copyright (C) 2026 LocalCamHub contributors; SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Ciclo del solo motore video: il gateway e le identita' restano attivi."""
import asyncio
from pathlib import Path
import subprocess
import sys
import threading
import time
import json
import socket
import uuid

DEFAULT_PORTS={'port':9443,'rtc_port':8189,'webrtc_port':8889,'api_port':9997,'rtsp_port':18554}

def ports(config):
    result={k:config.get(k,v) for k,v in DEFAULT_PORTS.items()}
    if any(type(v) is not int or not 1024<=v<=65535 for v in result.values()) or len(set(result.values()))!=len(result):raise ValueError('Usare porte distinte da 1024 a 65535.')
    return result

def http(config,key):return 'http://127.0.0.1:'+str(ports(config)[key])
def rtsp(config):return '127.0.0.1:'+str(ports(config)['rtsp_port'])

def available(host,port,udp=False):
    try:
        with socket.socket(socket.AF_INET,socket.SOCK_DGRAM if udp else socket.SOCK_STREAM) as sock:
            if hasattr(socket,'SO_EXCLUSIVEADDRUSE'):sock.setsockopt(socket.SOL_SOCKET,socket.SO_EXCLUSIVEADDRUSE,1)
            sock.bind((host,port))
        return True
    except OSError:return False

def choose_internal(config,include_rtc=False):
    result=ports(config)
    keys=('webrtc_port','api_port','rtsp_port')+(('rtc_port',) if include_rtc else ())
    for key in keys:
        original=result[key]
        for candidate in [original,*range(min(original+10000,64000),min(original+10000,64000)+32)]:
            if candidate<=65535 and (candidate==original or candidate not in result.values()) and available(config['ip'] if key=='rtc_port' else '127.0.0.1',candidate,key=='rtc_port'):result[key]=candidate;break
        else:raise ValueError('Nessuna porta interna libera nellâ€™intervallo di ricerca.')
    return result

def write_config(base,config):
    p=ports(config);address=config['ip']
    text=f'''logLevel: info
logDestinations: [stdout]
api: yes
apiAddress: 127.0.0.1:{p['api_port']}
rtsp: yes
rtspAddress: 127.0.0.1:{p['rtsp_port']}
rtspTransports: [tcp]
rtmp: no
hls: no
srt: no
moq: no
playback: no
webrtc: yes
webrtcAddress: 127.0.0.1:{p['webrtc_port']}
webrtcLocalUDPAddress: "{address}:{p['rtc_port']}"
webrtcLocalTCPAddress: ""
webrtcIPsFromInterfaces: no
webrtcAdditionalHosts: ["{address}"]
webrtcICEServers2: []
authInternalUsers:
  - user: any
    pass:
    ips: [127.0.0.1, "{address}/32"]
    permissions:
      - action: publish
      - action: read
      - action: api
pathDefaults:
  record: no
paths:
  "~^cam-[a-z0-9_-]{{1,100}}$":
    source: publisher
'''
    path=Path(base)/'mediamtx.yml';temp=path.with_name(path.name+'.'+uuid.uuid4().hex+'.tmp')
    try:temp.write_text(text,encoding='utf8');temp.replace(path)
    finally:temp.unlink(missing_ok=True)

async def apply_ports(app,base,config,chosen):
    async with app['network_lock']:
        if any(config.get(k,DEFAULT_PORTS[k])!=v for k,v in chosen.items() if k!='port'):
            await _apply_ports(app,base,config,chosen)

async def _apply_ports(app,base,config,chosen):
    feeds=app['camera_feeds'];feeds.suspended=True
    try:
        await asyncio.to_thread(feeds.close)
        config.update({k:v for k,v in chosen.items() if k!='port'})
        write_config(base,config);app['engine_restart'].set()
    finally:feeds.suspended=False

async def refresh_network(app,base,config):
    path=app.get('network_config_path')
    if not path or not path.is_file():return False
    chosen=ports(json.loads(path.read_text(encoding='utf-8-sig')))
    if any(config.get(k,DEFAULT_PORTS[k])!=v for k,v in chosen.items() if k!='port'):
        await apply_ports(app,base,config,chosen);return True
    return False

def install_network(app,base,config,admin,filename):
    from aiohttp import web
    path=Path(base)/filename
    app['network_config_path']=path
    app['network_lock']=asyncio.Lock()
    def saved():
        try:return json.loads(path.read_text(encoding='utf-8-sig'))
        except FileNotFoundError:return dict(config)
    async def network(request):
        admin(request,request.method!='GET')
        if request.method=='POST':
            try:
                body=await request.json()
                if not isinstance(body,dict) or set(body)-{'ports','auto'}:raise ValueError('Richiesta non valida.')
                stored=saved()
                if body.get('auto') is True:chosen=choose_internal(stored)
                else:
                    changes=body.get('ports')
                    if not isinstance(changes,dict) or set(changes)-set(DEFAULT_PORTS):raise ValueError('Porte non valide.')
                    chosen=ports({**stored,**changes})
                active=ports(config)
                for key,value in chosen.items():
                    if value!=active[key] and not available(config['ip'] if key in ('port','rtc_port') else '127.0.0.1',value,key=='rtc_port'):raise ValueError('Porta '+str(value)+' gia occupata.')
                stored.update(chosen)
                temp=path.with_name(path.name+'.'+uuid.uuid4().hex+'.tmp')
                try:temp.write_text(json.dumps(stored,indent=2),encoding='utf8');temp.replace(path)
                finally:temp.unlink(missing_ok=True)
                await apply_ports(app,base,config,chosen)
            except (ValueError,OSError) as exc:raise web.HTTPBadRequest(text=str(exc)) from None
        stored=saved();pending=ports(stored)
        return web.json_response({'active':ports(config),'saved':pending,'https_restart_required':pending['port']!=ports(config)['port'],'url':'https://'+config['ip']+':'+str(pending['port'])+'/video.html'})
    app.router.add_get('/api/video-network',network);app.router.add_post('/api/video-network',network)


class KillJob:
    def __init__(self):self.handle=None
    def assign(self,pid):
        if sys.platform!='win32':return
        import win32api,win32con,win32job
        if self.handle is None:
            self.handle=win32job.CreateJobObject(None,'')
            info=win32job.QueryInformationJobObject(self.handle,win32job.JobObjectExtendedLimitInformation)
            info['BasicLimitInformation']['LimitFlags']|=win32job.JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
            win32job.SetInformationJobObject(self.handle,win32job.JobObjectExtendedLimitInformation,info)
        process=win32api.OpenProcess(win32con.PROCESS_SET_QUOTA|win32con.PROCESS_TERMINATE|win32con.PROCESS_QUERY_INFORMATION,False,pid)
        try:win32job.AssignProcessToJobObject(self.handle,process)
        finally:process.Close()
    def close(self):
        if self.handle is not None:self.handle.Close();self.handle=None


def terminate(process):
    if process and process.poll() is None:
        process.terminate()
        try:process.wait(timeout=5)
        except subprocess.TimeoutExpired:process.kill();process.wait(timeout=5)
    if process and process.stdout:process.stdout.close()


def remove_stale_engine(base):
    """Only after binding the gateway: stop leftovers of this exact installation."""
    if sys.platform!='win32':return 0
    import ctypes
    from ctypes import wintypes
    import win32process
    kernel=ctypes.WinDLL('kernel32',use_last_error=True)
    kernel.OpenProcess.argtypes=[wintypes.DWORD,wintypes.BOOL,wintypes.DWORD];kernel.OpenProcess.restype=wintypes.HANDLE
    kernel.QueryFullProcessImageNameW.argtypes=[wintypes.HANDLE,wintypes.DWORD,wintypes.LPWSTR,ctypes.POINTER(wintypes.DWORD)]
    kernel.TerminateProcess.argtypes=[wintypes.HANDLE,wintypes.UINT]
    kernel.WaitForSingleObject.argtypes=[wintypes.HANDLE,wintypes.DWORD]
    kernel.CloseHandle.argtypes=[wintypes.HANDLE]
    expected=(Path(base)/'mediamtx.exe').resolve();stopped=0
    for pid in win32process.EnumProcesses():
        handle=kernel.OpenProcess(0x1000|0x0001|0x100000,False,pid)
        if not handle:continue
        try:
            size=wintypes.DWORD(32768);image=ctypes.create_unicode_buffer(size.value)
            if not kernel.QueryFullProcessImageNameW(handle,0,image,ctypes.byref(size)):continue
            if Path(image.value).resolve()!=expected:continue
            # The handle retains process identity even if its PID is recycled.
            if not kernel.TerminateProcess(handle,0):raise RuntimeError('Impossibile chiudere il motore residuo di questa installazione.')
            if kernel.WaitForSingleObject(handle,5000)!=0:raise RuntimeError('Il motore residuo non termina.')
            stopped+=1
        finally:kernel.CloseHandle(handle)
    return stopped


class Engine:
    def __init__(self,base,log,redact,factory=subprocess.Popen):
        self.base=Path(base);self.log=log;self.redact=redact;self.factory=factory
        self.process=None;self.started=0;self.job=KillJob();self.recovered=False
    def pump(self,process):
        try:
            for line in iter(process.stdout.readline,b''):
                self.log.info('MediaMTX: %s',self.redact(line.decode('utf8',errors='replace').rstrip()))
        except (OSError,ValueError):pass
    async def step(self,restart=False):
        if not self.recovered:
            count=await asyncio.to_thread(remove_stale_engine,self.base);self.recovered=True
            if count:self.log.info('Chiuse %s istanze residue del motore di questa installazione.',count)
        if restart:
            await asyncio.to_thread(terminate,self.process);self.process=None;self.started=0
        if self.process is None or self.process.poll() is not None:
            if self.started and time.monotonic()-self.started<5:return False
            self.process=self.factory([str(self.base/'mediamtx.exe'),str(self.base/'mediamtx.yml')],cwd=str(self.base),stdout=subprocess.PIPE,stderr=subprocess.STDOUT,creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0))
            try:self.job.assign(self.process.pid)
            except Exception:
                await asyncio.to_thread(terminate,self.process);self.process=None
                raise RuntimeError('Impossibile proteggere il processo del motore video.') from None
            self.started=time.monotonic()
            threading.Thread(target=self.pump,args=(self.process,),daemon=True).start()
            self.log.info('Motore WebRTC avviato.')
            return True
        return False
    async def close(self):
        try:await asyncio.to_thread(terminate,self.process)
        finally:self.process=None;self.job.close()


def reset_sessions(app):
    # I token utenti, la scelta della webcam e i consensi non sono ricreati.
    for key in ('pending_publish','active_audio','publish_sessions'):app[key].clear()
