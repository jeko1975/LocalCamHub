# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Private by-time composition, not a new dispatcher or full SDK API replica.

Range/clock/lens/transport/keepalive behavior remains the existing native provider.
The caller owns a single exclusive SD slot and current user/device/job authority.
No fixture-only source-frame oracle is assumed for actual recordings.
"""
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType
from datetime import datetime
import hashlib,os,struct,tempfile,time
from localcamhub_app.cameras.hikvision import camera_native as native
from localcamhub_app.cameras.hikvision.camera_native_sd_finite import finite_number
from localcamhub_app.cameras.hikvision.camera_native_sd_validation import hash_file,run_duration_probe,MediaValidationCancelled,MediaValidationDeadline
from localcamhub_app.cameras.hikvision.camera_native_sd_streams import read_schema,fingerprints,compare_preservation
from localcamhub_app.cameras.hikvision.camera_native_sd_publication import ReadSeal,OwnedScratch
from localcamhub_app.cameras.hikvision.camera_native_sd_sealed import validate_initial,seal_prepared

@dataclass(frozen=True)
class ValidatedTimeRecording:
    bytes_written:int
    sha256:str
    protocol_end_received:bool
    original_duration_gate_passed:bool
    recorded_av_streams_preserved:bool
    source_frame_completeness_proven:bool=False

class ScopedWire(native.Wire):
    """Reuse the original wire/framing; add checks even during idle reads."""
    def __init__(self,host,deadline,stop=None,idle=8,*,_access_check):
        self._access_check=_access_check
        super().__init__(host,deadline,stop,idle)
    def check(self):self._access_check();super().check()

def _event_snapshot(event,provider):
    item=dict(event)
    for name in ('start','end'):
        value=item.get(name)
        if not isinstance(value,str) or datetime.fromisoformat(value.replace('Z','+00:00')).tzinfo is None:
            raise ValueError('Timezone-aware catalog interval required.')
    start,end=provider.instant(item['start']),provider.instant(item['end'])
    duration=(end-start).total_seconds();finite_number(duration,'duration',positive=True,maximum=300)
    if type(item.get('channel')) is not int or not 1<=item['channel']<=64:raise ValueError('Invalid catalog channel.')
    if type(item.get('native_size')) is not int or not 1024<=item['native_size']<=900*1024**2:raise ValueError('Invalid catalog size hint.')
    # Keep the exact source identifier formula: no new IDs, offsets or splitting.
    name=item.get('native_name');identity=item.get('id')
    if not isinstance(name,bytes) or not name or not isinstance(identity,str):raise ValueError('Original catalog identity required.')
    expected=hashlib.sha256(name+str(item['channel']).encode()+provider.stamp(end).encode()).hexdigest()
    if identity!=expected:raise ValueError('Catalog identity and interval differ.')
    if not isinstance(item.get('token'),str) or not item['token'].startswith('NativeRecording_'):
        raise ValueError('Original catalog lens token required.')
    for field,lower in (('native_start',True),('native_end',False)):
        if field in item:
            value=item[field]
            if not isinstance(value,str) or datetime.fromisoformat(value.replace('Z','+00:00')).tzinfo is None:raise ValueError('Invalid native catalog bound.')
            bound=provider.instant(value)
            if lower and bound>start or not lower and bound<end:raise ValueError('Logical interval exceeds catalog bounds.')
    return MappingProxyType(item),duration

def download_verified(row,event,target,binary,max_bytes,*,download_pipeline,native_provider,check_access,
                      stop=None,deadline=None,progress=None,_wire_type=None):
    """Reuse native_provider.download_raw through one private session hook.

    check_access must be bound to this row, event ID/lens and owner/job context.
    Row/event snapshots prevent later caller mutation from changing the transfer.
    _wire_type is test-only dependency injection, not an HTTP/network selector.
    """
    if os.name!='nt':raise RuntimeError('Verified SD composition supports Windows only.')
    if deadline is not None:finite_number(deadline,'deadline')
    if not callable(check_access) or not callable(download_pipeline):raise TypeError('Private access/pipeline callbacks required.')
    if _wire_type is not None and not callable(_wire_type):raise TypeError('Private test wire factory must be callable.')
    if type(max_bytes) is not int or not 1024<=max_bytes<=900*1024**2:raise ValueError('Invalid byte quota.')
    target=Path(target)
    if target.exists():raise FileExistsError('Existing output is preserved.')
    frozen_row=MappingProxyType(dict(row));frozen_event,duration=_event_snapshot(event,native_provider)
    if deadline is None:deadline=time.monotonic()+max(1800,duration*20)
    receipts=[];raw_schemas=[];raw_hashes=[];validated=[];lease=None
    def control():
        if stop is not None and stop.is_set():raise MediaValidationCancelled('SD verification cancelled.')
        if time.monotonic()>=deadline:raise MediaValidationDeadline('SD verification deadline reached.')
        check_access()
    wire_type=_wire_type or ScopedWire
    class ScopedSession(native.Session):
        @contextmanager
        def wire(self,idle=8):
            control()
            wire=wire_type(self.host,self.deadline,self.stop,idle,_access_check=control)
            try:yield wire
            finally:wire.close()
    @contextmanager
    def factory(passed_row,*,deadline,stop):
        control()
        if passed_row is not frozen_row:raise ValueError('Provider scope changed.')
        if passed_row.get('provider','hikvision')!='hikvision':raise native_provider.RecordingError('Unsupported SD provider.')
        try:
            with ScopedSession(passed_row,deadline=min(deadline,overall_deadline),stop=stop) as device:
                expected_token='NativeRecording_'+str(frozen_event['channel']-device.first+1)
                if frozen_event['token']!=expected_token:raise ValueError('Catalog lens token and channel differ.')
                yield device
        except native.NativeRetryableError as error:raise native_provider.RetryableRecordingError(str(error)) from None
        except native.NativeError as error:raise native_provider.RecordingError(str(error)) from None
        except (ValueError,OverflowError):raise native_provider.RecordingError('Metadati SD non validi: verificare la telecamera.') from None
    overall_deadline=deadline
    def notify(value):
        control()
        if progress:progress(value)
    def raw_provider(passed_row,passed_event,raw,budget,stop=None,progress=None):
        control()
        if passed_row is not frozen_row or passed_event is not frozen_event:raise ValueError('Catalog scope changed.')
        count=native_provider.download_raw(passed_row,passed_event,raw,int(budget),stop=stop,progress=progress,_session_factory=factory)
        # Existing native Session.download returns only after protocol block21.
        receipts.append(count)
        check=lambda:progress(count) if progress else control()
        with ReadSeal(raw):
            raw_schemas.append(read_schema(binary,raw,deadline=overall_deadline,stop=stop,check=check))
            raw_hashes.append(fingerprints(binary,raw,duration,deadline=overall_deadline,stop=stop,check=check))
        return count
    def full_validator(path,expected_duration,original_check):
        control()
        validated.append(validate_initial(path,binary,expected_duration,raw_schemas[-1],raw_hashes[-1],deadline=overall_deadline,stop=stop,check=original_check))
    def probe_runner(command,timeout,original_check):
        return run_duration_probe(command,timeout,original_check,deadline=overall_deadline,stop=stop)
    control()
    try:
        with OwnedScratch(target.parent,prefix='verified-time-sd-') as folder:
            prepared=Path(folder)/'recording.mp4'
            size=download_pipeline(frozen_row,frozen_event,prepared,binary,max_bytes,stop=stop,progress=notify,native=True,
                _raw_provider=raw_provider,_full_validator=full_validator,_probe_runner=probe_runner,
                _process_memory_bytes=1024**3,_preserve_av_streams=True)
            control()
            if not receipts or not validated:raise RuntimeError('Required SD verification did not run.')
            lease,digest,verified_size=seal_prepared(prepared,binary,duration,raw_schemas[-1],raw_hashes[-1],validated[-1],size,deadline=overall_deadline,stop=stop,check=control)
            try:
                lease.publish(target);control()
            except BaseException:
                try:lease.discard()
                finally:lease.close();lease=None
                raise
        control()
        if not lease.matches(target):raise RuntimeError('Published recording identity changed.')
        return ValidatedTimeRecording(verified_size,digest,True,True,True)
    except BaseException:
        if lease is not None:lease.discard()
        raise
    finally:
        if lease is not None:lease.close()
