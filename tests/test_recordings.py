# Copyright (C) 2026 LocalCamHub contributors; SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Regressioni archivio: pianificazione, quota, incrementale e confini LAN."""
from datetime import datetime,timedelta
from pathlib import Path
import hashlib
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
from types import SimpleNamespace
import asyncio
from aiohttp.test_utils import TestClient,TestServer
from localcamhub_app.server import camera_archive as archive
from localcamhub_app.cameras import sd_recordings as sd
from localcamhub_app.cameras import sd_recordings_sdk as sdk
from localcamhub_app.server import video_server as video
from localcamhub_app.cameras import ip_cameras
from test_video import Backend

ROW={'label':'Camera test','host':'192.168.50.55','username':'test-user','password':'test-only',
     'enabled':True,'paths':'/ch1/main','port':'554','model':'test','mode':'compatible','note':''}

def event(number=1):
    end=datetime.now(sd.UTC).replace(microsecond=0)-timedelta(minutes=10-number)
    return {'id':hashlib.sha256(str(number).encode()).hexdigest(),'token':'OnvifRecordingToken_1',
            'start':sd.stamp(end-timedelta(seconds=20)),'end':sd.stamp(end),
            'clock_start':sd.stamp(end-timedelta(seconds=20)),'clock_end':sd.stamp(end)}

class Storage(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.base=Path(self.temp.name);self.destination=self.base/'archive'
        self.calls=[];self.downloads=[]
        parent=self
        class Device:
            def __init__(self,row):self.row=row
            def discover(self):return self
            def list_events(self,start,end):parent.calls.append((start,end));return [event(1),event(2)]
        def download(row,event,target,binary,max_bytes,**kwargs):
            parent.downloads.append(event['id']);target.write_bytes(b'video'*1000)
            if kwargs.get('progress'):kwargs['progress'](target.stat().st_size)
            return target.stat().st_size
        self.provider=SimpleNamespace(Device=Device,download=download)
        self.worker=archive.Archive(self.base,lambda:{'one':dict(ROW),'two':dict(ROW,label='Camera due')},self.provider)
    def tearDown(self):self.worker.close();self.temp.cleanup()
    def enable(self,**values):return self.worker.save({'enabled':True,'directory':str(self.destination),'initial_days':2,'sd_cameras':None,**values})
    def test_defaults_disabled_and_validations(self):
        self.assertFalse(self.worker.config['enabled']);self.assertFalse(self.destination.exists())
        for payload in ({'times':['24:00']},{'weekdays':[]},{'weekdays':[True]},{'max_gb':0},{'initial_days':366},{'enabled':True},{'directory':str(Path(self.base.anchor))}):
            with self.subTest(payload=payload),self.assertRaises(archive.ArchiveError):archive.normalize(payload)
        config=archive.normalize({'times':['17:00','09:00','09:00'],'weekdays':[4,0]})
        self.assertEqual(config['times'],['09:00','17:00']);self.assertEqual(config['weekdays'],[0,4])
    def test_refuses_nonempty_folder_and_keeps_foreign_files(self):
        self.destination.mkdir();foreign=self.destination/'keep.txt';foreign.write_text('keep')
        with self.assertRaises(archive.ArchiveError):self.enable()
        self.assertEqual(foreign.read_text(),'keep');self.assertFalse(self.worker.config['enabled'])
    def test_schedule_weekdays_and_slots_are_persistent(self):
        self.enable();monday=datetime(2026,10,19,9,0,20)
        self.assertIsNotNone(self.worker.due_slot(monday));self.assertIsNone(self.worker.due_slot(monday.replace(hour=10)))
        self.assertIsNone(self.worker.due_slot(datetime(2026,10,18,9,0)))
        slot=self.worker.due_slot(monday)
        with self.worker.database() as db:db.execute('INSERT INTO slots VALUES (?)',(slot,))
        self.assertIsNone(self.worker.due_slot(monday));self.assertIsNotNone(self.worker.due_slot(monday.replace(hour=17)))
    def test_initial_days_incremental_and_deleted_files_do_not_redownload(self):
        self.enable();self.worker.cycle('one')
        self.assertEqual(len(self.downloads),4)
        for start,end in self.calls:self.assertGreaterEqual(start,datetime.now(sd.UTC)-timedelta(days=2,seconds=10))
        with self.worker.database() as db:
            self.worker.make_room(db,self.destination,5000)
            remaining=db.execute('SELECT COUNT(*) FROM files WHERE removed=0').fetchone()[0]
            self.assertEqual(remaining,1)
        self.worker.cycle('two');self.assertEqual(len(self.downloads),4)
    def test_quota_removes_oldest_only_and_counts_foreign_content(self):
        self.enable()
        with self.worker.database() as db:
            for i in range(3):
                ident=hashlib.sha256(str(i).encode()).hexdigest();relative='one/20261019/'+ident+'.mp4'
                path=self.worker.owned_path(self.destination,relative);path.parent.mkdir(parents=True,exist_ok=True);path.write_bytes(b'x'*100)
                db.execute('INSERT INTO files VALUES (?,?,?,?,?,?,0)',(ident,'one',f'2026-10-19T09:0{i}:00Z','end',relative,100))
            foreign=self.destination/'manual.txt';foreign.write_bytes(b'y'*50);db.commit()
            self.worker.make_room(db,self.destination,200)
            remaining=db.execute('SELECT start FROM files WHERE removed=0').fetchall()
            self.assertEqual(remaining,[('2026-10-19T09:02:00Z',)]);self.assertTrue(foreign.exists())
            with self.assertRaises(archive.ArchiveError):self.worker.owned_path(self.destination,'../../outside.mp4')
    def test_failed_copy_does_not_advance_cursor_and_cleans_partial(self):
        self.enable()
        def fail(*args,**kwargs):args[2].write_bytes(b'partial');raise sd.RecordingError('failed')
        self.provider.download=fail;self.worker.cycle('failed')
        with self.worker.database() as db:self.assertEqual(db.execute("SELECT count(*) FROM meta WHERE key LIKE 'cursor:%'").fetchone()[0],0)
        # Since 2026-12-01 a failed day no longer stops the others: both windows of each camera
        # are tried (2 x 2 x 2), but the cursor stays put.
        self.assertEqual(list(self.destination.rglob('*.part')),[]);self.assertEqual(self.worker.state['errors'],8)
    def test_busy_transfer_does_not_start_another_camera_or_claim_schedule(self):
        self.enable();self.worker.transfer.acquire()
        try:self.worker.cycle('busy')
        finally:self.worker.transfer.release()
        self.assertFalse(self.calls)
        with self.worker.database() as db:self.assertIsNone(db.execute("SELECT 1 FROM slots WHERE slot='busy'").fetchone())

    def test_deploy_worker_exit_does_not_record_failure_or_advance_cursor(self):
        self.enable();marker=self.base.parent/'_deploy'/'staging'/self.base.name;marker.mkdir(parents=True)
        try:
            for listing in (False,True):
                with self.subTest(listing=listing):
                    if listing:
                        with patch.object(self.provider.Device,'list_events',side_effect=sd.WorkerInterruptedError('exit')):
                            result=self.worker.cycle('plate-replay:'+('a'*32),cameras={'one'},start_at=datetime.now(sd.UTC)-timedelta(days=1),end_at=datetime.now(sd.UTC))
                    else:
                        with patch.object(self.provider,'download',side_effect=sd.WorkerInterruptedError('exit')):
                            result=self.worker.cycle('plate-replay:'+('a'*32),cameras={'one'},start_at=datetime.now(sd.UTC)-timedelta(days=1),end_at=datetime.now(sd.UTC))
                    self.assertFalse(result);self.assertTrue(self.worker.state['deployment_interrupted']);self.assertEqual(self.worker.state['errors'],0)
                    with self.worker.database() as db:
                        self.assertEqual(db.execute('SELECT COUNT(*) FROM replay_failures').fetchone()[0],0)
                        self.assertEqual(db.execute("SELECT COUNT(*) FROM meta WHERE key LIKE 'replay_cursor:%'").fetchone()[0],0)
            with patch.object(self.provider,'download',side_effect=sd.WorkerInterruptedError('exit')):
                self.assertFalse(self.worker.cycle('scheduled'))
            with self.worker.database() as db:self.assertIsNone(db.execute("SELECT 1 FROM slots WHERE slot='scheduled'").fetchone())
            async def sleep(_):self.worker.stop.set()
            with patch.object(archive.asyncio,'sleep',side_effect=sleep),patch.object(self.worker,'due_slot',return_value='scheduled'),patch.object(self.worker,'cycle') as cycle:
                asyncio.run(self.worker.run());cycle.assert_not_called()
        finally:marker.rmdir()
    def test_worker_exit_without_deploy_is_a_recorded_failure(self):
        self.enable()
        with patch.object(self.provider,'download',side_effect=sd.WorkerInterruptedError('exit')):
            self.assertTrue(self.worker.cycle('plate-replay:'+('b'*32),cameras={'one'},start_at=datetime.now(sd.UTC)-timedelta(days=1),end_at=datetime.now(sd.UTC)))
        self.assertFalse(self.worker.state['deployment_interrupted']);self.assertGreater(self.worker.state['errors'],0)
        with self.worker.database() as db:self.assertEqual({row[0] for row in db.execute('SELECT reason FROM replay_failures')},{'worker_exit'})

    def test_usage_ignores_only_disappeared_entries_and_still_counts_foreign_bytes(self):
        self.enable();foreign=self.destination/'keep.txt';foreign.write_bytes(b'foreign')
        transient=self.destination/'.write-test-fixture-race';transient.write_bytes(b'transient')
        original=Path.is_file
        def disappear(path):
            present=original(path)
            if path==transient and present:path.unlink()
            return present
        with self.worker.database() as db,patch.object(Path,'is_file',disappear):
            self.assertEqual(self.worker.usage(db,self.destination),len(b'foreign'))
        self.assertEqual(foreign.read_bytes(),b'foreign');self.assertFalse(transient.exists())

    def test_usage_preserves_permission_and_other_io_errors(self):
        self.enable();foreign=self.destination/'unreadable.txt';foreign.write_bytes(b'foreign')
        original=Path.stat
        for error in (PermissionError(13,'fixture denied'),OSError(5,'fixture I/O')):
            def denied(path,*args,**kwargs):
                if path==foreign:raise error
                return original(path,*args,**kwargs)
            with self.subTest(error=type(error).__name__),self.worker.database() as db,patch.object(Path,'stat',denied):
                with self.assertRaises(type(error)):self.worker.usage(db,self.destination)
        self.assertEqual(foreign.read_bytes(),b'foreign')

    def test_cycle_keeps_downloading_when_a_write_probe_disappears_during_usage(self):
        self.enable();transient=self.destination/'.write-test-fixture-race'
        original_is_file=Path.is_file;original_usage=self.worker.usage
        def disappear(path):
            present=original_is_file(path)
            if path==transient and present:path.unlink()
            return present
        def usage(*args,**kwargs):
            transient.write_bytes(b'')
            return original_usage(*args,**kwargs)
        slot='plate-replay:'+('c'*32)
        with patch.object(Path,'is_file',disappear),patch.object(self.worker,'usage',side_effect=usage):
            self.assertTrue(self.worker.cycle(slot,cameras={'one'},start_at=datetime.now(sd.UTC)-timedelta(hours=1),end_at=datetime.now(sd.UTC)-timedelta(minutes=5)))
        self.assertEqual(len(self.downloads),2);self.assertEqual(self.worker.state['errors'],0)
        with self.worker.database() as db:
            self.assertEqual(db.execute('SELECT COUNT(*) FROM files WHERE removed=0').fetchone()[0],2)
            self.assertEqual(db.execute('SELECT COUNT(*) FROM replay_failures WHERE slot=?',(slot,)).fetchone()[0],0)

    def test_cleanup_preserves_reserved_sd_sdk_and_capture_siblings(self):
        self.enable();ident='a'*64;relative='one/20261024/'+ident+'.mp4'
        target=self.worker.owned_path(self.destination,relative);target.parent.mkdir(parents=True)
        self.worker.reserve_space(self.destination,ident,2*1024**2)
        partials=[target.with_suffix(suffix) for suffix in ('.part','.sdk.part','.capture.part')]
        for path in partials:path.write_bytes(b'fixture')
        self.worker.prepare_directory(self.worker.config,cleanup=True)
        self.assertTrue(all(path.is_file() for path in partials))
        self.worker.release_space(ident)


class Routes(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp=tempfile.TemporaryDirectory();self.base=Path(self.temp.name)
        ip_cameras.save(self.base/'ip_cameras.ini',{'test':dict(ROW)},lambda p:None)
        self.patch=patch.object(video.aiohttp,'ClientSession',return_value=Backend());self.patch.start()
        self.client=TestClient(TestServer(video.make_app({'ip':'192.168.50.200','lan_network':'192.168.50.0/24','width':640,'height':480,'fps':20,'bitrate':800000},self.base)));await self.client.start_server()
        self.origin={'Origin':'https://'+self.client.make_url('/').authority}
    async def asyncTearDown(self):await self.client.close();self.patch.stop();self.temp.cleanup()
    async def test_archive_defaults_disabled_and_write_requires_server_and_origin(self):
        response=await self.client.get('/api/archive');self.assertFalse((await response.json())['config']['enabled'])
        self.assertEqual((await self.client.post('/api/archive',json={'enabled':False})).status,403)
        with patch.object(video.web.Request,'remote',new=property(lambda self:'192.168.50.99')):
            self.assertEqual((await self.client.get('/api/archive')).status,403)
            self.assertEqual((await self.client.post('/api/archive',json={'enabled':False},headers=self.origin)).status,403)
        self.assertEqual((await self.client.post('/api/archive',json={'enabled':False},headers=self.origin)).status,200)
    async def test_search_validates_time_range_and_expired_download(self):
        response=await self.client.get('/api/ip-events/test?start=2026-10-01T00:00:00Z&end=2026-10-03T00:00:00Z');self.assertEqual(response.status,400)
        response=await self.client.post('/api/ip-event-media',json={'id':'unknown'},headers=self.origin);self.assertEqual(response.status,404)
        response=await self.client.get('/api/ip-event-files/../../server.json');self.assertEqual(response.status,404)
    async def test_day_with_dst_fallback_can_span_25_hours(self):
        class Device:
            def __init__(self,row):pass
            def discover(self):return self
            def list_events(self,*args):return []
        with patch.object(sd,'Device',Device):
            response=await self.client.get('/api/ip-events/test?start=2025-10-25T22:00:00Z&end=2025-10-26T23:00:00Z')
            self.assertEqual(response.status,202)
    async def test_search_public_result_excludes_private_tokens_and_credentials(self):
        class Device:
            def __init__(self,row):pass
            def discover(self):return self
            def list_events(self,*args):return [event(1)]
        with patch.object(sd,'Device',Device):
            response=await self.client.get('/api/ip-events/test?start=2026-10-19T00:00:00Z&end=2026-10-20T00:00:00Z');job=await response.json()
            for _ in range(30):
                response=await self.client.get('/api/ip-event-jobs/'+job['id']);job=await response.json()
                if job['state']=='ready':break
                await asyncio.sleep(.01)
        self.assertEqual(job['state'],'ready');self.assertEqual(len(job['result']['items']),1)
        payload=str(job)
        for private in ('test-user','test-only','192.168.50.55','OnvifRecordingToken'):self.assertNotIn(private,payload)

class Native(unittest.TestCase):
    def test_worker_exit_is_typed_redacted_and_not_automatically_retried(self):
        process=SimpleNamespace(returncode=-9,pid=1234,communicate=lambda **kwargs:(b'PRIVATE-worker-output',b'PRIVATE-stderr'),poll=lambda:-9)
        with patch.object(sd.sys,'platform','fixture'),patch.object(sd.subprocess,'Popen',return_value=process) as launch,self.assertLogs(sd.LOG,level='WARNING') as capture:
            with self.assertRaises(sd.WorkerInterruptedError) as raised:sd.retry_worker('list',ROW,start='2026-10-01T00:00:00Z',end='2026-10-02T00:00:00Z')
        self.assertEqual(launch.call_count,1);self.assertEqual(sd.error_reason(raised.exception),'worker_exit')
        text=' '.join(capture.output)+str(raised.exception);self.assertIn('pid=1234 exitcode=-9',text)
        for private in ('PRIVATE','test-user','test-only'):self.assertNotIn(private,text)
        process.returncode=0;process.poll=lambda:0;process.communicate=lambda **kwargs:(b'x'*(8*1024**2+1),None)
        with patch.object(sd.sys,'platform','fixture'),patch.object(sd.subprocess,'Popen',return_value=process):
            with self.assertRaises(sd.RecordingError) as raised:sd._worker('list',ROW)
        self.assertNotIsInstance(raised.exception,sd.WorkerInterruptedError)

    def test_sdk_abi_and_partial_transfers(self):
        import ctypes
        self.assertEqual(ctypes.sizeof(sd.Login),416)
        self.assertEqual(ctypes.sizeof(sd.FindCondition),96)
        self.assertEqual(ctypes.sizeof(sd.Found),188)
        self.assertEqual(ctypes.sizeof(sd.PlayCondition),116)
        for position,size in ((53,524248),(100,500),(200,3000),(100,1999)):
            with self.subTest(position=position,size=size),self.assertRaises(sd.RecordingError):sd.check_complete(position,size,2000)
        sd.check_complete(100,2000,2000)
    def test_search_closes_handles_and_has_stable_ids_during_overlap(self):
        from contextlib import contextmanager
        class SDK:
            def NET_DVR_GetDVRConfig(self,uid,command,channel,output,size,returned):
                value=sd.Time.from_date(datetime.now());output._obj.year=value.year;output._obj.month=value.month;output._obj.day=value.day;output._obj.hour=value.hour;output._obj.minute=value.minute;output._obj.second=value.second;return 1
            def NET_DVR_FindFile_V30(self,uid,condition):self.index=0;return 12
            def NET_DVR_FindNextFile_V30(self,handle,output):
                self.index+=1
                if self.index>1:return 1003
                f=output._obj;f.name=b'fake-sd-file';f.size=5000
                f.start=sd.Time.from_date(datetime(2026,10,1,9,tzinfo=sd.UTC).astimezone());f.end=sd.Time.from_date(datetime(2026,10,1,9,1,tzinfo=sd.UTC).astimezone());return 1000
            def NET_DVR_FindClose_V30(self,handle):closed.append(handle)
        closed=[];lib=SDK()
        @contextmanager
        def session(row):yield lib,1,1,2
        with patch.object(sdk,'session',session):
            a=sdk.list_events(ROW,datetime(2026,10,1,8,tzinfo=sd.UTC),datetime(2026,10,1,10,tzinfo=sd.UTC))
            b=sdk.list_events(ROW,datetime(2026,10,1,9,0,10,tzinfo=sd.UTC),datetime(2026,10,1,10,tzinfo=sd.UTC))
        self.assertEqual(len(a),2);self.assertEqual([e['id'] for e in a],[e['id'] for e in b]);self.assertEqual(len(closed),4)
        self.assertNotEqual(a[0]['id'],a[1]['id'])
    def test_worker_cancellation_prevents_launch_and_preserves_no_partial(self):
        stop=threading.Event();stop.set()
        with patch.object(sd.subprocess,'Popen') as launch:
            with self.assertRaises(sd.RecordingError):sd._worker('list',ROW,stop=stop,start='2026-10-01T00:00:00Z',end='2026-10-02T00:00:00Z')
            launch.assert_not_called()
    def test_download_retries_transient_failure_but_not_credentials_or_cancellation(self):
        with patch.object(sd,'_worker',side_effect=[sd.RetryableRecordingError('incomplete'),1234]) as worker,patch.object(sd.time,'sleep'):
            self.assertEqual(sd.download(ROW,{'native_name':b'fake'},Path('test.part'),'unused',5000),1234)
            self.assertEqual(worker.call_count,2)
        with patch.object(sd,'_worker',side_effect=sd.RecordingError('credentials')) as worker:
            with self.assertRaises(sd.RecordingError):sd.download(ROW,{},Path('test.part'),'unused',5000)
            self.assertEqual(worker.call_count,1)
        stop=SimpleNamespace(is_set=lambda:False,wait=lambda delay:True)
        with patch.object(sd,'_worker',side_effect=sd.RetryableRecordingError('network')) as worker:
            with self.assertRaisesRegex(sd.RecordingError,'interrotto'):sd.download(ROW,{},Path('test.part'),'unused',5000,stop=stop)
            self.assertEqual(worker.call_count,1)
    def test_repeated_partial_remains_an_error_after_bounded_attempts(self):
        with patch.object(sd,'_worker',side_effect=sd.RetryableRecordingError('partial')) as worker,patch.object(sd.time,'sleep'):
            with self.assertRaises(sd.RetryableRecordingError):sd.download(ROW,{},Path('test.part'),'unused',5000)
            self.assertEqual(worker.call_count,3)
    def test_sdk_error_classification_never_retries_wrong_password(self):
        self.assertIsInstance(sd.sdk_error(SimpleNamespace(NET_DVR_GetLastError=lambda:10),'network'),sd.RetryableRecordingError)
        self.assertNotIsInstance(sd.sdk_error(SimpleNamespace(NET_DVR_GetLastError=lambda:1),'credentials'),sd.RetryableRecordingError)
    def test_download_sends_heartbeat_and_tolerates_unsupported_command(self):
        from contextlib import contextmanager
        for supported in (True,False):
            controls=[];stopped=[];clock=[0];states=iter((0,0,200))
            class SDK:
                def NET_DVR_GetDVRConfig(self,uid,command,channel,output,size,returned):
                    current=sd.Time.from_date(datetime.now())
                    for name,_ in sd.Time._fields_:setattr(output._obj,name,getattr(current,name))
                    return 1
                def NET_DVR_GetFileByTime_V40(self,*args):return 8
                def NET_DVR_PlayBackControl_V40(self,handle,command,*args):
                    controls.append(command);return int(supported) if command==25 else 1
                def NET_DVR_GetDownloadPos(self,*args):clock[0]+=1.25;return next(states)
                def NET_DVR_StopGetFile(self,handle):stopped.append(handle)
            @contextmanager
            def session(row):yield SDK(),1,1,1
            with self.subTest(supported=supported),tempfile.TemporaryDirectory() as folder,patch.object(sdk,'session',session),patch.object(sd.time,'monotonic',side_effect=lambda:clock[0]),patch.object(sd.time,'sleep'):
                with self.assertRaises(sd.RetryableRecordingError):sdk.download(ROW,{'native_size':2000,'channel':1,'start':'2026-10-01T09:00:00Z','end':'2026-10-01T09:00:20Z'},Path(folder)/'video.part','unused',100000)
            self.assertEqual(controls,[1,25,25] if supported else [1,25]);self.assertEqual(stopped,[8])
    def test_slow_buffered_transfer_reaches_converter_without_false_timeout(self):
        from contextlib import contextmanager
        clock=[0];positions=iter((0,0,0,0,100));counter=[0];rawpath=[];stopped=[]
        class SDK:
            def NET_DVR_GetDVRConfig(self,uid,command,channel,output,size,returned):
                current=sd.Time.from_date(datetime.now())
                for name,_ in sd.Time._fields_:setattr(output._obj,name,getattr(current,name))
                return 1
            def NET_DVR_GetFileByTime_V40(self,uid,path,*args):rawpath.append(Path(path.decode('mbcs')));return 8
            def NET_DVR_PlayBackControl_V40(self,*args):return 1
            def NET_DVR_GetDownloadPos(self,*args):
                counter[0]+=1;clock[0]+=35
                if counter[0] in (1,4):
                    with rawpath[0].open('ab') as output:output.write(b'x'*32768)
                return next(positions)
            def NET_DVR_StopGetFile(self,handle):stopped.append(handle)
        @contextmanager
        def session(row):yield SDK(),1,1,1
        with tempfile.TemporaryDirectory() as folder,patch.object(sdk,'session',session),patch.object(sd.time,'monotonic',side_effect=lambda:clock[0]),patch.object(sd.time,'sleep'),patch.object(sd.subprocess,'Popen',side_effect=RuntimeError('converter reached')):
            with self.assertRaisesRegex(RuntimeError,'converter reached'):sdk.download(ROW,{'native_size':3*1024**2,'channel':1,'start':'2026-10-01T09:00:00Z','end':'2026-10-01T09:00:20Z'},Path(folder)/'video.part','unused',1000000)
            self.assertEqual(list(Path(folder).iterdir()),[])
        self.assertEqual(counter[0],5);self.assertEqual(stopped,[8])
    def test_native_failure_stops_handle_and_removes_staging(self):
        from contextlib import contextmanager
        class SDK:
            def NET_DVR_GetDVRConfig(self,uid,command,channel,output,size,returned):
                value=sd.Time.from_date(datetime.now());output._obj.year=value.year;output._obj.month=value.month;output._obj.day=value.day;output._obj.hour=value.hour;output._obj.minute=value.minute;output._obj.second=value.second;return 1
            def NET_DVR_GetFileByTime_V40(self,*args):return 8
            def NET_DVR_PlayBackControl_V40(self,*args):return 1
            def NET_DVR_GetDownloadPos(self,*args):return 200
            def NET_DVR_StopGetFile(self,handle):stopped.append(handle)
        stopped=[]
        @contextmanager
        def session(row):yield SDK(),1,1,1
        with tempfile.TemporaryDirectory() as folder,patch.object(sdk,'session',session):
            target=Path(folder)/'video.part'
            with self.assertRaises(sd.RecordingError):sdk.download(ROW,{'native_name':b'fake','native_size':2000,'channel':1,'start':'2026-10-01T09:00:00Z','end':'2026-10-01T09:00:20Z'},target,'unused',100000)
            self.assertEqual(list(Path(folder).iterdir()),[])
        self.assertEqual(stopped,[8])

if __name__=='__main__':unittest.main()
