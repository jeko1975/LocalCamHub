"""Portable source-proposal regressions: fake inputs only, no SDK/cameras/media."""
from contextlib import contextmanager,nullcontext
from datetime import datetime,timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
import io,json,os,re,struct,subprocess,sys,tempfile,time,unittest
from localcamhub_app.cameras.hikvision import camera_native as native
from localcamhub_app.cameras import native_recordings as provider
from localcamhub_app.cameras import sd_recordings as sd
from localcamhub_app.server import camera_archive as archive

ROW={'host':'192.0.2.55','username':'synthetic','password':'synthetic-only','enabled':True,'label':'synthetic'}
EVENT={'native_size':2048,'native_name':b'synthetic','channel':1,'start':'2026-01-01T00:00:00Z','end':'2026-01-01T00:00:20Z'}
VALIDATION={'cause':'duration_short','expected_s':20.0,'actual_s':15.0,'actual_known':True,'probe_exitcode':0,'raw_bytes':2048,'mp4_bytes':2048}
DIAG={'phase':'native_receive','cause':'connection_closed','raw_bytes':2048,'block_count':2,'header_seen':True,'eof_received':False}
MESSAGE='La telecamera non ha completato il filmato SD: riprovare.'

def block(kind,payload=b''):return struct.pack('!2I',len(payload)+8,kind)+payload
def stream(tail):
    header=b'IMKH'+bytes(36)
    return struct.pack('!4I',16,0x29000000,1,0)+block(19,struct.pack('!4I',0,0,0,40)+header)+tail
class MemorySocket:
    def __init__(self,data):self.data=bytearray(data);self.closed=False
    def recv(self,count):
        count=min(count,7,len(self.data));out=bytes(self.data[:count]);del self.data[:count];return out
    def sendall(self,data):pass
    def settimeout(self,_):pass
    def shutdown(self,_):pass
    def close(self):self.closed=True
def device_type(data,records):
    class Device(native.Session):
        def __init__(self,row,**kwargs):
            super().__init__(row,**kwargs);self.fake=MemorySocket(data);records.append(self.fake)
            self.session_id=b'\1\2\3\4';self.seed=12345678;self.key=b'0123456789abcdef';self.local_ip=b'\1\2\3\4'
        def __enter__(self):return self
        def __exit__(self,*args):pass
        def clock(self):return datetime.now()
        @contextmanager
        def wire(self,idle=8):
            w=object.__new__(native.Wire);w.deadline=self.deadline;w.stop=self.stop;w.idle=idle;w.last=time.monotonic();w.on_tick=None;w.sock=self.fake
            try:yield w
            finally:w.close()
    return Device

class SchemaTests(unittest.TestCase):
    def test_valid_metadata_copies_and_rejects_unknown_keys_types_limits(self):
        self.assertEqual(sd.download_diagnostic(DIAG),DIAG);self.assertIsNot(sd.download_diagnostic(DIAG),DIAG)
        variants=[None,[],{**DIAG,'host':'PRIVATE'},{**DIAG,'cause':'PRIVATE'},{**DIAG,'phase':'duration'},{**DIAG,'header_seen':1}]
        variants += [{**DIAG,'raw_bytes':v} for v in (True,float('nan'),float('inf'),10**400,-1,900*1024**2+1,'123')]
        variants += [{**DIAG,'attempt':v} for v in (0,4,True,float('nan'))]
        for value in variants:self.assertIsNone(sd.download_diagnostic(value))
    def test_existing_duration_schema_retained_unknown_nan_bool_huge_dropped(self):
        self.assertEqual(sd.validation_diagnostic(VALIDATION),VALIDATION)
        for value in ({**VALIDATION,'private':'PRIVATE'},{**VALIDATION,'expected_s':True},{**VALIDATION,'actual_s':float('nan')},{**VALIDATION,'expected_s':10**400},{**VALIDATION,'actual_known':1}):
            self.assertIsNone(sd.validation_diagnostic(value))
    def test_copy_drops_malformed_metadata_as_unit_without_error_string_change(self):
        error=sd.RetryableRecordingError(MESSAGE)
        sd._copy_failure_metadata(error,{'download_diagnostic':{**DIAG,'raw':'PRIVATE'},'validation':{**VALIDATION,'extra':'PRIVATE'}})
        self.assertFalse(hasattr(error,'download_diagnostic'));self.assertFalse(hasattr(error,'validation'));self.assertEqual(str(error),MESSAGE)
    def test_invalid_join_tokens_do_not_log(self):
        with patch.object(sd.LOG,'warning') as log:
            for token in (True,0,-1,float('nan'),10**400,'1'):sd.log_event_failure(RuntimeError('PRIVATE'),token,1)
        log.assert_not_called()

class NativePropagation(unittest.TestCase):
    def test_diagnostic_capture_failure_cannot_replace_error_or_skip_cleanup(self):
        with tempfile.TemporaryDirectory() as folder,patch.object(sd,'_annotate_download_failure',side_effect=RuntimeError('Synthetic diagnostics failure')):
            target=Path(folder)/'out.mp4'
            # The actual output path, rather than an invented cleanup target.
            def failed(row,event,path,*args,**kwargs):
                path.write_bytes(bytes(2048));target.write_bytes(b'partial');raise sd.RecordingError(MESSAGE)
            with self.assertRaises(sd.RecordingError) as caught:sd._download(ROW,EVENT,target,'unused',10000,native=True,_raw_provider=failed)
            self.assertEqual(str(caught.exception),MESSAGE);self.assertEqual(list(Path(folder).iterdir()),[])
    def test_fragmented_disconnect_preserves_precleanup_counts_through_provider_and_pipeline(self):
        sockets=[];data=stream(block(20,b'x'*2008))
        with tempfile.TemporaryDirectory() as folder,patch.object(provider,'Session',device_type(data,sockets)):
            target=Path(folder)/'out.mp4'
            with self.assertRaises(sd.RetryableRecordingError) as caught:sd._download(ROW,EVENT,target,'unused',10000,native=True)
            error=caught.exception
            self.assertEqual(str(error),'La telecamera ha chiuso il trasferimento SD: riprovare.')
            self.assertEqual(sd.error_reason(error),'connection_closed')
            # Block 19 announced values (zero in this synthetic header) travel as numbers too.
            self.assertEqual(error.download_diagnostic,{**DIAG,'announced_bytes':0,'announced_seconds':0,'announced_frames':0});self.assertEqual(list(Path(folder).iterdir()),[])
        self.assertTrue(sockets[0].closed)
    def test_bad_block_and_explicit_early_eof_are_separate_causes_with_known_flags(self):
        for tail,cause,eof,count in ((struct.pack('!2I',7,20),'invalid_block',False,1),(block(21),'invalid_block',True,2)):
            sockets=[]
            with self.subTest(cause=cause,eof=eof),tempfile.TemporaryDirectory() as folder,patch.object(provider,'Session',device_type(stream(tail),sockets)):
                with self.assertRaises(sd.RecordingError) as caught:sd._download(ROW,EVENT,Path(folder)/'out','unused',10000,native=True)
                d=caught.exception.download_diagnostic
                self.assertEqual((d['cause'],d['eof_received'],d['block_count'],d['raw_bytes']),(cause,eof,count,40))
                self.assertEqual(list(Path(folder).iterdir()),[])
    def test_duration_failure_retains_validation_and_observed_default_native_eof(self):
        sockets=[]
        def converted(command,**kwargs):
            Path(command[-1]).write_bytes(bytes(2048));return SimpleNamespace(returncode=0,poll=lambda:0)
        with tempfile.TemporaryDirectory() as folder,patch.object(provider,'Session',device_type(stream(block(20,b'x'*2008)+block(21)),sockets)),patch.object(sd.sys,'platform','offline'),patch.object(sd.subprocess,'Popen',side_effect=converted),patch.object(sd.subprocess,'run',return_value=SimpleNamespace(returncode=0,stderr=b'Duration: 00:00:15.00')),patch.object(sd.LOG,'warning'):
            with self.assertRaises(sd.RetryableRecordingError) as caught:sd._download(ROW,EVENT,Path(folder)/'out','unused',10000,native=True)
            self.assertEqual(caught.exception.validation,VALIDATION)
            self.assertEqual(caught.exception.download_diagnostic,{'phase':'duration','cause':'duration_short','header_seen':True,'eof_received':True,'raw_bytes':2048,'mp4_bytes':2048})
            self.assertEqual(list(Path(folder).iterdir()),[])
    def test_custom_raw_provider_success_does_not_invent_eof_or_header(self):
        def raw(row,event,path,*args,**kwargs):path.write_bytes(bytes(2048));return 2048
        def converted(command,**kwargs):Path(command[-1]).write_bytes(bytes(2048));return SimpleNamespace(returncode=0,poll=lambda:0)
        with tempfile.TemporaryDirectory() as folder,patch.object(sd.sys,'platform','offline'),patch.object(sd.subprocess,'Popen',side_effect=converted),patch.object(sd.subprocess,'run',return_value=SimpleNamespace(returncode=0,stderr=b'Duration: 00:00:15.00')),patch.object(sd.LOG,'warning'):
            with self.assertRaises(sd.RetryableRecordingError) as caught:sd._download(ROW,EVENT,Path(folder)/'out','unused',10000,native=True,_raw_provider=raw)
            self.assertNotIn('eof_received',caught.exception.download_diagnostic);self.assertNotIn('header_seen',caught.exception.download_diagnostic)

    def test_access_callback_exception_keeps_type_and_precleanup_counts(self):
        sockets=[]
        def revoked(value):raise PermissionError('Synthetic access revoked')
        with tempfile.TemporaryDirectory() as folder,patch.object(provider,'Session',device_type(stream(block(20,b'x'*2008)+block(21)),sockets)):
            with self.assertRaises(PermissionError) as caught:sd._download(ROW,EVENT,Path(folder)/'out','unused',10000,native=True,progress=revoked)
            self.assertEqual(str(caught.exception),'Synthetic access revoked')
            self.assertEqual(caught.exception.download_diagnostic['cause'],'operation_error')
            self.assertEqual(caught.exception.download_diagnostic['raw_bytes'],40)
            self.assertEqual(list(Path(folder).iterdir()),[])
        self.assertTrue(sockets[0].closed)

class WorkerPropagation(unittest.TestCase):
    def run_response(self,response):
        error=sd.RetryableRecordingError(MESSAGE);error.download_diagnostic=response.get('download_diagnostic');error.validation=response.get('validation')
        incoming=io.BytesIO(json.dumps({'operation':'download','row':ROW,'event':{**EVENT,'native_name':'00'},'target':'synthetic','binary':'unused','max_bytes':10000,'compatible':False}).encode());outgoing=io.BytesIO()
        with patch.object(sd.sys,'stdin',SimpleNamespace(buffer=incoming)),patch.object(sd.sys,'stdout',SimpleNamespace(buffer=outgoing)),patch.object(sd,'_download',side_effect=error),patch.object(sd.os,'_exit'):
            sd.worker_main()
        return json.loads(outgoing.getvalue().decode().split(':',1)[1])
    def test_worker_main_sanitizes_before_pipe_while_preserving_public_error(self):
        result=self.run_response({'download_diagnostic':DIAG,'validation':VALIDATION})
        self.assertEqual(result,{'ok':False,'message':MESSAGE,'retryable':True,'download_diagnostic':DIAG,'validation':VALIDATION})
        bad=self.run_response({'download_diagnostic':{**DIAG,'private':'PRIVATE'},'validation':{**VALIDATION,'private':'PRIVATE'}})
        self.assertEqual(bad,{'ok':False,'message':MESSAGE,'retryable':True})
    @unittest.skipUnless(os.name=='nt','Existing private worker/Job targets Windows.')
    def test_actual_private_worker_decoder_keeps_valid_metadata_and_drops_bad_json_fields(self):
        original_popen=subprocess.Popen
        for mode in ('valid','validation_only','malformed','validation_logger_failure'):
            response={'ok':False,'retryable':True,'message':MESSAGE,'download_diagnostic':DIAG,'validation':VALIDATION}
            if mode=='malformed':response['download_diagnostic']={**DIAG,'private':'PRIVATE'};response['validation']={**VALIDATION,'private':'PRIVATE'}
            if mode=='validation_only':response.pop('download_diagnostic')
            program='import sys; sys.stdin.buffer.read(); sys.stdout.write('+repr('NG_SD_RESULT:'+json.dumps(response)+'\n')+'); sys.stdout.flush()'
            children=[]
            def start(command,**kwargs):
                child=original_popen([sys.executable,'-c',program],**kwargs);children.append(child);return child
            logger_fault=patch.object(sd,'log_validation_failure',side_effect=RuntimeError('PRIVATE-OBSERVER')) if mode=='validation_logger_failure' else nullcontext()
            with self.subTest(mode=mode),tempfile.TemporaryDirectory() as folder,patch.object(sd.subprocess,'Popen',side_effect=start),patch.object(sd.LOG,'warning'),logger_fault:
                target=Path(folder)/'out';target.write_bytes(bytes(2048));target.with_suffix('.sdk.part').write_bytes(bytes(2048))
                with self.assertRaises(sd.RetryableRecordingError) as caught:sd._worker('download',ROW,event={**EVENT,'native_name':'00'},target=str(target),binary='unused',max_bytes=10000,compatible=False)
                self.assertEqual(str(caught.exception),MESSAGE);self.assertTrue(all(p.poll() is not None for p in children));self.assertEqual(list(Path(folder).iterdir()),[])
                if mode in ('valid','validation_logger_failure'):self.assertEqual(caught.exception.validation,VALIDATION);self.assertEqual(caught.exception.download_diagnostic,{**DIAG,'mp4_bytes':2048})
                elif mode=='validation_only':
                    self.assertEqual(caught.exception.validation,VALIDATION);self.assertEqual(caught.exception.download_diagnostic,{'phase':'duration','cause':'duration_short','raw_bytes':2048,'mp4_bytes':2048})
                else:
                    self.assertFalse(hasattr(caught.exception,'validation'));self.assertEqual(caught.exception.download_diagnostic['phase'],'worker')
                    self.assertNotIn('PRIVATE',json.dumps(sd._failure_metadata(caught.exception)))

class ArchiveJoin(unittest.TestCase):
    def test_nonadjacent_failures_and_retries_join_by_tokens_not_log_order(self):
        base_start=datetime.now(sd.UTC).replace(microsecond=0)-timedelta(minutes=10)
        events=[{**EVENT,'id':str(i),'token':'NativeRecording_1','start':sd.stamp(base_start+timedelta(seconds=i*30)),'end':sd.stamp(base_start+timedelta(seconds=i*30+20))} for i in (1,2,3)]
        class Device:
            def __init__(self,row):pass
            def discover(self):return self
            def list_events(self,*args):return events
        def download(row,event,target,*args,**kwargs):
            if event['id']=='2':target.write_bytes(bytes(2048));return 2048
            error=sd.RetryableRecordingError(MESSAGE);error.download_diagnostic=dict(DIAG)
            with patch.object(sd,'_worker',side_effect=error),patch.object(sd.time,'sleep'):return sd.retry_worker('download',row,event=event)
        with tempfile.TemporaryDirectory() as folder:
            base=Path(folder);engine=archive.Archive(base,lambda:{'synthetic':ROW},SimpleNamespace(Device=Device,download=download))
            self.addCleanup(engine.close);engine.save({'enabled':True,'directory':str(base/'archive'),'initial_days':1,'sd_cameras':None})
            with self.assertLogs(level='INFO') as capture:engine.cycle('synthetic-slot')
            failed=[];safe=[]
            for record in capture.records:
                text=record.getMessage()
                if text.startswith('archive_download_failed'):failed.append(tuple(map(int,re.search(r'diagnostic_cycle=(\d+) diagnostic_case=(\d+)',text).groups())))
                if text.startswith('sd_event_failure'):safe.append(json.loads(text.split('diagnostic=',1)[1]))
            self.assertEqual(len(failed),2);self.assertEqual([x[1] for x in failed],[1,3])
            self.assertEqual(set(failed),{(x['diagnostic_cycle'],x['diagnostic_case']) for x in safe})
            self.assertTrue(all(x['download_diagnostic']['attempt']==3 for x in safe));self.assertGreater(sd.next_diagnostic_cycle(),failed[0][0])
            for value in safe:
                self.assertEqual(set(value),{'diagnostic_cycle','diagnostic_case','download_diagnostic'})
                self.assertNotIn('synthetic',json.dumps(value));self.assertNotIn('192.0.2.55',json.dumps(value))
            self.assertEqual((engine.state['downloaded'],engine.state['errors']),(1,2))
    def test_new_process_counter_scope_is_explicitly_not_persistent(self):
        output=subprocess.check_output([sys.executable,'-c','from localcamhub_app.cameras import sd_recordings as s; print(s.next_diagnostic_cycle())'],timeout=5)
        self.assertEqual(output.strip(),b'1')

class ObserverHardening(unittest.TestCase):
    @staticmethod
    def unavailable(kind):
        class Unavailable(kind):
            @property
            def download_diagnostic(self):raise RuntimeError('PRIVATE-OBSERVER')
        return Unavailable
    @staticmethod
    def worker_reply(error):
        incoming=io.BytesIO(json.dumps({'operation':'download','row':ROW,'event':{**EVENT,'native_name':'00'},'target':'synthetic','binary':'unused','max_bytes':10000,'compatible':False}).encode());outgoing=io.BytesIO()
        with patch.object(sd.sys,'stdin',SimpleNamespace(buffer=incoming)),patch.object(sd.sys,'stdout',SimpleNamespace(buffer=outgoing)),patch.object(sd,'_download',side_effect=error),patch.object(sd.os,'_exit'):
            sd.worker_main()
        return json.loads(outgoing.getvalue().decode().split(':',1)[1])
    def test_native_translation_preserves_original_when_getter_or_capture_helper_fails(self):
        kind=self.unavailable(native.NativeRetryableError)
        for fault in ('getter','helper'):
            error=kind(MESSAGE);error.validation=dict(VALIDATION)
            with self.subTest(fault=fault),patch.object(provider,'Session',side_effect=error):
                if fault=='helper':
                    with patch.object(provider,'_failure_metadata',side_effect=RuntimeError('PRIVATE-OBSERVER')):
                        with self.assertRaises(sd.RetryableRecordingError) as caught:
                            with provider.session(ROW):pass
                else:
                    with self.assertRaises(sd.RetryableRecordingError) as caught:
                        with provider.session(ROW):pass
                    self.assertEqual(caught.exception.validation,VALIDATION)
                self.assertIs(type(caught.exception),sd.RetryableRecordingError);self.assertEqual(str(caught.exception),MESSAGE)
    def test_one_unavailable_field_does_not_erase_valid_independent_metadata(self):
        error=self.unavailable(RuntimeError)('PRIVATE-FUNCTIONAL');error.validation=dict(VALIDATION)
        self.assertEqual(sd._failure_metadata(error),{'validation':VALIDATION})
        class NoValidation(RuntimeError):
            @property
            def validation(self):raise RuntimeError('PRIVATE-OBSERVER')
        other=NoValidation('PRIVATE-FUNCTIONAL');other.download_diagnostic=dict(DIAG)
        self.assertEqual(sd._failure_metadata(other),{'download_diagnostic':DIAG})
    def test_schema_getter_and_setter_faults_do_not_replace_target_error(self):
        class ReadOnly(sd.RetryableRecordingError):
            @property
            def download_diagnostic(self):return None
            @download_diagnostic.setter
            def download_diagnostic(self,value):raise RuntimeError('PRIVATE-OBSERVER')
        error=ReadOnly(MESSAGE)
        self.assertIs(sd._copy_failure_metadata(error,{'download_diagnostic':DIAG,'validation':VALIDATION}),error)
        self.assertEqual(error.validation,VALIDATION);self.assertEqual(str(error),MESSAGE)
        normal=sd.RecordingError(MESSAGE);normal.download_diagnostic=dict(DIAG);normal.validation=dict(VALIDATION)
        with patch.object(sd,'download_diagnostic',side_effect=RuntimeError('PRIVATE-OBSERVER')):
            self.assertEqual(sd._failure_metadata(normal),{'validation':VALIDATION})
            target=sd.RecordingError(MESSAGE);self.assertIs(sd._copy_failure_metadata(target,{'download_diagnostic':DIAG,'validation':VALIDATION}),target)
            self.assertEqual(target.validation,VALIDATION)
        class BadMapping:
            def get(self,key):raise RuntimeError('PRIVATE-OBSERVER')
        self.assertIs(sd._copy_failure_metadata(error,BadMapping()),error)
        with patch.object(sd,'validation_diagnostic',side_effect=RuntimeError('PRIVATE-OBSERVER')),patch.object(sd.LOG,'warning') as log:
            sd.log_validation_failure(VALIDATION)
            log.assert_not_called()
    def test_worker_main_preserves_all_original_response_branches_on_observer_fault(self):
        cases=[(sd.RetryableRecordingError,MESSAGE,True),(sd.RecordingError,MESSAGE,None),(ValueError,'Parametri non validi: controllare valori, intervalli e opzioni supportate.',None),(RuntimeError,'Operazione non riuscita: riprovare o verificare il collegamento.',None)]
        for kind,message,retry in cases:
            error=self.unavailable(kind)(MESSAGE)
            expected={'ok':False,'message':message}
            if retry is not None:expected['retryable']=retry
            with self.subTest(kind=kind.__name__):self.assertEqual(self.worker_reply(error),expected)
        with patch.object(sd,'_failure_metadata',side_effect=RuntimeError('PRIVATE-OBSERVER')):
            self.assertEqual(self.worker_reply(sd.RetryableRecordingError(MESSAGE)),{'ok':False,'message':MESSAGE,'retryable':True})
    def test_retry_metadata_getter_fault_preserves_original_final_failure(self):
        error=self.unavailable(sd.RetryableRecordingError)(MESSAGE)
        with patch.object(sd,'_worker',side_effect=error) as worker,patch.object(sd.time,'sleep'),patch.object(sd.LOG,'warning'):
            with self.assertRaises(sd.RetryableRecordingError) as caught:sd.retry_worker('download',ROW,event=EVENT)
            self.assertIs(caught.exception,error);self.assertEqual(str(caught.exception),MESSAGE);self.assertEqual(worker.call_count,3)
    def test_safe_log_sink_or_serialization_fault_is_optional_and_logs_no_exception_text(self):
        error=self.unavailable(sd.RetryableRecordingError)(MESSAGE)
        with self.assertLogs(sd.LOG,level='WARNING') as capture:self.assertTrue(sd.log_event_failure(error,1,1))
        self.assertNotIn('PRIVATE-OBSERVER',' '.join(capture.output))
        with patch.object(sd.LOG,'warning',side_effect=RuntimeError('PRIVATE-OBSERVER')):self.assertFalse(sd.log_event_failure(error,1,1))
        with patch.object(sd.json,'dumps',side_effect=RuntimeError('PRIVATE-OBSERVER')):self.assertFalse(sd.log_event_failure(error,1,1))
        with patch.object(sd.LOG,'warning',side_effect=RuntimeError('PRIVATE-OBSERVER')):sd.log_validation_failure(VALIDATION)
    def test_duration_diagnostic_logger_failure_preserves_original_error_in_worker_pipe(self):
        sockets=[]
        def converted(command,**kwargs):Path(command[-1]).write_bytes(bytes(2048));return SimpleNamespace(returncode=0,poll=lambda:0)
        with tempfile.TemporaryDirectory() as folder:
            target=Path(folder)/'out.mp4'
            payload={'operation':'download','row':ROW,'event':{**EVENT,'native_name':EVENT['native_name'].hex()},'target':str(target),'binary':'unused','max_bytes':10000,'compatible':False}
            incoming=io.BytesIO(json.dumps(payload).encode());outgoing=io.BytesIO()
            with patch.object(provider,'Session',device_type(stream(block(20,b'x'*2008)+block(21)),sockets)),patch.object(sd.sys,'platform','offline'),patch.object(sd.sys,'stdin',SimpleNamespace(buffer=incoming)),patch.object(sd.sys,'stdout',SimpleNamespace(buffer=outgoing)),patch.object(sd.subprocess,'Popen',side_effect=converted),patch.object(sd.subprocess,'run',return_value=SimpleNamespace(returncode=0,stderr=b'Duration: 00:00:15.00')),patch.object(sd,'log_validation_failure',side_effect=RuntimeError('PRIVATE-OBSERVER')),patch.object(sd.os,'_exit'),patch.object(sd,'WORKER_DOWNLOAD_SDK',False):
                sd.worker_main()
            result=json.loads(outgoing.getvalue().decode().split(':',1)[1])
            self.assertEqual((result['ok'],result['retryable'],result['message']),(False,True,'Durata del filmato SD incompleta: copia non accettata.'))
            self.assertEqual(result['validation'],VALIDATION);self.assertEqual(result['download_diagnostic']['cause'],'duration_short')
            self.assertNotIn('PRIVATE-OBSERVER',json.dumps(result));self.assertEqual(list(Path(folder).iterdir()),[])
    def test_observer_or_cycle_token_failure_does_not_abort_manual_failure_ledger(self):
        event={**EVENT,'id':'synthetic-event','token':'NativeRecording_1'}
        class Device:
            def __init__(self,row):pass
            def discover(self):return self
            def list_events(self,*args):return [event]
        error=self.unavailable(sd.RetryableRecordingError)(MESSAGE)
        def download(*args,**kwargs):raise error
        for observer in ('log_event_failure','next_diagnostic_cycle'):
            with self.subTest(observer=observer),tempfile.TemporaryDirectory() as folder,patch.object(sd,observer,side_effect=RuntimeError('PRIVATE-OBSERVER')):
                base=Path(folder);engine=archive.Archive(base,lambda:{'synthetic':ROW},SimpleNamespace(Device=Device,download=download))
                try:
                    engine.save({'enabled':True,'directory':str(base/'archive'),'initial_days':1,'sd_cameras':None})
                    with self.assertLogs(level='INFO') as capture:
                        self.assertTrue(engine.cycle('synthetic-manual',cameras=['synthetic'],start_at=sd.instant(event['start']),end_at=sd.instant(event['end'])))
                    with engine.database() as db:ledger=db.execute('SELECT reason FROM replay_failures').fetchall()
                    self.assertEqual(ledger,[('incomplete_transfer',)]);self.assertEqual(engine.state['errors'],1)
                    self.assertNotIn('PRIVATE-OBSERVER',' '.join(capture.output))
                    if observer=='next_diagnostic_cycle':self.assertFalse(any('diagnostic_cycle=' in r.getMessage() for r in capture.records))
                finally:engine.close()

if __name__=='__main__':unittest.main()
