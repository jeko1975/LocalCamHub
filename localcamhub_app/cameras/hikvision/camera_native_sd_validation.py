# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Bounded full A/V decode; no frame arrays, raw diagnostics or sound output.

Success establishes that FFmpeg decoded the retained output, not that every
original source frame was captured. Production support is Windows only.
"""
from dataclasses import dataclass
from pathlib import Path
import hashlib,os,subprocess,sys,threading,time
from localcamhub_app.cameras.hikvision.camera_native_sd_finite import finite_number

class MediaValidationError(RuntimeError):pass
class MediaValidationCancelled(MediaValidationError):pass
class MediaValidationDeadline(MediaValidationError):pass

@dataclass(frozen=True)
class DecodeReceipt:
    all_output_video_and_audio_decoded:bool
    elapsed_s:float
    source_frame_completeness_proven:bool=False

def hash_file(path,check=lambda:None):
    digest=hashlib.sha256()
    with Path(path).open('rb') as source:
        while True:
            check();chunk=source.read(1024*1024)
            if not chunk:break
            digest.update(chunk)
    check();return digest.hexdigest()

def _job(process,memory_bytes):
    if sys.platform!='win32':raise MediaValidationError('Full media validation supports Windows only.')
    import win32job
    job=win32job.CreateJobObject(None,'')
    try:
        if process.poll() is not None:job.Close();return None
        info=win32job.QueryInformationJobObject(job,win32job.JobObjectExtendedLimitInformation)
        flags=win32job.JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE|win32job.JOB_OBJECT_LIMIT_PROCESS_MEMORY|win32job.JOB_OBJECT_LIMIT_ACTIVE_PROCESS
        info['BasicLimitInformation']['LimitFlags']=flags
        info['BasicLimitInformation']['ActiveProcessLimit']=1
        info['ProcessMemoryLimit']=memory_bytes
        win32job.SetInformationJobObject(job,win32job.JobObjectExtendedLimitInformation,info)
        win32job.AssignProcessToJobObject(job,int(process._handle))
        return job
    except BaseException:
        job.Close()
        if process.poll() is not None:return None
        raise

def _run_bounded(command,*,deadline,stop,check,stderr_limit=65536,memory_bytes=1024**3,_popen=subprocess.Popen,_capture_probe=False,_capture_stdout=False,stdout_limit=32768):
    """Drain a bounded diagnostic stream while polling cancel/access/deadline.

    No diagnostic bytes are retained or logged. A log flood terminates safely.
    The Windows Job limits child memory/process count and kills descendants.
    """
    finite_number(deadline,'deadline')
    if type(stderr_limit) is not int or not 0<stderr_limit<=65536:raise ValueError('Invalid stderr bound.')
    if type(stdout_limit) is not int or not 0<stdout_limit<=32768:raise ValueError('Invalid stdout bound.')
    if type(memory_bytes) is not int or not 64*1024**2<=memory_bytes<=1024**3:raise ValueError('Invalid process memory bound.')
    process=None;job=None;readers=[];overflow=threading.Event();drain_error=threading.Event();diagnostic=threading.Event();captured=bytearray();output=bytearray()
    def control():
        if stop is not None and stop.is_set():raise MediaValidationCancelled('Media validation cancelled.')
        if time.monotonic()>=deadline:raise MediaValidationDeadline('Media validation deadline reached.')
        check()
    control()
    try:
        process=_popen(command,stdin=subprocess.DEVNULL,stdout=subprocess.PIPE if _capture_stdout else subprocess.DEVNULL,stderr=subprocess.PIPE,
            creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0))
        job=_job(process,memory_bytes)
        def drain(pipe,limit,destination,diagnostics=False):
            count=0
            try:
                while True:
                    chunk=pipe.read(8192)
                    if not chunk:return
                    if diagnostics and chunk.strip():diagnostic.set()
                    count+=len(chunk)
                    if count>limit:overflow.set();return
                    if destination is not None:destination.extend(chunk)
            except (OSError,ValueError):drain_error.set()
        streams=[(process.stderr,stderr_limit,captured if _capture_probe else None,True)]
        if _capture_stdout:streams.append((process.stdout,stdout_limit,output,False))
        for args in streams:
            reader=threading.Thread(target=drain,args=args,name='media-validator-drain',daemon=True);readers.append(reader);reader.start()
        while process.poll() is None:
            control()
            if overflow.is_set():raise MediaValidationError('Media decoder diagnostic limit exceeded.')
            if drain_error.is_set():raise MediaValidationError('Media decoder output drain failed.')
            time.sleep(.025)
        for reader in readers:reader.join(timeout=2)
        control()
        if any(reader.is_alive() for reader in readers) or drain_error.is_set():raise MediaValidationError('Media decoder output drain incomplete.')
        if overflow.is_set():raise MediaValidationError('Media decoder diagnostic limit exceeded.')
        if _capture_probe:return subprocess.CompletedProcess(command,process.returncode,stdout=bytes(output),stderr=bytes(captured))
        if process.returncode:raise MediaValidationError('Full media decode failed.')
        # FFmpeg can conceal damage and still exit zero. With loglevel=error,
        # any diagnostic is a failed strict decode, never a silently valid file.
        if diagnostic.is_set():raise MediaValidationError('Media decoder reported errors.')
        return subprocess.CompletedProcess(command,process.returncode,stdout=bytes(output),stderr=b'')
    finally:
        if process is not None:
            if process.poll() is None:
                process.kill()
                try:process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    if job is not None:job.Close();job=None
                    process.wait(timeout=5)
            for reader in readers:reader.join(timeout=2)
            if process.stderr is not None:process.stderr.close()
            if process.stdout is not None:process.stdout.close()
        if job is not None:job.Close()

def validate_full_decode(binary,path,expected_duration_s,*,deadline=None,stop=None,check=lambda:None):
    finite_number(expected_duration_s,'duration',positive=True,maximum=300)
    if deadline is not None:finite_number(deadline,'deadline')
    began=time.monotonic()
    # Scale for five-minute high-resolution recordings, and respect caller bounds.
    stage_deadline=began+max(120,min(3600,expected_duration_s*6))
    effective_deadline=min(stage_deadline,deadline) if deadline is not None else stage_deadline
    command=[str(binary),'-nostdin','-hide_banner','-loglevel','error','-xerror','-err_detect','explode',
        '-threads','2','-i',str(path),'-map','0:v','-map','0:a?','-threads','2','-f','null','NUL']
    _run_bounded(command,deadline=effective_deadline,stop=stop,check=check)
    return DecodeReceipt(True,time.monotonic()-began)

def run_duration_probe(command,timeout,check,*,deadline,stop):
    """Bounded replacement runner for the SAME existing duration probe command.

    Returns bounded stderr for the original duration regex/error threshold. No
    decoder diagnostics are logged; timeout20 is the existing metadata bound.
    """
    finite_number(deadline,'deadline');finite_number(timeout,'probe timeout',positive=True,maximum=3600)
    return _run_bounded(command,deadline=min(deadline,time.monotonic()+timeout),stop=stop,check=check,_capture_probe=True)
