# Copyright (C) 2026 LocalCamHub contributors; SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Adattatore HCNetSDK isolato: confronto esplicito e impostazioni legacy.

Il flusso microSD (ricerca, download, worker, archivio, targhe) non importa
questo modulo: usa soltanto native_recordings/camera_native. Qui restano il
caricamento della DLL proprietaria, la sessione SDK usata ancora da
camera_control quando le impostazioni native non sono selezionate, e la vecchia
ricerca/download SDK disponibile solo come strumento di confronto chiamato per
nome. L'integrazione finale potra' eliminare il file intero.
"""
from __future__ import annotations
import atexit
from contextlib import contextmanager
import ctypes as C
from datetime import datetime,timedelta
import hashlib
import os
from pathlib import Path
import sys
import threading
import time
from localcamhub_app.cameras import sd_recordings as _sd
from localcamhub_app.cameras.sd_recordings import UTC,U32,I32,U8,U16,RecordingError,RetryableRecordingError,stamp,instant,transfer_timeout

SDK_DIRECTORY=Path(os.environ.get('LOCALCAMHUB_SDK_DIR',str(Path(__file__).resolve().parents[2]/'data'/'sdk')))

def sdk_error(lib,message):
    kind=RetryableRecordingError if lib.NET_DVR_GetLastError() in (5,7,8,9,10,11,14,72,73) else RecordingError
    return kind(message)

class Login(C.Structure):
    _fields_=[('address',C.c_char*129),('transport',U8),('port',U16),('username',C.c_char*64),('password',C.c_char*64),('callback',C.c_void_p),('user',C.c_void_p),('asynchronous',I32),('proxy',U8),('utc',U8),('mode',U8),('https',U8),('proxy_id',I32),('verify',U8),('reserved',U8*119)]
class Time(C.Structure):
    _fields_=[(name,U32) for name in ('year','month','day','hour','minute','second')]
    @classmethod
    def from_date(cls,value):
        return cls(value.year,value.month,value.day,value.hour,value.minute,value.second)
    def date(self):return datetime(self.year,self.month,self.day,self.hour,self.minute,self.second)
class FindCondition(C.Structure):
    _fields_=[('channel',I32),('type',U32),('locked',U32),('card_used',U32),('card',U8*32),('start',Time),('end',Time)]
class PlayCondition(C.Structure):
    _fields_=[('channel',U32),('start',Time),('end',Time),('draw',U8),('stream',U8),('stream_id',U8*32),('course',U8),('download',U8),('optimal',U8),('format',U8),('reserved',U8*26)]
class Found(C.Structure):
    _fields_=[('name',C.c_char*100),('start',Time),('end',Time),('size',U32),('card',U8*32),('locked',U8),('type',U8),('reserved',U8*2)]

def installed(folder=None):
    """True when the official SDK the administrator installed is present; loads nothing."""
    return (Path(folder) if folder is not None else SDK_DIRECTORY).resolve().joinpath('HCNetSDK.dll').is_file()

_sdk=None
_sdk_lock=threading.Lock()
def library():
    global _sdk
    with _sdk_lock:
        if _sdk is not None:return _sdk
        folder=SDK_DIRECTORY.resolve()
        if sys.platform!='win32' or not (folder/'HCNetSDK.dll').is_file():raise RecordingError('Componente SD ufficiale non installato sul server.')
        handles=[]
        try:
            for path in (folder,folder/'HCNetSDKCom'):
                if path.is_dir():handles.append(os.add_dll_directory(str(path)))
            lib=C.WinDLL(str(folder/'HCNetSDK.dll'));lib._directory_handles=handles
            signatures={
                'NET_DVR_Init':([],I32),'NET_DVR_Cleanup':([],I32),'NET_DVR_GetLastError':([],U32),
                'NET_DVR_SetSDKInitCfg':([I32,C.c_void_p],I32),'NET_DVR_SetConnectTime':([U32,U32],I32),'NET_DVR_SetRecvTimeOut':([U32],I32),
                'NET_DVR_GetDVRConfig':([I32,U32,I32,C.c_void_p,U32,C.POINTER(U32)],I32),
                'NET_DVR_Login_V40':([C.POINTER(Login),C.c_void_p],I32),'NET_DVR_Logout':([I32],I32),
                'NET_DVR_FindFile_V30':([I32,C.POINTER(FindCondition)],I32),'NET_DVR_FindNextFile_V30':([I32,C.POINTER(Found)],I32),'NET_DVR_FindClose_V30':([I32],I32),
                'NET_DVR_GetFileByTime_V40':([I32,C.c_char_p,C.POINTER(PlayCondition)],I32),
                'NET_DVR_GetFileByName':([I32,C.c_char_p,C.c_char_p],I32),'NET_DVR_GetDownloadPos':([I32],I32),'NET_DVR_StopGetFile':([I32],I32),
                'NET_DVR_PlayBackControl_V40':([I32,U32,C.c_void_p,U32,C.c_void_p,C.POINTER(U32)],I32)}
            for name,(args,result) in signatures.items():
                function=getattr(lib,name);function.argtypes=args;function.restype=result
            location=C.create_string_buffer(384);location.value=str(folder).encode('mbcs');lib.NET_DVR_SetSDKInitCfg(2,location)
            for command,pattern in ((3,'*crypto*.dll'),(4,'*ssl*.dll')):
                match=next(folder.glob(pattern),None)
                if match:lib.NET_DVR_SetSDKInitCfg(command,C.create_string_buffer(str(match).encode('mbcs')))
            if not lib.NET_DVR_Init():raise RecordingError('Avvio del componente SD non riuscito.')
            lib.NET_DVR_SetConnectTime(4000,1);lib.NET_DVR_SetRecvTimeOut(15000)
            atexit.register(lib.NET_DVR_Cleanup);_sdk=lib;return lib
        except (OSError,UnicodeError,ValueError,AttributeError):
            for handle in handles:handle.close()
            raise RecordingError('Componente SD non disponibile: controllare installazione e architettura.') from None

@contextmanager
def session(row):
    lib=library();login=Login()
    try:
        login.address=row['host'].encode('ascii');login.port=8000
        login.username=row['username'].encode('utf-8');login.password=row['password'].encode('utf-8');login.utc=0
    except (ValueError,UnicodeError,KeyError):raise RecordingError('Accesso SD non configurato correttamente.') from None
    info=C.create_string_buffer(1024);uid=lib.NET_DVR_Login_V40(C.byref(login),info)
    if uid<0:raise sdk_error(lib,'Accesso SD non riuscito: controllare collegamento e credenziali.')
    try:yield lib,uid,info.raw[53] or 1,max(1,info.raw[52])
    finally:lib.NET_DVR_Logout(uid)

def _skew(lib,uid):
    clock=Time();returned=U32()
    if not lib.NET_DVR_GetDVRConfig(uid,118,0,C.byref(clock),C.sizeof(clock),C.byref(returned)):raise sdk_error(lib,'Ora della telecamera SD non disponibile.')
    try:return timedelta(minutes=round((clock.date()-datetime.now()).total_seconds()/60))
    except ValueError:raise RecordingError('Ora della telecamera SD non valida.') from None

def list_events(row,start,end):
    """Ricerca SD tramite DLL, solo per confronto esplicito con native_recordings.list_events."""
    result=[]
    with session(row) as (lib,uid,first,count):
        skew=_skew(lib,uid)
        for channel in range(first,first+min(count,4)):
            cond=FindCondition();cond.channel=channel;cond.type=255;cond.locked=255
            cond.start=Time.from_date((start+skew).astimezone());cond.end=Time.from_date((end+skew).astimezone())
            handle=lib.NET_DVR_FindFile_V30(uid,C.byref(cond))
            if handle<0:raise RecordingError('Ricerca SD non disponibile sulla telecamera.')
            deadline=time.monotonic()+60
            try:
                while time.monotonic()<deadline:
                    found=Found();state=lib.NET_DVR_FindNextFile_V30(handle,C.byref(found))
                    if state==1002:time.sleep(.1);continue
                    if state in (1001,1003):break
                    if state!=1000:raise RecordingError('Ricerca SD interrotta dalla telecamera.')
                    try:begin=(found.start.date()-skew).astimezone(UTC);finish=(found.end.date()-skew).astimezone(UTC)
                    except ValueError:continue
                    if not found.name or found.size<1024 or begin>=finish:continue
                    a=max(start,begin);b=min(end,finish,datetime.now(UTC)-timedelta(minutes=2))
                    if a>=b:continue
                    while a<b:
                        boundary=datetime.fromtimestamp((int(a.timestamp())//300+1)*300,UTC)
                        finish_chunk=min(b,boundary)
                        if finish_chunk==end and end<finish and finish_chunk!=boundary:break
                        ident=hashlib.sha256(found.name+str(channel).encode()+stamp(finish_chunk).encode()).hexdigest()
                        result.append({'id':ident,'token':'NativeRecording_'+str(channel-first+1),'channel':channel,'start':stamp(a),'end':stamp(finish_chunk),
                            'native_name':bytes(found.name),'native_size':max(1024,int(found.size*(finish_chunk-a).total_seconds()/(finish-begin).total_seconds())),
                            'native_start':stamp(begin),'native_end':stamp(finish)})
                        a=finish_chunk
                    if len(result)>10000:raise RecordingError('Troppi filmati: scegliere un intervallo minore.')
                else:raise RecordingError('Ricerca SD troppo lenta: riprovare.')
            finally:lib.NET_DVR_FindClose_V30(handle)
    return sorted({e['id']:e for e in result}.values(),key=lambda e:(e['start'],e['token']))

def download_raw(row,event,raw,max_bytes,stop=None,progress=None):
    """Fornitore grezzo SDK per sd_recordings._download(native=False,_raw_provider=download_raw).

    progress e' il controllo di quota/annullamento di _download e viene invocato a ogni giro.
    """
    raw=Path(raw);expected=int(event['native_size'])
    def check():
        if progress:progress(raw.stat().st_size if raw.exists() else 0)
        if stop and stop.is_set():raise RecordingError('Scaricamento interrotto.')
    with session(row) as (lib,uid,_,__):
        skew=_skew(lib,uid)
        condition=PlayCondition();condition.channel=int(event['channel']);condition.download=1
        condition.start=Time.from_date((instant(event['start'])+skew).astimezone())
        condition.end=Time.from_date((instant(event['end'])+skew).astimezone())
        handle=lib.NET_DVR_GetFileByTime_V40(uid,str(raw.resolve()).encode('mbcs'),C.byref(condition))
        if handle<0:raise sdk_error(lib,'La telecamera non consente il download SD.')
        try:
            if not lib.NET_DVR_PlayBackControl_V40(handle,1,None,0,None,None):raise sdk_error(lib,'Avvio scaricamento SD non riuscito.')
            deadline=time.monotonic()+transfer_timeout(expected);last=0;changed=time.monotonic()
            heartbeat=True;next_heartbeat=0
            while True:
                check()
                now=time.monotonic()
                if heartbeat and now>=next_heartbeat:
                    # Alcuni EZVIZ interrompono il trasferimento senza questo segnale SDK.
                    heartbeat=bool(lib.NET_DVR_PlayBackControl_V40(handle,25,None,0,None,None))
                    next_heartbeat=now+2
                position=lib.NET_DVR_GetDownloadPos(handle);check();current=raw.stat().st_size if raw.exists() else 0
                if position==100:break
                if position<0 or position>100:raise RetryableRecordingError('Trasferimento SD interrotto dalla telecamera.')
                if current>last:last=current;changed=time.monotonic()
                if time.monotonic()>deadline or time.monotonic()-changed>90:raise RetryableRecordingError('Filmato SD incompleto: riprovare.')
                time.sleep(.25)
        finally:lib.NET_DVR_StopGetFile(handle)
    return raw.stat().st_size if raw.exists() else 0

def download(row,event,target,binary,max_bytes,stop=None,compatible=False,progress=None):
    """Confronto esplicito in-process: stessa preparazione MP4 del flusso nativo, trasporto SDK."""
    return _sd._download(row,event,target,binary,max_bytes,stop,compatible,progress,native=False,_raw_provider=download_raw)
