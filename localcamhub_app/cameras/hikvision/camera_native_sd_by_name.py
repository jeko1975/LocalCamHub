# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Private staged composition, no HTTP/worker registration or SDK gate changes.

Caller supplies a dedicated already-authorized native session and ongoing access
check. Output is published only after the original duration gate and full decode.
No fixture oracle or inference of source-frame completeness is part of this API.
"""
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
import os,tempfile,time
from localcamhub_app.cameras.hikvision import camera_native_download_name_transport as transport
from localcamhub_app.cameras.hikvision.camera_native_sd_validation import validate_full_decode,run_duration_probe,hash_file,MediaValidationCancelled,MediaValidationDeadline
from localcamhub_app.cameras.hikvision.camera_native_sd_finite import finite_number
from localcamhub_app.cameras.hikvision.camera_native_sd_publication import ReadSeal,OwnedScratch
from localcamhub_app.cameras.hikvision.camera_native_sd_sealed import validate_initial,seal_prepared
from localcamhub_app.cameras.hikvision.camera_native_sd_streams import read_schema,fingerprints,compare_preservation

@dataclass(frozen=True)
class ValidatedRecording:
    bytes_written:int
    sha256:str
    protocol_end_received:bool
    original_duration_gate_passed:bool
    all_output_video_and_audio_decoded:bool
    all_raw_video_and_audio_decoded:bool
    recorded_av_streams_preserved:bool
    source_frame_completeness_proven:bool=False

def download_verified(session,name,event,target,binary,max_bytes,*,download_pipeline,check_access,stop=None,deadline=None,progress=None):
    """Use proposed _download's private callable hooks, without global mutation.

    check_access must enforce the caller's current per-user/device/job scope.
    This function owns no login, user identity, shared recovery cursor or retry.
    A single dedicated session/SD slot is a caller prerequisite.
    """
    if os.name!='nt':raise RuntimeError('Verified recording composition supports Windows only.')
    if deadline is not None:finite_number(deadline,'deadline')
    finite_number(getattr(session,'deadline',None),'session deadline')
    if not callable(check_access) or not callable(download_pipeline):raise TypeError('Private pipeline/access callbacks required.')
    if type(max_bytes) is not int or not 1024<=max_bytes<=900*1024**2:raise ValueError('Invalid byte quota.')
    if stop is None:stop=getattr(session,'stop',None)
    elif getattr(session,'stop',None) is not stop:raise ValueError('Transport and pipeline must share the same cancellation event.')
    target=Path(target)
    if target.exists():raise FileExistsError('Existing output is preserved.')
    duration=(datetime.fromisoformat(event['end'].replace('Z','+00:00'))-datetime.fromisoformat(event['start'].replace('Z','+00:00'))).total_seconds()
    finite_number(duration,'duration',positive=True,maximum=300)
    receipts=[];decode=[];raw_decode=[];raw_schemas=[];raw_hashes=[];lease=None
    if deadline is None:deadline=time.monotonic()+max(1800,duration*20)
    def control():
        if stop is not None and stop.is_set():raise MediaValidationCancelled('Media validation cancelled.')
        if time.monotonic()>=deadline:raise MediaValidationDeadline('Recording deadline reached.')
        check_access()
    class ScopedSession:
        def command(self,*args):control();return session.command(*args)
        @contextmanager
        def wire(self,*args,**kwargs):
            control()
            with session.wire(*args,**kwargs) as wire:
                original_tick=wire.on_tick
                def tick():
                    control()
                    if original_tick:original_tick()
                wire.on_tick=tick
                try:yield wire
                finally:wire.on_tick=original_tick
    scoped=ScopedSession()
    def notify(value):
        control()
        if progress:progress(value)
    def raw_provider(row,passed_event,raw,budget,stop=None,progress=None):
        control()
        receipt=transport.download_by_name(scoped,name,raw,int(budget),progress=progress)
        receipts.append(receipt)
        # Validate the raw audio before AAC remux/transcode can conceal errors.
        check=lambda:progress(receipt.bytes_written) if progress else control()
        with ReadSeal(raw):
            raw_schemas.append(read_schema(binary,raw,deadline=deadline,stop=stop,check=check))
            raw_hashes.append(fingerprints(binary,raw,duration,deadline=deadline,stop=stop,check=check))
        raw_decode.append(True)
        return receipt.bytes_written
    def full_validator(path,duration,original_check):
        control()
        decode.append(validate_initial(path,binary,duration,raw_schemas[-1],raw_hashes[-1],deadline=deadline,stop=stop,check=original_check))
    def probe_runner(command,timeout,original_check):
        return run_duration_probe(command,timeout,original_check,deadline=deadline,stop=stop)
    control()
    try:
        # Dedicated scratch ownership prevents original cleanup from touching an
        # unrelated preexisting raw file and avoids racing final FFmpeg -y output.
        with OwnedScratch(target.parent) as folder:
            prepared=Path(folder)/'recording.mp4'
            size=download_pipeline({},event,prepared,binary,max_bytes,stop=stop,progress=notify,native=True,
                _raw_provider=raw_provider,_full_validator=full_validator,_probe_runner=probe_runner,_process_memory_bytes=1024**3,_preserve_av_streams=True)
            control()
            if not receipts or not receipts[-1].protocol_end_received or not decode or not raw_decode:
                raise RuntimeError('Validation pipeline did not execute required guards.')
            lease,digest,verified_size=seal_prepared(prepared,binary,duration,raw_schemas[-1],raw_hashes[-1],decode[-1],size,deadline=deadline,stop=stop,check=control)
            try:
                # Windows rename refuses an existing destination. Retain the
                # handle until scratch cleanup and final authorization complete.
                lease.publish(target)
                control()
            except BaseException:
                try:lease.discard()
                finally:lease.close();lease=None
                raise
        control()
        if not lease.matches(target):raise RuntimeError('Published recording identity changed.')
        return ValidatedRecording(verified_size,digest,True,True,True,True,True)
    except BaseException:
        # A replaced target path is never unlinked. Delete only the originally
        # opened file object, even if another process has renamed that object.
        if lease is not None:lease.discard()
        raise
    finally:
        if lease is not None:lease.close()
