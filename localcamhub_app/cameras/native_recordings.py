# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Local SD acquisition using Python, with identifiers compatible with the archive.

Only transport changes here. The existing worker, quota, MP4 preparation,
in-flight permissions and completeness checks remain in sd_recordings.

Session: camera_native_session_v2.SessionV2 (owner decision 2026-11-27): the SDK's own
login form and time-following auth word, so a session older than ~5-10 s is no longer
refused with status 151. Its re-login (status 151/30/34 only) resends just the request
that opened a connection, before any block is read: the search (0x111040) or the
download OPEN (0x30102). START (0x30103), keepalives and media are never resent, so no
transfer restarts after media bytes. Deadlines, stop, limits and errors are those of
camera_native.Session, whose search/download code SessionV2 inherits unchanged: the
download keepalives (0x30109) go through SessionV2.command and so carry the timed word
(checked on the loopback fake past 10 s, test_native_sd_session_v2).
"""
from contextlib import contextmanager
from datetime import datetime,timedelta
import hashlib
from pathlib import Path
import time
from localcamhub_app.cameras.hikvision import camera_native as native
from localcamhub_app.cameras.hikvision.camera_native_session_v2 import SessionV2 as Session
from localcamhub_app.cameras.sd_recordings import UTC,RecordingError,RetryableRecordingError,instant,stamp,transfer_timeout,_copy_failure_metadata,_failure_metadata

@contextmanager
def session(row,**kwargs):
    if row.get('provider','hikvision')!='hikvision':raise RecordingError('Lettura microSD non disponibile per questo tipo di telecamera. Consultare le registrazioni archiviate dal server.')
    try:
        with Session(row,**kwargs) as device:
            # SessionV2 has its own login: the serial check of camera_native.Session.login
            # (registered serial against the login reply) is applied here for it as well.
            verify=getattr(device,'verify_identity',None)
            if verify:verify()
            yield device
    except native.NativeRetryableError as error:
        converted=RetryableRecordingError(str(error))
        try:_copy_failure_metadata(converted,_failure_metadata(error))
        except Exception:pass
        raise converted from None
    except native.NativeError as error:
        converted=RecordingError(str(error))
        try:_copy_failure_metadata(converted,_failure_metadata(error))
        except Exception:pass
        raise converted from None
    except (ValueError,OverflowError):raise RecordingError('Metadati SD non validi: verificare la telecamera.') from None

def skew(device):return timedelta(minutes=round((device.clock()-datetime.now()).total_seconds()/60))

def list_events(row,start,end):
    result=[]
    with session(row,deadline=time.monotonic()+210) as device:
        delta=skew(device)
        for channel in range(device.first,device.first+device.count):
            rows=device.files(channel,(start+delta).astimezone(),(end+delta).astimezone())
            for item in rows:
                begin=(item['start']-delta).astimezone(UTC);finish=(item['end']-delta).astimezone(UTC)
                if item['size']<1024 or begin>=finish:continue
                a=max(start,begin);b=min(end,finish,datetime.now(UTC)-timedelta(minutes=2))
                if a>=b:continue
                while a<b:
                    boundary=datetime.fromtimestamp((int(a.timestamp())//300+1)*300,UTC);chunk_end=min(b,boundary)
                    # A partial tail is published only when its end is final. The cap can be
                    # the scan end or "now - 2 min" for a file still open in writing: in both
                    # cases its end would change on the next scan and so would its id.
                    if chunk_end==b and b<finish and chunk_end!=boundary:break
                    ident=hashlib.sha256(item['name']+str(channel).encode()+stamp(chunk_end).encode()).hexdigest()
                    result.append({'id':ident,'token':'NativeRecording_'+str(channel-device.first+1),'channel':channel,'start':stamp(a),'end':stamp(chunk_end),
                        'native_name':item['name'],'native_size':max(1024,int(item['size']*(chunk_end-a).total_seconds()/(finish-begin).total_seconds())),
                        'native_start':stamp(begin),'native_end':stamp(finish)})
                    a=chunk_end
                if len(result)>10000:raise RecordingError('Troppi filmati: scegliere un intervallo minore.')
    return sorted({item['id']:item for item in result}.values(),key=lambda item:(item['start'],item['token']))

REQUEST_END_AS_SDK=True  # the OPEN window ends where the SDK's does (no tail margin)

def download_raw(row,event,target,max_bytes,stop=None,progress=None,*,_session_factory=None):
    if _session_factory is not None and not callable(_session_factory):raise TypeError('Private session factory must be callable.')
    target=Path(target)
    start,end=instant(event['start']),instant(event['end'])
    if not 0<(end-start).total_seconds()<=300:raise RecordingError('Intervallo SD non valido.')
    try:
        request_end=end
        if 'native_end' in event:
            try:
                value=event['native_end']
                if not isinstance(value,str) or datetime.fromisoformat(value.replace('Z','+00:00')).tzinfo is None:raise ValueError()
                native_end=instant(value)
                if native_end<end:raise ValueError()
                # The SDK asks for the event end exactly (tools/sd_download_bench.py, open_window);
                # the earlier end + min(5 s, native_end - end) margin made the native download follow
                # the stream into the next SD file once a second header no longer stops it (H8c,
                # 2026-11-30: 3,959,000 B against the SDK's 1,124,712 B). native_end is still checked.
                request_end=end if REQUEST_END_AS_SDK else end+min(timedelta(seconds=5),native_end-end)
            except (ValueError,OverflowError):raise RecordingError('Metadati SD non validi: verificare la telecamera.') from None
        factory=session if _session_factory is None else _session_factory
        with factory(row,deadline=time.monotonic()+transfer_timeout(event['native_size']),stop=stop) as device:
            channel=int(event['channel'])
            if channel not in range(device.first,device.first+device.count):raise RecordingError('Obiettivo SD non disponibile.')
            delta=skew(device)
            return device.download(channel,(start+delta).astimezone(),(request_end+delta).astimezone(),target,int(max_bytes),progress)
    except BaseException:
        target.unlink(missing_ok=True);raise
