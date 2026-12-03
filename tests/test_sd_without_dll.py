# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Flusso microSD senza HCNetSDK: dispositivo finto TCP su 127.0.0.1, dati sintetici.

Nessuna telecamera reale, nessun host di rete e nessuna DLL: ogni test che esercita
il flusso SD vieta l'import dell'adattatore SDK e il caricamento di librerie native.
"""
import ast,contextlib,ctypes,hashlib,json,os,subprocess,sys,tempfile,threading,unittest
from datetime import datetime,timedelta,timezone
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from localcamhub_app.cameras.hikvision import camera_native as native
from localcamhub_app.cameras import native_recordings as recordings
from localcamhub_app.cameras import sd_recordings as sd
from native_sd_test_support import LoopbackCamera,ROW
from runtime_test_support import RUNTIME_SOURCES, imported_names, runtime_source

HERE=Path(__file__).resolve().parents[1]
UTC=timezone.utc
MEDIA=b'\0\0\1\xba'+b'synthetic-video'*700
SD_FLOW_SOURCES=('sd_recordings.py','native_recordings.py','camera_native.py','camera_native_auth.py',
    *sorted(p.name for p in RUNTIME_SOURCES if p.name.startswith('camera_native_sd_')),'camera_native_download_name.py','camera_native_download_name_transport.py',
    'camera_native_session_v2.py','camera_native_auth_sdk.py')
SYSTEM_LIBRARIES=frozenset({'kernel32','iphlpapi'})

@contextlib.contextmanager
def vendor_sdk_forbidden():
    """Fail on any import of the SDK adapter, any DLL directory and any ctypes library load
    except the two Windows system libraries SessionV2 reads (kernel32 tick counter,
    iphlpapi adapter MAC), named exactly."""
    attempts=[];original=ctypes.CDLL.__init__
    def refuse(*args,**kwargs):
        if len(args)>1 and isinstance(args[1],str) and args[1].lower() in SYSTEM_LIBRARIES:return original(*args,**kwargs)
        attempts.append(args[1:2]);raise AssertionError('Il flusso SD ha tentato di caricare una DLL.')
    missing=object();previous=sys.modules.get('localcamhub_app.cameras.sd_recordings_sdk',missing)
    sys.modules['localcamhub_app.cameras.sd_recordings_sdk']=None  # import -> ImportError
    try:
        with patch.object(ctypes.CDLL,'__init__',refuse),patch.object(os,'add_dll_directory',refuse,create=True):
            yield attempts
    finally:
        if previous is missing:sys.modules.pop('localcamhub_app.cameras.sd_recordings_sdk',None)
        else:sys.modules['localcamhub_app.cameras.sd_recordings_sdk']=previous

def utc(local):return local.astimezone(UTC)  # naive local wall clock -> aware UTC

def worker(payload):
    output=BytesIO()
    with patch.object(sd.sys,'stdin',SimpleNamespace(buffer=BytesIO(json.dumps(payload).encode()))),patch.object(sd.sys,'stdout',SimpleNamespace(buffer=output)),patch.object(sd.os,'_exit'):
        sd.worker_main()
    return json.loads(output.getvalue().split(b'NG_SD_RESULT:',1)[1])

def converter(duration):
    def popen(args,**kwargs):Path(args[-1]).write_bytes(b'm'*4096);return SimpleNamespace(returncode=0,poll=lambda:0)
    stderr=('Duration: 00:%02d:%05.2f'%(duration//60,duration%60)).encode()
    return popen,SimpleNamespace(returncode=0,stderr=stderr)

def past_local():
    return (datetime.now()-timedelta(hours=3)).replace(second=0,microsecond=0)

class WorkerFlow(unittest.TestCase):
    def test_worker_list_and_download_over_loopback_never_touch_vendor_sdk(self):
        offset=timedelta(minutes=3);base=past_local()
        files={1:[(b'ch01-a.mp4',base+offset,base+offset+timedelta(minutes=9),900000)],2:[(b'ch02-a.mp4',base+offset+timedelta(minutes=1),base+offset+timedelta(minutes=3),200000)]}
        start,end=utc(base-timedelta(minutes=10)),utc(base+timedelta(minutes=30))
        # The native download path stays available behind WORKER_DOWNLOAD_SDK=False.
        with LoopbackCamera(files,MEDIA,clock_offset=offset) as camera,vendor_sdk_forbidden() as attempts,patch.object(sd,'WORKER_DOWNLOAD_SDK',False):
            listed=worker({'operation':'list','row':ROW,'start':sd.stamp(start),'end':sd.stamp(end)})
            self.assertTrue(listed['ok'],listed);events=listed['result']
            self.assertEqual({e['channel'] for e in events},{1,2})
            for e in events:
                self.assertEqual(e['id'],hashlib.sha256(bytes.fromhex(e['native_name'])+str(e['channel']).encode()+e['end'].encode()).hexdigest())
                self.assertLessEqual((sd.instant(e['end'])-sd.instant(e['start'])).total_seconds(),300)
            # Camera clock is three minutes ahead: catalog times come back in server time.
            first=min((e for e in events if e['channel']==1),key=lambda e:e['start'])
            self.assertEqual(first['native_start'],sd.stamp(utc(base)))
            # Every lens is searched for all event types and lock states, like FindFile_V30 type/locked 255.
            self.assertEqual(sorted(words[:3] for words,_,_ in camera.records['searches']),[(1,255,255),(2,255,255)])
            event=first
            with tempfile.TemporaryDirectory() as folder:
                target=Path(folder)/'clip.part';duration=(sd.instant(event['end'])-sd.instant(event['start'])).total_seconds()
                popen,probe=converter(duration)
                with patch.object(sd.sys,'platform','offline'),patch.object(sd.subprocess,'Popen',side_effect=popen),patch.object(sd.subprocess,'run',return_value=probe):
                    result=worker({'operation':'download','row':ROW,'event':event,'target':str(target),'binary':'fixture-ffmpeg','max_bytes':10**7,'compatible':False})
                self.assertTrue(result['ok'],result);self.assertEqual(result['result'],4096)
                self.assertTrue(target.exists());self.assertFalse(target.with_suffix('.sdk.part').exists())
            channel,a,b=camera.records['ranges'][-1]
            self.assertEqual(channel,1);self.assertEqual(a,(sd.instant(event['start'])+offset).astimezone().replace(tzinfo=None))
            margin=timedelta(0)  # the request ends at the event end, as the SDK's (native_recordings.REQUEST_END_AS_SDK)
            self.assertEqual(b,(sd.instant(event['end'])+offset+margin).astimezone().replace(tzinfo=None))
            self.assertEqual(camera.records['errors'],[])
        self.assertEqual(attempts,[])

    def worker_download(self):
        event={'native_name':b'clip'.hex(),'native_size':2000,'channel':1,'start':'2026-01-01T00:00:00Z','end':'2026-01-01T00:00:20Z'}
        calls=[]
        def fake(row,item,target,binary,max_bytes,compatible=False,native=True,_raw_provider=None,**kw):
            calls.append((native,_raw_provider,item['native_name']));return 4096
        incoming=BytesIO(json.dumps({'operation':'download','row':ROW,'event':event,'target':'x.mp4','binary':'ffmpeg','max_bytes':10**6,'compatible':False}).encode());outgoing=BytesIO()
        with patch.object(sd,'_download',side_effect=fake),patch.object(sd.sys,'stdin',SimpleNamespace(buffer=incoming)),patch.object(sd.sys,'stdout',SimpleNamespace(buffer=outgoing)),patch.object(sd.os,'_exit'):
            sd.worker_main()
        self.assertEqual(json.loads(outgoing.getvalue().decode().split(':',1)[1]),{'ok':True,'result':4096})
        return calls

    def test_worker_download_is_native_by_default_and_search_stays_native(self):
        # Decisione del proprietario del 2026-11-30: nativo corretto (seconda testata) dopo le prove H8c.
        self.assertIs(sd.WORKER_DOWNLOAD_SDK,False)
        self.assertEqual(self.worker_download(),[(True,None,b'clip')])

    def test_worker_download_flag_true_goes_back_to_the_original_sdk(self):
        # Via di ritorno tenuta per qualche giorno: WORKER_DOWNLOAD_SDK=True usa sd_recordings_sdk.download_raw.
        from localcamhub_app.cameras import sd_recordings_sdk
        with patch.object(sd,'WORKER_DOWNLOAD_SDK',True):calls=self.worker_download()
        self.assertEqual(calls,[(False,sd_recordings_sdk.download_raw,b'clip')])

    def test_sdk_branch_cannot_be_selected_implicitly(self):
        event={'native_size':2000,'channel':1,'start':'2026-01-01T00:00:00Z','end':'2026-01-01T00:00:20Z'}
        with tempfile.TemporaryDirectory() as folder,vendor_sdk_forbidden() as attempts,patch.object(native.socket,'create_connection',side_effect=AssertionError('network')):
            with self.assertRaises(sd.RecordingError) as raised:sd._download(ROW,event,Path(folder)/'clip.part','unused',10000,native=False)
            self.assertNotIsInstance(raised.exception,sd.RetryableRecordingError);self.assertEqual(list(Path(folder).iterdir()),[])
        self.assertEqual(attempts,[])

class Catalog(unittest.TestCase):
    def test_file_crossing_midnight_is_split_on_stable_boundaries_and_downloaded_across_days(self):
        midnight=(datetime.now()-timedelta(days=2)).replace(hour=0,minute=0,second=0,microsecond=0)
        begin,finish=midnight-timedelta(seconds=150),midnight+timedelta(seconds=190)
        files={1:[(b'midnight.mp4',begin,finish,340000)]}
        with LoopbackCamera(files,MEDIA,count=1) as camera,vendor_sdk_forbidden():
            events=recordings.list_events(ROW,utc(midnight-timedelta(hours=1)),utc(midnight+timedelta(hours=1)))
            later=recordings.list_events(ROW,utc(midnight-timedelta(seconds=60)),utc(midnight+timedelta(hours=1)))
            self.assertEqual([(e['start'],e['end']) for e in events],[(sd.stamp(utc(begin)),sd.stamp(utc(midnight))),(sd.stamp(utc(midnight)),sd.stamp(utc(finish)))])
            self.assertEqual([e['native_size'] for e in events],[150000,190000])  # proportional to the 340 s file
            # A later scan start trims the first chunk but cannot change any id.
            self.assertEqual({e['id'] for e in later},{e['id'] for e in events})
            with tempfile.TemporaryDirectory() as folder:
                target=Path(folder)/'raw.part'
                self.assertEqual(recordings.download_raw(ROW,events[0],target,10**7),len(MEDIA)+len(b'IMKH')+36)
            _,a,b=camera.records['ranges'][-1]
            self.assertEqual((a,b),(begin,midnight))  # day rollover, the request ends at the event end (as the SDK)

    def test_open_file_tail_is_deferred_until_its_end_is_final(self):
        base=datetime(2026,11,20,10,0,tzinfo=UTC);state={}
        class Clock(datetime):
            @classmethod
            def now(cls,tz=None):
                value=state['now'];return value if tz is not None else value.astimezone().replace(tzinfo=None)
        class Device:
            first=1;count=1
            def clock(self):return state['now'].astimezone().replace(tzinfo=None)
            def files(self,channel,a,b):return [{'name':b'open.mp4','start':base.astimezone().replace(tzinfo=None),'end':state['finish'].astimezone().replace(tzinfo=None),'size':900000}]
        @contextlib.contextmanager
        def session(*args,**kwargs):yield Device()
        scans=[]
        # File still in writing: the device reports its current end, the scan window reaches the present.
        for now,finish in ((base+timedelta(minutes=10),base+timedelta(minutes=9)),(base+timedelta(minutes=12),base+timedelta(minutes=11)),(base+timedelta(minutes=20),base+timedelta(minutes=13,seconds=7))):
            state.update(now=now,finish=finish)
            with patch.object(recordings,'session',session),patch.object(recordings,'datetime',Clock):
                scans.append(recordings.list_events(ROW,base-timedelta(minutes=5),now+timedelta(minutes=10)))
        ends=[[e['end'] for e in scan] for scan in scans]
        self.assertEqual(ends[0],[sd.stamp(base+timedelta(minutes=5))])  # [5,8] min would change on the next scan
        self.assertEqual(ends[1],[sd.stamp(base+timedelta(minutes=m)) for m in (5,10)])
        self.assertEqual(ends[2],[sd.stamp(base+timedelta(minutes=m)) for m in (5,10)]+[sd.stamp(base+timedelta(minutes=13,seconds=7))])
        # Ids published once are never superseded by an overlapping chunk with another end.
        for earlier,later in zip(scans,scans[1:]):self.assertLessEqual({e['id'] for e in earlier},{e['id'] for e in later})

    def test_empty_card_returns_no_events_and_refused_search_is_not_retried(self):
        start,end=utc(past_local()),utc(past_local()+timedelta(hours=1))
        with LoopbackCamera({},MEDIA) as camera,vendor_sdk_forbidden():
            self.assertEqual(recordings.list_events(ROW,start,end),[])
            self.assertEqual(len(camera.records['searches']),2)
        with LoopbackCamera({},MEDIA,search='refused'),vendor_sdk_forbidden():
            with self.assertRaises(sd.RecordingError) as raised:recordings.list_events(ROW,start,end)
            self.assertNotIsInstance(raised.exception,sd.RetryableRecordingError)

    def test_wrong_credentials_are_rejected_without_retry(self):
        with LoopbackCamera({},MEDIA,password='another-synthetic-secret'),vendor_sdk_forbidden():
            with self.assertRaises(sd.RecordingError) as raised:recordings.list_events(ROW,utc(past_local()),utc(past_local()+timedelta(hours=1)))
        self.assertNotIsInstance(raised.exception,sd.RetryableRecordingError);self.assertNotIn(ROW['password'],str(raised.exception))

class Transfer(unittest.TestCase):
    def event(self):
        start=utc(past_local());end=start+timedelta(seconds=40);name=b'transfer.mp4'
        return {'id':hashlib.sha256(name+b'1'+sd.stamp(end).encode()).hexdigest(),'token':'NativeRecording_1','channel':1,'start':sd.stamp(start),'end':sd.stamp(end),
                'native_name':name,'native_size':len(MEDIA),'native_start':sd.stamp(start),'native_end':sd.stamp(end)}
    def failed(self,camera_options,**download):
        with tempfile.TemporaryDirectory() as folder,LoopbackCamera({},MEDIA,count=1,**camera_options),vendor_sdk_forbidden():
            with self.assertRaises(sd.RecordingError) as raised:sd._download(ROW,self.event(),Path(folder)/'clip.part','unused',download.pop('max_bytes',10**7),native=True,**download)
            self.assertEqual(list(Path(folder).iterdir()),[])
        return raised.exception
    def test_device_errors_keep_reason_retryability_and_diagnostic(self):
        cases=(({'open_reply':'busy'},'temporary_device_refusal',True,'native_open'),
               ({'open_reply':'denied'},'device_refused',False,'native_open'),
               ({'media_mode':'drop'},'connection_closed',True,'native_receive'))
        for options,reason,retryable,phase in cases:
            with self.subTest(options=options):
                error=self.failed(options)
                self.assertEqual(sd.error_reason(error),reason);self.assertEqual(isinstance(error,sd.RetryableRecordingError),retryable)
                self.assertEqual((error.download_diagnostic['phase'],error.download_diagnostic['cause']),(phase,reason))
                if phase=='native_receive':self.assertTrue(error.download_diagnostic['header_seen']);self.assertFalse(error.download_diagnostic['eof_received'])
    def test_cancellation_during_transfer_stops_without_partial(self):
        stop=threading.Event()
        error=self.failed({'media_mode':'stall','on_media':stop.set},stop=stop)
        self.assertEqual(sd.error_reason(error),'cancelled');self.assertNotIsInstance(error,sd.RetryableRecordingError)
    def test_progress_is_monotonic_and_quota_is_enforced_during_transfer(self):
        seen=[]
        with tempfile.TemporaryDirectory() as folder,LoopbackCamera({},MEDIA,count=1),vendor_sdk_forbidden():
            with patch.object(sd.subprocess,'Popen',side_effect=RuntimeError('converter reached')):
                with self.assertRaisesRegex(RuntimeError,'converter reached'):sd._download(ROW,self.event(),Path(folder)/'clip.part','unused',10**7,native=True,progress=seen.append)
        # Bytes handed to the writer count even while the file is still buffered on disk.
        self.assertGreater(len(seen),2);self.assertEqual(seen,sorted(seen));self.assertEqual(seen[-1],len(MEDIA)+40)  # IMKH system header + media
        error=self.failed({},max_bytes=len(MEDIA)//3)
        self.assertEqual(sd.error_reason(error),'space_limit')

class SdkComparison(unittest.TestCase):
    """The isolated SDK adapter stays usable as an explicit comparison tool."""
    def test_sdk_and_native_catalogs_match_for_the_same_synthetic_files(self):
        from localcamhub_app.cameras import sd_recordings_sdk as sdk
        offset=timedelta(minutes=2);base=past_local()+offset
        midnight=(datetime.now()-timedelta(days=2)).replace(hour=0,minute=0,second=0,microsecond=0)+offset
        files={1:[(b'a.mp4',base,base+timedelta(minutes=7,seconds=13),700000),(b'm.mp4',midnight-timedelta(seconds=150),midnight+timedelta(seconds=190),340000)],
               2:[(b'b.mp4',base+timedelta(minutes=1),base+timedelta(minutes=2),4000),(b'tiny.mp4',base,base+timedelta(minutes=1),500)]}
        start,end=utc(midnight-offset-timedelta(hours=1)),utc(base-offset+timedelta(minutes=5))
        class SDK:
            def NET_DVR_GetDVRConfig(self,uid,command,channel,output,size,returned):
                now=sdk.Time.from_date(datetime.now()+offset)
                for name,_ in sdk.Time._fields_:setattr(output._obj,name,getattr(now,name))
                return 1
            def NET_DVR_FindFile_V30(self,uid,condition):
                c=condition._obj;a,b=c.start.date(),c.end.date();self.found=[f for f in files.get(c.channel,()) if f[1]<b and f[2]>a];return 7
            def NET_DVR_FindNextFile_V30(self,handle,output):
                if not self.found:return 1003
                name,a,b,size=self.found.pop(0);f=output._obj;f.name=name;f.size=size;f.start=sdk.Time.from_date(a);f.end=sdk.Time.from_date(b);return 1000
            def NET_DVR_FindClose_V30(self,handle):pass
        @contextlib.contextmanager
        def session(row):yield SDK(),1,1,2
        with patch.object(sdk,'session',session):expected=sdk.list_events(ROW,start,end)
        with LoopbackCamera(files,MEDIA,clock_offset=offset):actual=recordings.list_events(ROW,start,end)
        self.assertEqual(actual,expected);self.assertGreater(len(actual),3)
    def test_legacy_symbols_remain_importable_from_sd_recordings(self):
        from localcamhub_app.cameras import sd_recordings_sdk as sdk
        from localcamhub_app.cameras import camera_control
        for name in ('session','library','sdk_error','Login','Time','FindCondition','PlayCondition','Found','SDK_DIRECTORY'):
            self.assertIs(getattr(sd,name),getattr(sdk,name),name)
        self.assertIs(sd.U32,ctypes.c_uint32);self.assertIs(sd.I32,ctypes.c_int32);self.assertIs(camera_control.sd,sd)
        self.assertIs(sd._sdk,sdk._sdk)
        with self.assertRaises(AttributeError):sd.not_a_symbol

class Isolation(unittest.TestCase):
    def test_sd_flow_sources_do_not_reference_the_vendor_library(self):
        loaders={'WinDLL','CDLL','OleDLL','PyDLL','LoadLibrary','LoadLibraryW','LoadLibraryExW'}
        for name in SD_FLOW_SOURCES:
            tree=ast.parse(runtime_source(name).read_text(encoding='utf-8'))
            docstrings={id(n.body[0].value) for n in ast.walk(tree) if isinstance(n,(ast.Module,ast.ClassDef,ast.FunctionDef,ast.AsyncFunctionDef)) and n.body and isinstance(n.body[0],ast.Expr) and isinstance(n.body[0].value,ast.Constant)}
            functions=[f for f in ast.walk(tree) if isinstance(f,(ast.FunctionDef,ast.AsyncFunctionDef))]
            with self.subTest(name=name):
                for node in ast.walk(tree):
                    if isinstance(node,ast.Constant) and isinstance(node.value,str) and id(node) not in docstrings:
                        self.assertNotIn('hcnetsdk.dll',node.value.lower());self.assertNotIn('NET_DVR_',node.value)
                    if isinstance(node,(ast.Name,ast.Attribute)):self.assertNotEqual(getattr(node,'id',getattr(node,'attr',None)),'add_dll_directory')
                    if isinstance(node,ast.Call) and getattr(node.func,'id',getattr(node.func,'attr',None)) in loaders:
                        # Only the Windows system library used by the private READ seal is allowed.
                        self.assertTrue(node.args and isinstance(node.args[0],ast.Constant) and node.args[0].value=='kernel32',ast.dump(node))
                    if 'sd_recordings_sdk' in imported_names(node):
                        # Only the lazy compatibility re-export and the worker download
                        # (WORKER_DOWNLOAD_SDK, owner decision 2026-11-30) may name the adapter.
                        self.assertEqual(name,'sd_recordings.py')
                        self.assertIn([f.name for f in functions if any(n is node for n in ast.walk(f))],(['__getattr__'],['worker_main']))
    def test_fresh_interpreter_runs_sd_flow_without_loading_any_vendor_dll(self):
        script=r'''
import sys
events=[]
def hook(name,args):
    if name in ('ctypes.dlopen','os.add_dll_directory'):events.append([name,str(args)])
sys.addaudithook(hook)
import json
from datetime import datetime,timedelta,timezone
from pathlib import Path
import tempfile
from unittest.mock import patch
from localcamhub_app.cameras import sd_recordings as sd, native_recordings, stream_recordings
from localcamhub_app.server import camera_archive, recording_routes, motion_recording
sys.path.insert(0, str(Path.cwd() / "tests"))
from native_sd_test_support import LoopbackCamera,ROW
base=(datetime.now()-timedelta(hours=3)).replace(second=0,microsecond=0)
# list_events divide i filmati sui confini di 5 minuti: allineato, il filmato di 4 minuti e' un solo evento a ogni ora.
base=datetime.fromtimestamp(int(base.timestamp())//300*300)
files={1:[(b'fresh.mp4',base,base+timedelta(minutes=4),400000)]}
with LoopbackCamera(files,b'\0\0\1\xba'+b'v'*5000) as camera:
    found=native_recordings.list_events(ROW,base.astimezone(timezone.utc)-timedelta(minutes=5),base.astimezone(timezone.utc)+timedelta(minutes=10))
    with tempfile.TemporaryDirectory() as folder,patch.object(sd.subprocess,'Popen',side_effect=RuntimeError('converter reached')):
        try:sd._download(ROW,found[0],Path(folder)/'clip.part','unused',10**7)
        except RuntimeError as error:reached=str(error)
print('RESULT:'+json.dumps({'events':events,'listed':len(found),'reached':reached,'sdk_module':'localcamhub_app.cameras.sd_recordings_sdk' in sys.modules,'sdk_loaded':sd._sdk is not None}))
'''
        process=subprocess.run([sys.executable,'-c',script],cwd=str(HERE),capture_output=True,timeout=120)
        line=next((l for l in process.stdout.decode('utf-8','replace').splitlines() if l.startswith('RESULT:')),None)
        self.assertIsNotNone(line,process.stderr.decode('utf-8','replace')[-2000:])
        result=json.loads(line[len('RESULT:'):])
        self.assertEqual(result['listed'],1);self.assertEqual(result['reached'],'converter reached')
        self.assertFalse(result['sdk_module']);self.assertFalse(result['sdk_loaded'])
        self.assertEqual([e for e in result['events'] if e[0]=='os.add_dll_directory' or 'hcnetsdk' in e[1].lower()],[])

if __name__=='__main__':unittest.main()
