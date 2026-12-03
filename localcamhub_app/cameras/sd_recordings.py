# Copyright (C) 2026 LocalCamHub contributors; SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Acquisizione microSD Python senza DLL proprietarie.

Ricerca e download usano solo native_recordings/camera_native. Il vecchio
adattatore HCNetSDK vive in sd_recordings_sdk: e' caricato solo se un chiamante
legacy (camera_control, impostazioni non native) chiede per nome i simboli
riesportati qui sotto, mai dal flusso SD.
"""
from __future__ import annotations
import ctypes as C
from datetime import datetime,timezone
import json
import os
import re
from pathlib import Path
import subprocess
import sys
import threading
import time

UTC=timezone.utc
# Alias ctypes puri (nessuna DLL): restano qui per compatibilita' con camera_control.
U32=C.c_uint32;I32=C.c_int32;U8=C.c_uint8;U16=C.c_uint16
import logging
LOG=logging.getLogger('localcamhub.sd')

class RecordingError(RuntimeError):pass
class RetryableRecordingError(RecordingError):pass
class WorkerInterruptedError(RecordingError):pass

def error_reason(error):
    if isinstance(error,WorkerInterruptedError):return 'worker_exit'
    return {
        'Richiesta SD temporaneamente rifiutata dalla telecamera: riprovare.':'temporary_device_refusal',
        'La telecamera non consente il download SD.':'device_refused',
        'Collegamento SD non disponibile: riprovare.':'connection_unavailable',
        'La telecamera ha chiuso il trasferimento SD: riprovare.':'connection_closed',
        'Trasferimento SD in attesa della rete: riprovare.':'network_timeout',
        'Lettura SD interrotta: riprovare.':'network_read',
        'Invio del comando SD interrotto: riprovare.':'network_send',
        'La telecamera SD non ha completato il trasferimento: riprovare.':'transfer_timeout',
        'Filmato oltre lo spazio disponibile.':'space_limit',
        'Filmato SD non leggibile: riprovare o verificare la memoria.':'invalid_video',
        'Durata del filmato SD incompleta: copia non accettata.':'incomplete_duration',
        'La telecamera non ha completato il filmato SD: riprovare.':'incomplete_transfer',
        'Filmato SD incompleto: la copia verra ritentata.':'incomplete_transfer',
        'Scaricamento interrotto.':'cancelled',
    }.get(str(error),'unclassified')

def validation_diagnostic(value):
    if type(value) is not dict or set(value)!={'cause','expected_s','actual_s','actual_known','probe_exitcode','raw_bytes','mp4_bytes'}:return None
    if type(value['cause']) is not str or value['cause'] not in ('probe_exit','probe_missing_duration','duration_short') or type(value['actual_known']) is not bool:return None
    if any(type(value[key]) not in (int,float) for key in ('expected_s','actual_s')) or not 0<value['expected_s']<=300:return None
    if not (0<=value['actual_s']<=366*86400 if value['actual_known'] else value['actual_s']==-1):return None
    if any(type(value[key]) is not int for key in ('probe_exitcode','raw_bytes','mp4_bytes')) or not -(2**31)<=value['probe_exitcode']<2**32 or any(not 0<=value[key]<2**63 for key in ('raw_bytes','mp4_bytes')):return None
    return dict(value)

_diagnostic_cycle_number=0
_diagnostic_cycle_lock=threading.Lock()

def next_diagnostic_cycle():
    """Ephemeral numeric join token, unique only within this gateway process."""
    global _diagnostic_cycle_number
    with _diagnostic_cycle_lock:
        _diagnostic_cycle_number+=1
        return _diagnostic_cycle_number

def download_diagnostic(value):
    """Strict internal-only allowlist. Invalid metadata is dropped as a unit."""
    if type(value) is not dict or not {'phase','cause'}<=set(value):return None
    # Numeric transport details of camera_native.Session.download (2026-11-27): unexpected
    # block kind/size, seconds since login, values announced by block 19, a second block 19.
    numeric=('unexpected_kind','unexpected_size','seconds_since_login','announced_bytes','announced_seconds','announced_frames')
    allowed={'phase','cause','raw_bytes','mp4_bytes','block_count','header_seen','eof_received','attempt','second_header',
             'end_cause','control_status',*numeric}
    if not set(value)<=allowed:return None
    if any(key in value and (type(value[key]) is not int or not 0<=value[key]<2**32) for key in numeric):return None
    causes={
        'native_open':{'transport_error','operation_error','connection_closed','network_timeout','network_read','network_send','temporary_device_refusal','device_refused','invalid_frame','cancelled'},
        'native_receive':{'transport_error','operation_error','connection_closed','network_timeout','network_read','network_send','invalid_block','invalid_header','space_limit','cancelled'},
        'acquire':{'acquire_error','space_limit','cancelled'},
        'prepare':{'prepare_error','space_limit','cancelled'},
        'duration':{'duration_error','probe_exit','probe_missing_duration','duration_short','space_limit','cancelled'},
        'decode':{'decode_error','space_limit','cancelled'},
        'worker':{'worker_error','worker_exit','worker_timeout','space_limit','cancelled'}}
    if type(value['phase']) is not str or value['phase'] not in causes or type(value['cause']) is not str or value['cause'] not in causes[value['phase']]:return None
    for key,limit in (('raw_bytes',900*1024**2),('mp4_bytes',2**40),('block_count',2**24),('attempt',3)):
        if key in value and (type(value[key]) is not int or not (1 if key=='attempt' else 0)<=value[key]<=limit):return None
    if any(key in value and type(value[key]) is not bool for key in ('header_seen','eof_received','second_header')):return None
    if 'end_cause' in value and value['end_cause'] not in ('empty_stream','short_stream','control_frame','invalid_block'):return None
    if 'control_status' in value and (type(value['control_status']) is not int or not 0<=value['control_status']<=2**16):return None
    return dict(value)

def _failure_metadata(error):
    result={}
    for name,validate in (('download_diagnostic',download_diagnostic),('validation',validation_diagnostic)):
        try:
            value=validate(getattr(error,name,None))
            if value is not None:result[name]=value
        except Exception:continue  # Metadata observers cannot replace the error.
    return result

def _copy_failure_metadata(error,result):
    for name,validate in (('download_diagnostic',download_diagnostic),('validation',validation_diagnostic)):
        try:
            value=validate(result.get(name))
            if value is not None:setattr(error,name,value)
        except Exception:continue  # A failed getter/schema/setter drops this field.
    return error

def _add_failure_metadata(response,error):
    try:response.update(_failure_metadata(error))
    except Exception:pass  # Preserve the response built by the functional handler.

def _annotate_download_failure(error,phase,raw,target,observed):
    metadata=_failure_metadata(error)
    value=metadata.get('download_diagnostic')
    if value is None:
        validation=metadata.get('validation')
        if phase=='worker' and validation is not None:phase='duration'
        cause=validation['cause'] if phase=='duration' and validation is not None else {'acquire':'acquire_error','prepare':'prepare_error','duration':'duration_error','decode':'decode_error','worker':'worker_error'}[phase]
        try:reason=error_reason(error)
        except Exception:reason='unclassified'
        if reason in ('space_limit','cancelled'):cause=reason
        elif phase=='worker' and reason in ('worker_exit','transfer_timeout'):cause='worker_exit' if reason=='worker_exit' else 'worker_timeout'
        value={'phase':phase,'cause':cause,**observed}
    for key,path,limit in (('raw_bytes',raw,900*1024**2),('mp4_bytes',target,2**40)):
        if key in value:continue
        try:size=path.stat().st_size
        except OSError:continue
        if 0<=size<=limit:value[key]=size
    safe=download_diagnostic(value)
    if safe is not None:_copy_failure_metadata(error,{'download_diagnostic':safe})

def log_event_failure(error,cycle,case):
    """No identity, device response, exact time, path or arbitrary error string."""
    try:
        if any(type(x) is not int or not 1<=x<=2**63-1 for x in (cycle,case)):return False
        value={'diagnostic_cycle':cycle,'diagnostic_case':case,**_failure_metadata(error)}
        LOG.warning('sd_event_failure diagnostic=%s',json.dumps(value,ensure_ascii=True,sort_keys=True,separators=(',',':')))
        return True
    except Exception:return False  # Only this new diagnostic observer is optional.

def log_validation_failure(value):
    try:
        value=validation_diagnostic(value)
        if value is None:return
        LOG.warning('sd_validation_failed stage=duration cause=%s expected_s=%.3f actual_s=%.3f actual_known=%s probe_exitcode=%d raw_bytes=%d mp4_bytes=%d',value['cause'],value['expected_s'],value['actual_s'],value['actual_known'],value['probe_exitcode'],value['raw_bytes'],value['mp4_bytes'])
    except Exception:return



def stamp(value):return value.astimezone(UTC).strftime('%Y-%m-%dT%H:%M:%SZ')
def instant(value):return datetime.fromisoformat(value.replace('Z','+00:00')).astimezone(UTC)
# Simboli dell'adattatore SDK isolato, riesportati per nome per i chiamanti legacy
# (camera_control.sd.session/sd.sdk_error, test di compatibilita'). Il modulo
# sd_recordings_sdk viene importato solo al primo accesso esplicito a uno di essi.
# 2026-11-30, owner decision: the worker download went back to the original SDK because the
# native SessionV2 path left the same H8c clips incomplete (a second header block after every
# announced byte). Fixed in camera_native.Session.download (SD_SECOND_HEADER_CONTINUES, bench
# tools/sd_download_bench.py) and verified byte-identical to the SDK on C6N and C90; owner
# decision of the same day: native again once the H8c checks pass. True puts the download back
# on sd_recordings_sdk.download_raw (kept for a few days as the way back).
WORKER_DOWNLOAD_SDK=False
# Seconds an SD clip may run short of the requested interval. It was 2; on 2026-11-30 the owner
# asked to relax it by a few seconds: without the end-of-request margin (like the SDK), the H8c
# deliver clips 2.1 to 3.9 s short because the end is rounded to a keyframe. Shorter than 4 s
# below the interval is still rejected.
DURATION_TOLERANCE_S=4
_SDK_EXPORTS=frozenset({'SDK_DIRECTORY','sdk_error','Login','Time','FindCondition','PlayCondition','Found','library','session'})

def __getattr__(name):
    if name=='_sdk':
        module=sys.modules.get('localcamhub_app.cameras.sd_recordings_sdk')
        return None if module is None else module._sdk
    if name in _SDK_EXPORTS:
        from localcamhub_app.cameras import sd_recordings_sdk
        return getattr(sd_recordings_sdk,name)
    raise AttributeError(f'module {__name__!r} has no attribute {name!r}')

class Device:
    def __init__(self,row):self.row=row
    def discover(self):return self
    def list_events(self,start,end):
        return retry_worker('list',self.row,start=stamp(start),end=stamp(end))

def check_complete(position,size,expected):
    if position!=100 or size<1024 or size<expected:
        raise RetryableRecordingError('Filmato SD incompleto: la copia verra ritentata.')

def transfer_timeout(expected):
    # Alcune SD inviano a raffiche lente: non assumere almeno 1 Mbit/s costante.
    return max(180,min(1500,max(0,int(expected))/(16*1024)+90))

def _download(row,event,target,binary,max_bytes,stop=None,compatible=False,progress=None,native=True,*,_raw_provider=None,_full_validator=None,_probe_runner=None,_process_memory_bytes=None,_preserve_av_streams=False):
    """Scarica un intervallo SD di massimo cinque minuti, verifica fine e durata e produce MP4."""
    if type(_preserve_av_streams) is not bool:raise RecordingError('Private stream policy must be boolean.')
    target=Path(target);raw=target.with_suffix('.sdk.part');process=None;job=None;diagnostic_phase='acquire';observed={}
    def size():return sum(p.stat().st_size for p in (raw,target) if p.exists())
    def check(written=0):
        # Providers report bytes already handed to the writer: disk sizes can lag behind buffering.
        raw_size=max(int(written),raw.stat().st_size if raw.exists() else 0);total=max(size(),raw_size)
        if progress:progress(total)
        if total>max_bytes or raw_size>900*1024**2:raise RecordingError('Filmato oltre lo spazio disponibile.')
        if stop and stop.is_set():raise RecordingError('Scaricamento interrotto.')
    try:
        expected=int(event['native_size'])
        duration=(instant(event['end'])-instant(event['start'])).total_seconds()
        if not 0<duration<=300:raise RecordingError('Intervallo SD non valido.')
        if _raw_provider is None:
            # Nessun ripiego implicito sulla DLL: il confronto SDK passa da sd_recordings_sdk.download.
            if not native:raise RecordingError('Percorso SD proprietario non selezionabile qui.')
            from localcamhub_app.cameras import native_recordings
            raw_provider=native_recordings.download_raw
        else:
            raw_provider=_raw_provider
        raw_provider(row,event,raw,max_bytes,stop=stop,progress=check)
        position=100  # Every raw provider must fail unless the transfer reached its explicit end.
        if _raw_provider is None:observed={'header_seen':True,'eof_received':True}
        diagnostic_phase='prepare'
        check_complete(position,raw.stat().st_size if raw.exists() else 0,1024)
        offset=0
        # La transcodifica della sola anteprima garantisce la riproduzione H.265 anche nei browser privi di decoder.
        # Native time downloads can include the preceding keyframe. Keep their
        # complete returned tail; trimming from zero would drop the requested end.
        args=[str(binary),'-nostdin','-hide_banner','-loglevel','error','-ss',str(offset),'-i',str(raw)]
        if not native:args+=['-t',str(duration)]
        args+=['-map','0:v','-map','0:a?'] if _preserve_av_streams else ['-map','0:v:0','-map','0:a:0?']
        args+=['-vf',r'scale=w=min(960\,iw):h=-2','-c:v','libx264','-threads','2','-preset','veryfast','-crf','23','-pix_fmt','yuv420p'] if compatible else ['-c:v','copy']
        args+=['-c:a','copy' if _preserve_av_streams else 'aac','-movflags','+faststart','-f','mp4','-y',str(target)]
        process=subprocess.Popen(args,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0))
        if sys.platform=='win32':
            import win32job
            job=win32job.CreateJobObject(None,'');info=win32job.QueryInformationJobObject(job,win32job.JobObjectExtendedLimitInformation)
            info['BasicLimitInformation']['LimitFlags']|=win32job.JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
            if _process_memory_bytes is not None:
                info['BasicLimitInformation']['LimitFlags']|=win32job.JOB_OBJECT_LIMIT_PROCESS_MEMORY
                info['ProcessMemoryLimit']=int(_process_memory_bytes)
            win32job.SetInformationJobObject(job,win32job.JobObjectExtendedLimitInformation,info);win32job.AssignProcessToJobObject(job,int(process._handle))
        deadline=time.monotonic()+max(120,min(3600,duration*3))
        while process.poll() is None:
            check()
            if time.monotonic()>deadline:raise RecordingError('Preparazione del video SD troppo lenta.')
            time.sleep(.25)
        check()
        if process.returncode or not target.exists() or target.stat().st_size<1024:raise RecordingError('Filmato SD non leggibile: riprovare o verificare la memoria.')
        diagnostic_phase='duration'
        probe_command=[str(binary),'-nostdin','-hide_banner','-i',str(target),'-t','0','-f','null','NUL' if sys.platform=='win32' else '/dev/null']
        verify=(_probe_runner(probe_command,20,check) if _probe_runner is not None else
            subprocess.run(probe_command,capture_output=True,timeout=20,creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0)))
        match=re.search(rb'Duration: (\d+):(\d+):(\d+(?:\.\d+)?)',verify.stderr)
        length=sum(float(v)*scale for v,scale in zip(match.groups(),(3600,60,1))) if match else 0
        if verify.returncode or length<max(.1,duration-DURATION_TOLERANCE_S):
            cause='probe_exit' if verify.returncode else 'probe_missing_duration' if match is None else 'duration_short'
            error=RetryableRecordingError('Durata del filmato SD incompleta: copia non accettata.')
            error.validation={'cause':cause,'expected_s':duration,'actual_s':length if match is not None else -1,'actual_known':match is not None,'probe_exitcode':int(verify.returncode),'raw_bytes':raw.stat().st_size if raw.exists() else 0,'mp4_bytes':target.stat().st_size if target.exists() else 0}
            try:log_validation_failure(error.validation)
            except Exception:pass
            raise error
        if _full_validator is not None:
            diagnostic_phase='decode'
            check()
            _full_validator(target,duration,check)
            check()
        return target.stat().st_size
    except BaseException as error:
        try:_annotate_download_failure(error,diagnostic_phase,raw,target,observed)
        except Exception:pass
        if process and process.poll() is None:process.kill();process.wait(timeout=5)
        target.unlink(missing_ok=True);raise
    finally:
        raw.unlink(missing_ok=True)
        if job is not None:job.Close()


def _worker(operation,row,*,stop=None,progress=None,**values):
    """Isola DLL proprietarie e attese di rete: il gateway puo' interrompere l'intero lavoro."""
    if stop and stop.is_set():raise RecordingError('Scaricamento interrotto.')
    environment = None
    if getattr(sys, 'frozen', False):
        command = [sys.executable, '--sd-worker']
    else:
        command = [sys.executable, '-u', '-P', '-m', 'localcamhub_app.cameras.sd_recordings', '--sd-worker']
        environment = os.environ.copy()
        source_root = str(Path(__file__).resolve().parents[2])
        existing_path = environment.get('PYTHONPATH')
        environment['PYTHONPATH'] = os.pathsep.join(filter(None, (source_root, existing_path)))
    payload=json.dumps({'operation':operation,'row':row,**values},ensure_ascii=True).encode('utf-8')
    process=None;job=None;input_data=payload
    target=Path(values['target']) if operation=='download' else None
    duration=(instant(values['event']['end'])-instant(values['event']['start'])).total_seconds() if operation=='download' else 0
    deadline=time.monotonic()+(90 if operation=='control' else 240 if operation=='list' else min(1800,transfer_timeout(values['event']['native_size'])+max(120,duration*3)))
    try:
        process=subprocess.Popen(command,stdin=subprocess.PIPE,stdout=subprocess.PIPE,stderr=subprocess.DEVNULL,env=environment,creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0))
        if sys.platform=='win32':
            import win32job
            job=win32job.CreateJobObject(None,'');info=win32job.QueryInformationJobObject(job,win32job.JobObjectExtendedLimitInformation)
            info['BasicLimitInformation']['LimitFlags']|=win32job.JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
            win32job.SetInformationJobObject(job,win32job.JobObjectExtendedLimitInformation,info);win32job.AssignProcessToJobObject(job,int(process._handle))
        while True:
            if stop and stop.is_set():raise RecordingError('Scaricamento interrotto.')
            if time.monotonic()>deadline:raise RetryableRecordingError('La telecamera SD non ha completato il trasferimento: riprovare.')
            if target:
                total=sum(p.stat().st_size for p in (target,target.with_suffix('.sdk.part')) if p.exists())
                if progress:progress(total)
                if total>values['max_bytes']:raise RecordingError('Filmato oltre lo spazio disponibile.')
            try:
                output,_=process.communicate(input=input_data,timeout=.5);break
            except subprocess.TimeoutExpired:input_data=None
        if process.returncode:
            LOG.warning('sd_worker_exit operation=%s pid=%d exitcode=%d',operation if operation in ('list','download','control') else 'unknown',int(process.pid),int(process.returncode))
            raise WorkerInterruptedError('Il componente SD ha interrotto il lavoro: riprovare.')
        if len(output)>8*1024**2:raise RecordingError('Risposta del componente SD oltre limite.')
        line=next((line[len(b'NG_SD_RESULT:'):] for line in output.splitlines() if line.startswith(b'NG_SD_RESULT:')),None)
        if not line:raise RecordingError('Risposta del componente SD non valida.')
        result=json.loads(line)
        if not result.get('ok'):
            try:log_validation_failure(result.get('validation'))
            except Exception:pass
            kind=RetryableRecordingError if result.get('retryable') is True else RecordingError
            error=kind(result.get('message','Operazione SD non completata.'))
            try:_copy_failure_metadata(error,result)
            except Exception:pass
            raise error
        return result['result']
    except BaseException as error:
        if target:
            try:_annotate_download_failure(error,'worker',target.with_suffix('.sdk.part'),target,{})
            except Exception:pass
        if process and process.poll() is None:process.kill();process.wait(timeout=5)
        if target:target.unlink(missing_ok=True)
        raise
    finally:
        if job is not None:job.Close()
        if target:target.with_suffix('.sdk.part').unlink(missing_ok=True)

def download(row,event,target,binary,max_bytes,stop=None,compatible=False,progress=None):
    item=dict(event)
    if isinstance(item.get('native_name'),bytes):item['native_name']=item['native_name'].hex()
    return retry_worker('download',row,event=item,target=str(Path(target).resolve()),binary=str(binary),max_bytes=max_bytes,compatible=compatible,stop=stop,progress=progress)

def retry_worker(operation,row,*,stop=None,**values):
    for attempt in range(3):
        if stop and stop.is_set():raise RecordingError('Scaricamento interrotto.')
        try:return _worker(operation,row,stop=stop,**values)
        except RetryableRecordingError as error:
            try:
                diagnostic=_failure_metadata(error).get('download_diagnostic')
                if diagnostic is not None:_copy_failure_metadata(error,{'download_diagnostic':{**diagnostic,'attempt':attempt+1}})
            except Exception:pass
            LOG.warning('sd_retry operation=%s attempt=%d reason=%s',operation,attempt+1,error_reason(error))
            if attempt==2:raise
            delay=2*(attempt+1)
            if stop:
                if stop.wait(delay):raise RecordingError('Scaricamento interrotto.')
            else:time.sleep(delay)

def worker_main():
    # Il bootloader windowed non crea sys.stdin/stdout: recupera soltanto le pipe ereditate.
    def pipe(number,mode):
        import msvcrt
        function=C.windll.kernel32.GetStdHandle;function.argtypes=[I32];function.restype=C.c_void_p
        handle=function(number)
        if not handle or handle==C.c_void_p(-1).value:raise RecordingError('Canale SD interno non disponibile.')
        fd=msvcrt.open_osfhandle(handle,(os.O_RDONLY if mode=='rb' else os.O_WRONLY)|os.O_BINARY)
        return os.fdopen(fd,mode,closefd=False)
    incoming=sys.stdin.buffer if sys.stdin is not None else pipe(-10,'rb')
    outgoing=sys.stdout.buffer if sys.stdout is not None else pipe(-11,'wb')
    try:
        data=json.loads(incoming.read(65537))
        if data['operation']=='list':
            from localcamhub_app.cameras import native_recordings
            result=native_recordings.list_events(data['row'],instant(data['start']),instant(data['end']))
            for item in result:item['native_name']=item['native_name'].hex()
        elif data['operation']=='control':
            from localcamhub_app.cameras import camera_control
            result=camera_control.run(data['row'],data['request'])
        elif data['operation']=='download':
            item=data['event'];item['native_name']=bytes.fromhex(item['native_name'])
            # Official SDK only when chosen by the administrator at server start (camera_backend).
            from localcamhub_app.cameras import camera_backend
            if WORKER_DOWNLOAD_SDK or camera_backend.hikvision()=='sdk':
                from localcamhub_app.cameras import sd_recordings_sdk
                result=_download(data['row'],item,Path(data['target']),Path(data['binary']),int(data['max_bytes']),compatible=data['compatible'],native=False,_raw_provider=sd_recordings_sdk.download_raw)
            else:
                result=_download(data['row'],item,Path(data['target']),Path(data['binary']),int(data['max_bytes']),compatible=data['compatible'],native=True)
        else:raise RecordingError('Operazione SD non valida.')
        response={'ok':True,'result':result}
    except RetryableRecordingError as exc:
        response={'ok':False,'message':str(exc),'retryable':True}
        _add_failure_metadata(response,exc)
    except RecordingError as exc:
        response={'ok':False,'message':str(exc)};_add_failure_metadata(response,exc)
    except ValueError as exc:
        response={'ok':False,'message':'Parametri non validi: controllare valori, intervalli e opzioni supportate.'};_add_failure_metadata(response,exc)
    except Exception as exc:
        response={'ok':False,'message':'Operazione non riuscita: riprovare o verificare il collegamento.'};_add_failure_metadata(response,exc)
    outgoing.write(('NG_SD_RESULT:'+json.dumps(response,ensure_ascii=True)+'\n').encode('utf-8'));outgoing.flush()
    # Alcuni firmware bloccano Cleanup anche dopo il risultato: il processo dedicato ha finito.
    os._exit(0)

if __name__=='__main__' and sys.argv[1:]==['--sd-worker']:
    # Adapters must share these exception types when this file is the entry point.
    sys.modules['localcamhub_app.cameras.sd_recordings']=sys.modules[__name__]
    worker_main()
