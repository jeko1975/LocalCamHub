# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Offline protocol regressions: synthetic data only, no camera or vendor SDK."""
from contextlib import contextmanager
from datetime import datetime,timedelta,timezone
import hashlib,json,struct,subprocess,sys,tempfile,threading,time,unittest
from pathlib import Path
from unittest.mock import patch
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import padding
from localcamhub_app.cameras.hikvision import camera_native as native
from localcamhub_app.cameras.hikvision import camera_native_auth as auth
from localcamhub_app.cameras import native_recordings as recordings
from localcamhub_app.cameras import sd_recordings as sd
from localcamhub_app.cameras import sd_recordings_sdk  # the DLL loader lives here; sd_recordings only re-exports it

ROW={'host':'192.0.2.55','username':'fake-user','password':'only-for-offline-tests'}
def packet(family,status=0,body=b'',size=None):return struct.pack('!4I',len(body)+16 if size is None else size,family,status,0)+body
def block(kind,payload=b''):return struct.pack('!2I',8+len(payload),kind)+payload
def file_entry(name,start,end,size=10000):return name.ljust(32,b'\0')+struct.pack('!3I',start,end,size)+b'\0'*36

class Socket:
    def __init__(self,data=b'',fragment=7):self.data=bytearray(data);self.sent=[];self.fragment=fragment;self.closed=False
    def recv(self,count):
        if not self.data:return b''
        count=min(count,self.fragment,len(self.data));result=bytes(self.data[:count]);del self.data[:count];return result
    def sendall(self,data):self.sent.append(data)
    def settimeout(self,value):pass
    def getsockname(self):return ('192.0.2.10',12345)
    def shutdown(self,how):pass
    def close(self):self.closed=True

def logged_session():
    session=native.Session(ROW);session.session_id=b'\1\2\3\4';session.key=b'0123456789abcdef';session.seed=12345678;session.local_ip=b'\12\2\0\300';return session

class Protocol(unittest.TestCase):
    def test_auth_matches_independent_reference_vectors(self):
        self.assertEqual(auth.auth_word(bytes.fromhex('01020304'),12345678,0x30102,b'0123456789abcdef'),3300914521)
        self.assertEqual(auth._hcnetsdk_command_port_four_round_aes(bytes(range(16)),bytes(range(16))).hex(),'7928ad2918f1c81c693afd39c579c04a')
    def test_destination_is_literal_pinned_ipv4(self):
        with patch.object(native.socket,'create_connection') as connect:
            for host in ('example.org','http://192.0.2.55','127.0.0.1','0.0.0.0','224.1.2.3','::1','255.255.255.255'):
                with self.subTest(host=host),self.assertRaises(native.NativeError):native.Session(dict(ROW,host=host))
            connect.assert_not_called()
    def test_fragmented_control_frames_and_search_acknowledgement(self):
        fake=Socket(packet(1,1,size=0)+packet(5,0,b'payload'))
        with patch.object(native.socket,'create_connection',return_value=fake):
            wire=native.Wire(ROW['host'],time.monotonic()+10)
            self.assertEqual(wire.frame(short_ack=True),(1,1,0,b''));self.assertEqual(wire.frame(),(5,0,0,b'payload'));wire.close()
        self.assertTrue(fake.closed)
    def test_oversized_frame_is_rejected_before_reading_body(self):
        fake=Socket(struct.pack('!4I',2**31,1,1,0))
        with patch.object(native.socket,'create_connection',return_value=fake):
            wire=native.Wire(ROW['host'],time.monotonic()+10)
            with self.assertRaises(native.NativeError):wire.frame()
            wire.close()
    def test_login_uses_ephemeral_proof_and_detects_two_lenses(self):
        class LoginSocket(Socket):
            def sendall(self,data):
                super().sendall(data)
                if len(self.sent)==1:
                    key=serialization.load_der_public_key(data[84:]);encrypted=key.encrypt(b'0123456789abcdef',padding.PKCS1v15())
                    self.data.extend(packet(0,body=encrypted+b's'*64))
                else:
                    info=bytearray(252);info[:4]=b'\1\2\3\4';info[53]=2;info[54]=1
                    self.data.extend(packet(17,body=bytes(info)))
        fake=LoginSocket()
        with patch.object(native.socket,'create_connection',return_value=fake):session=native.Session(ROW).login()
        self.assertEqual((session.first,session.count),(1,2));self.assertEqual(session.session_id,b'\1\2\3\4')
        self.assertNotIn(ROW['password'].encode(),b''.join(fake.sent));self.assertTrue(fake.closed)
    def test_file_search_requires_end_and_preserves_native_identity(self):
        a=1792767673;b=a+71;entry=file_entry(b'fake-opaque-file',a,b)
        data=packet(1,1,size=0)+block(25)+block(27,struct.pack('!I',1)+entry)+block(26)
        fake=Socket(data)
        with patch.object(native.socket,'create_connection',return_value=fake):
            files=logged_session().files(1,datetime(2026,10,23,15),datetime(2026,10,23,16))
        self.assertEqual(files,[{'name':b'fake-opaque-file','start':datetime.fromtimestamp(a,timezone.utc).replace(tzinfo=None),'end':datetime.fromtimestamp(b,timezone.utc).replace(tzinfo=None),'size':10000}]);self.assertTrue(fake.closed)
        for suffix in (b'',block(27,struct.pack('!I',2)+entry)):
            with patch.object(native.socket,'create_connection',return_value=Socket(packet(1,1,size=0)+block(25)+suffix)):
                with self.assertRaises(native.NativeError):logged_session().files(1,datetime(2026,1,1),datetime(2026,1,2))
    def test_media_needs_header_explicit_end_and_nontrivial_content(self):
        header=struct.pack('!4I',0,0,0,40)+b'IMKH'+b'\0'*36
        prefix=packet(0x29000000,1,body=b'\0'*28)+block(19,header)
        payload=b'\0\0\1\xba'+b'video'*400
        with tempfile.TemporaryDirectory() as folder:
            target=Path(folder)/'video.part'
            with patch.object(native.socket,'create_connection',return_value=Socket(prefix+block(20,payload)+block(21))):
                size=logged_session().download(1,datetime(2026,1,1),datetime(2026,1,1,0,0,20),target,10000)
            self.assertEqual(size,40+len(payload));self.assertEqual(target.read_bytes(),header[16:]+payload)
            for tail in (block(20,payload),block(21),block(22)):
                with patch.object(native.socket,'create_connection',return_value=Socket(prefix+tail)):
                    with self.assertRaises(native.NativeError):logged_session().download(1,datetime(2026,1,1),datetime(2026,1,1,0,0,20),target,10000)
    def test_observed_temporary_sd_refusal_is_retryable_but_unknown_replies_are_not(self):
        with tempfile.TemporaryDirectory() as folder:
            target=Path(folder)/'video.part'
            for code in (40,41):
                fake=Socket(packet(0x3a000000,18,body=b'\0'*24+struct.pack('!I',code)))
                with patch.object(native.socket,'create_connection',return_value=fake):
                    with self.assertRaises(native.NativeError) as raised:logged_session().download(1,datetime(2026,1,1),datetime(2026,1,1,0,0,20),target,10000)
                self.assertEqual(isinstance(raised.exception,native.NativeRetryableError),code==40);self.assertFalse(target.exists());self.assertTrue(fake.closed)

    def test_media_quota_and_cancel_are_checked_before_acceptance(self):
        event=threading.Event();event.set()
        with self.assertRaises(native.NativeError):native.Wire(ROW['host'],time.monotonic()+10,stop=event)
        header=struct.pack('!4I',0,0,0,40)+b'IMKH'+b'\0'*36
        fake=Socket(packet(0x29000000,1,body=b'\0'*28)+block(19,header)+block(20,b'v'*1500)+block(21))
        with tempfile.TemporaryDirectory() as folder,patch.object(native.socket,'create_connection',return_value=fake):
            target=Path(folder)/'video.part'
            with self.assertRaises(native.NativeError):logged_session().download(1,datetime(2026,1,1),datetime(2026,1,1,0,0,20),target,1000)
            self.assertLessEqual(target.stat().st_size,1000)
    def test_receive_poll_runs_keepalive_during_quiet_sd_wait(self):
        clock=[0.0];ticks=[]
        class Delayed(Socket):
            def recv(self,count):
                clock[0]+=1
                if clock[0]<4:raise TimeoutError()
                return super().recv(count)
        with patch.object(native.time,'monotonic',side_effect=lambda:clock[0]),patch.object(native.socket,'create_connection',return_value=Delayed(b'x')):
            wire=native.Wire(ROW['host'],20,idle=10);wire.on_tick=lambda:ticks.append(clock[0]);self.assertEqual(wire.read(1),b'x');wire.close()
        self.assertGreaterEqual(len(ticks),4)

class Integration(unittest.TestCase):
    def test_tapo_sd_calls_are_rejected_before_opening_a_hikvision_session(self):
        with patch.object(recordings,'Session') as connect:
            with self.assertRaises(sd.RecordingError):
                with recordings.session({**ROW,'provider':'tapo'}):pass
            connect.assert_not_called()
    def test_incremental_identifiers_match_previous_sdk_formula(self):
        end=datetime.now(sd.UTC).replace(microsecond=0)-timedelta(minutes=10);start=end-timedelta(seconds=400)
        class Device:
            first=1;count=2
            def clock(self):return datetime.now()
            def files(self,channel,a,b):return [{'name':b'fake-name','start':start.astimezone().replace(tzinfo=None),'end':end.astimezone().replace(tzinfo=None),'size':800000}]
        @contextmanager
        def session(*args,**kwargs):yield Device()
        with patch.object(recordings,'session',session):
            events=recordings.list_events(ROW,start,end);again=recordings.list_events(ROW,start-timedelta(minutes=1),end)
        self.assertEqual({e['id'] for e in events},{e['id'] for e in again});self.assertEqual({e['channel'] for e in events},{1,2})
        for event in events:
            self.assertEqual(event['id'],hashlib.sha256(b'fake-name'+str(event['channel']).encode()+event['end'].encode()).hexdigest())
            self.assertLessEqual((sd.instant(event['end'])-sd.instant(event['start'])).total_seconds(),300)
    def test_native_tail_margin_keeps_start_ids_and_logical_metadata_unchanged(self):
        from copy import deepcopy
        start=sd.instant('2026-12-31T23:55:00Z');end=start+timedelta(seconds=300)
        original={'id':'a'*64,'native_name':b'fake-native-file','native_size':2000,'channel':1,'start':sd.stamp(start),'end':sd.stamp(end),'native_end':sd.stamp(end+timedelta(seconds=30))}
        calls=[]
        class Device:
            first=1;count=1
            def download(self,channel,a,b,target,budget,progress):calls.append((channel,a,b,budget,progress));target.write_bytes(b'v'*2000);return 2000
        @contextmanager
        def session(*args,**kwargs):yield Device()
        marker=lambda value:None
        # The request ends at the event end, as the SDK's (REQUEST_END_AS_SDK; the former 5 s tail margin
        # followed the stream into the next SD file). native_end is still validated.
        cases=((sd.stamp(end+timedelta(seconds=30)),0),(sd.stamp(end+timedelta(seconds=3)),0),(sd.stamp(end),0),(None,0),((end+timedelta(seconds=2)).astimezone(timezone(timedelta(hours=1))).isoformat(),0))
        with tempfile.TemporaryDirectory() as folder,patch.object(recordings,'session',session),patch.object(recordings,'skew',return_value=timedelta(minutes=1)):
            for native_end,padding in cases:
                with self.subTest(native_end=native_end):
                    event=deepcopy(original)
                    if native_end is None:del event['native_end']
                    else:event['native_end']=native_end
                    before=deepcopy(event);target=Path(folder)/'clip.part'
                    self.assertEqual(recordings.download_raw(ROW,event,target,10000,progress=marker),2000)
                    channel,a,b,budget,progress=calls[-1]
                    self.assertEqual(a,start+timedelta(minutes=1));self.assertEqual(b,end+timedelta(minutes=1,seconds=padding));self.assertLessEqual((b-a).total_seconds(),305)
                    self.assertEqual((channel,budget,progress),(1,10000,marker));self.assertEqual(event,before)

    def test_native_tail_margin_rejects_invalid_bounds_before_session(self):
        event={'native_size':2000,'channel':1,'start':'2026-01-01T00:00:00Z','end':'2026-01-01T00:00:20Z'}
        for native_end in ('invalid','2026-01-01T00:00:30',None,True,123,'2026-01-01T00:00:19Z'):
            with self.subTest(native_end=native_end),tempfile.TemporaryDirectory() as folder,patch.object(recordings,'session') as connect:
                target=Path(folder)/'raw.part';target.write_bytes(b'old-partial')
                with self.assertRaises(sd.RecordingError):recordings.download_raw(ROW,{**event,'native_end':native_end},target,10000)
                connect.assert_not_called();self.assertFalse(target.exists())
        for end in ('2026-01-01T00:00:00Z','2026-01-01T00:05:01Z'):
            with self.subTest(end=end),tempfile.TemporaryDirectory() as folder,patch.object(recordings,'session') as connect:
                with self.assertRaises(sd.RecordingError):recordings.download_raw(ROW,{**event,'end':end,'native_end':'2026-01-01T00:10:00Z'},Path(folder)/'raw.part',10000)
                connect.assert_not_called()

    def test_native_tail_margin_never_accepts_a_still_short_video(self):
        from types import SimpleNamespace
        captured=[]
        class Device:
            first=1;count=1
            def download(self,channel,a,b,target,budget,progress):captured.append((a,b));target.write_bytes(b'v'*2000);return 2000
        @contextmanager
        def session(*args,**kwargs):yield Device()
        def converted(args,**kwargs):Path(args[-1]).write_bytes(b'm'*2000);return SimpleNamespace(returncode=0,poll=lambda:0)
        event={'native_size':2000,'channel':1,'start':'2026-01-01T00:00:00Z','end':'2026-01-01T00:00:20Z','native_end':'2026-01-01T00:00:40Z'}
        with tempfile.TemporaryDirectory() as folder,patch.object(recordings,'session',session),patch.object(recordings,'skew',return_value=timedelta(0)),patch.object(sd.sys,'platform','offline'),patch.object(sd.subprocess,'Popen',side_effect=converted),patch.object(sd.subprocess,'run',return_value=SimpleNamespace(returncode=0,stderr=b'Duration: 00:00:15.00')),self.assertLogs(sd.LOG,level='WARNING') as capture:
            with self.assertRaises(sd.RetryableRecordingError) as raised:sd._download(ROW,event,Path(folder)/'clip.part','fixture-ffmpeg',10000,native=True)
            self.assertEqual(sd.error_reason(raised.exception),'incomplete_duration');self.assertEqual(list(Path(folder).iterdir()),[])
        self.assertEqual((captured[0][1]-captured[0][0]).total_seconds(),20)  # the event window, as the SDK
        self.assertIn('expected_s=20.000 actual_s=15.000',' '.join(capture.output))

    def test_native_failure_cleans_staging_and_is_retryable(self):
        class Device:
            first=1;count=1
            def clock(self):return datetime.now()
            def download(self,ch,a,b,target,*args):target.write_bytes(b'partial');raise native.NativeNetworkError('Retry transfer')
            def __enter__(self):return self
            def __exit__(self,*args):pass
        with tempfile.TemporaryDirectory() as folder,patch.object(recordings,'Session',return_value=Device()):
            target=Path(folder)/'raw.part'
            with self.assertRaises(sd.RetryableRecordingError):recordings.download_raw(ROW,{'native_size':1024,'channel':1,'start':'2026-01-01T00:00:00Z','end':'2026-01-01T00:00:20Z'},target,10000)
            self.assertFalse(target.exists())
    def test_provider_preserves_temporary_refusal_and_diagnostic_logs_are_redacted(self):
        @contextmanager
        def refused(*args,**kwargs):raise native.NativeRetryableError('Richiesta SD temporaneamente rifiutata dalla telecamera: riprovare.');yield
        with patch.object(recordings,'Session',refused):
            with self.assertRaises(sd.RetryableRecordingError):
                with recordings.session(ROW):pass
        reason='Richiesta SD temporaneamente rifiutata dalla telecamera: riprovare.'
        with patch.object(sd,'_worker',side_effect=[sd.RetryableRecordingError(reason),1234]),patch.object(sd.time,'sleep'),self.assertLogs(sd.LOG,level='WARNING') as capture:
            self.assertEqual(sd.retry_worker('download',ROW),1234)
        text=' '.join(capture.output);self.assertIn('temporary_device_refusal',text);self.assertNotIn(ROW['password'],text);self.assertNotIn(ROW['username'],text)
        self.assertEqual(sd.error_reason(ValueError('private-secret-url')),'unclassified')

    def test_new_worker_branch_uses_native_without_loading_vendor_library(self):
        def downloaded(row,event,target,*args,**kwargs):target.write_bytes(b'v'*2000);return 2000
        with tempfile.TemporaryDirectory() as folder,patch.object(recordings,'download_raw',side_effect=downloaded),patch.object(sd_recordings_sdk,'library',side_effect=AssertionError('Vendor SDK must not load')),patch.object(sd.subprocess,'Popen',side_effect=RuntimeError('converter reached')):
            with self.assertRaisesRegex(RuntimeError,'converter reached'):sd._download(ROW,{'native_size':2000,'channel':1,'start':'2026-01-01T00:00:00Z','end':'2026-01-01T00:00:20Z'},Path(folder)/'clip.part','unused',10000,native=True)
            self.assertEqual(list(Path(folder).iterdir()),[])
    def test_duration_diagnostics_distinguish_causes_without_changing_acceptance(self):
        from types import SimpleNamespace
        cases=(('probe_exit',1,b'Duration: 00:00:20.00\nPRIVATE-STDERR',20.0),('probe_missing_duration',0,b'PRIVATE-STDERR',-1.0),('duration_short',0,b'Duration: 00:00:15.00\nPRIVATE-STDERR',15.0))
        event={'native_size':2000,'channel':1,'start':'2026-01-01T00:00:00Z','end':'2026-01-01T00:00:20Z'}
        def downloaded(row,event,target,*args,**kwargs):target.write_bytes(b'v'*2000);return 2000
        def converted(args,**kwargs):Path(args[-1]).write_bytes(b'm'*2000);return SimpleNamespace(returncode=0,poll=lambda:0)
        for cause,code,stderr,actual in cases:
            with self.subTest(cause=cause),tempfile.TemporaryDirectory() as folder,patch.object(recordings,'download_raw',side_effect=downloaded),patch.object(sd.sys,'platform','offline'),patch.object(sd.subprocess,'Popen',side_effect=converted),patch.object(sd.subprocess,'run',return_value=SimpleNamespace(returncode=code,stderr=stderr)),self.assertLogs(sd.LOG,level='WARNING') as capture:
                with self.assertRaises(sd.RetryableRecordingError) as raised:sd._download(ROW,event,Path(folder)/'clip.part','fixture-ffmpeg',10000,native=True)
                self.assertEqual(sd.error_reason(raised.exception),'incomplete_duration');self.assertEqual(list(Path(folder).iterdir()),[])
                text=' '.join(capture.output);self.assertIn('cause='+cause,text);self.assertIn('expected_s=20.000',text);self.assertIn('actual_s='+format(actual,'.3f'),text);self.assertIn('probe_exitcode='+str(code),text);self.assertIn('raw_bytes=2000 mp4_bytes=2000',text)
                for private in ('PRIVATE-STDERR',ROW['username'],ROW['password'],'fixture-ffmpeg'):self.assertNotIn(private,text)
        # Inclusive expected-minus-DURATION_TOLERANCE_S boundary (4 s since 2026-11-30, owner decision).
        self.assertEqual(sd.DURATION_TOLERANCE_S,4)
        for probe in (b'Duration: 00:00:16.00',b'Duration: 00:00:16.90',b'Duration: 00:00:18.00'):
            with self.subTest(probe=probe),tempfile.TemporaryDirectory() as folder,patch.object(recordings,'download_raw',side_effect=downloaded),patch.object(sd.sys,'platform','offline'),patch.object(sd.subprocess,'Popen',side_effect=converted),patch.object(sd.subprocess,'run',return_value=SimpleNamespace(returncode=0,stderr=probe)),self.assertNoLogs(sd.LOG,level='WARNING'):
                target=Path(folder)/'clip.part';self.assertEqual(sd._download(ROW,event,target,'fixture-ffmpeg',10000,native=True),2000);self.assertTrue(target.exists());self.assertFalse(target.with_suffix('.sdk.part').exists())
        with tempfile.TemporaryDirectory() as folder,patch.object(recordings,'download_raw',side_effect=downloaded),patch.object(sd.sys,'platform','offline'),patch.object(sd.subprocess,'Popen',side_effect=converted),patch.object(sd.subprocess,'run',return_value=SimpleNamespace(returncode=0,stderr=b'Duration: 00:00:15.90')),patch.object(sd.LOG,'warning'):
            with self.assertRaises(sd.RetryableRecordingError):sd._download(ROW,event,Path(folder)/'clip.part','fixture-ffmpeg',10000,native=True)

    def test_duration_diagnostics_cross_worker_pipe_and_reject_untrusted_values(self):
        from io import BytesIO
        from types import SimpleNamespace
        diagnostic={'cause':'duration_short','expected_s':20.0,'actual_s':15.0,'actual_known':True,'probe_exitcode':0,'raw_bytes':2000,'mp4_bytes':2000}
        error=sd.RetryableRecordingError('Durata del filmato SD incompleta: copia non accettata.');error.validation=diagnostic
        data={'operation':'download','row':ROW,'event':{'native_name':''},'target':'unused','binary':'unused','max_bytes':10000,'compatible':False};output=BytesIO()
        with patch.object(sd.sys,'stdin',SimpleNamespace(buffer=BytesIO(json.dumps(data).encode()))),patch.object(sd.sys,'stdout',SimpleNamespace(buffer=output)),patch.object(sd,'_download',side_effect=error),patch.object(sd.os,'_exit'):
            sd.worker_main()
        response=json.loads(output.getvalue().split(b'NG_SD_RESULT:',1)[1]);self.assertEqual(response['validation'],diagnostic);self.assertTrue(response['retryable'])
        def process(value):return SimpleNamespace(returncode=0,communicate=lambda **kwargs:(b'NG_SD_RESULT:'+json.dumps({**response,'validation':value}).encode()+b'\n',None),poll=lambda:0)
        with patch.object(sd.sys,'platform','offline'),patch.object(sd.subprocess,'Popen',return_value=process(diagnostic)),self.assertLogs(sd.LOG,level='WARNING') as capture:
            with self.assertRaises(sd.RetryableRecordingError):sd._worker('list',ROW)
        self.assertIn('cause=duration_short',' '.join(capture.output));self.assertNotIn(ROW['password'],' '.join(capture.output))
        for invalid in ({**diagnostic,'cause':'PRIVATE-SECRET'},{**diagnostic,'expected_s':'PRIVATE-SECRET'},{**diagnostic,'expected_s':True},{**diagnostic,'raw_bytes':-1},{**diagnostic,'extra':'PRIVATE-SECRET'},{**diagnostic,'actual_s':float('nan')},{**diagnostic,'actual_s':float('inf')}):
            with self.subTest(invalid=invalid),patch.object(sd.sys,'platform','offline'),patch.object(sd.subprocess,'Popen',return_value=process(invalid)),self.assertNoLogs(sd.LOG,level='WARNING'):
                with self.assertRaises(sd.RetryableRecordingError):sd._worker('list',ROW)

    def test_script_worker_preserves_adapter_exception_types_without_network(self):
        payload={'operation':'list','row':dict(ROW,host='not-an-ip'),'start':'2026-01-01T00:00:00Z','end':'2026-01-01T01:00:00Z'}
        process=subprocess.run([sys.executable,'-m',sd.__name__,'--sd-worker'],input=json.dumps(payload).encode(),capture_output=True,timeout=10)
        result=json.loads(next(line[len(b'NG_SD_RESULT:'):] for line in process.stdout.splitlines() if line.startswith(b'NG_SD_RESULT:')))
        self.assertFalse(result['ok']);self.assertIn('Accesso SD non configurato',result['message']);self.assertNotIn(ROW['password'],str(result))

if __name__=='__main__':unittest.main()
