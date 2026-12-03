# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Offline queue, restart, quota and cross-clip fixtures. No cameras."""
import asyncio,hashlib,json,tempfile,unittest,sqlite3
from pathlib import Path
from datetime import datetime,timezone,timedelta
from types import SimpleNamespace
from unittest.mock import patch
from localcamhub_app.server import camera_archive
from localcamhub_app.plates import plate_backfill
import test_plate_backfill as replay_fixtures

class QueueTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp=tempfile.TemporaryDirectory();self.base=Path(self.temp.name)
        self.archive=camera_archive.Archive(self.base,lambda:{})
        self.archive.save({'directory':str(self.base/'archive'),'max_gb':1})
        self.root=Path(self.archive.config['directory']);self.queues=[]
    async def asyncTearDown(self):
        for queue in self.queues:await queue.finish(cancel=True)
        self.archive.close();self.temp.cleanup()
    def file(self,char):
        ident=char*64;relative='first/20261024/'+ident+'.mp4';path=self.archive.owned_path(self.root,relative)
        path.parent.mkdir(parents=True,exist_ok=True);path.write_bytes(b'12345678')
        with self.archive.database() as db:db.execute('INSERT INTO files VALUES (?,?,?,?,?,?,0)',(ident,'first','2026-10-24T00:00:00Z','2026-10-24T00:01:00Z',relative,8))
        return ident,path
    def queue(self,process,failed=lambda error:None):
        queue=plate_backfill.PostprocessQueue(self.archive,process,lambda:False,failed)
        self.queues.append(queue);return queue
    async def test_ack_is_start_not_enqueue_and_two_pins_survive_quota(self):
        old=self.file('0');first=self.file('a');second=self.file('b');gate=asyncio.Event();calls=[]
        async def process(ident,*args):calls.append(ident);await gate.wait()
        queue=self.queue(process)
        self.assertTrue(await queue.submit(first[0],'first',{},first[1],self.archive.acquire_read_lease(first[0])))
        pending=asyncio.create_task(queue.submit(second[0],'first',{},second[1],self.archive.acquire_read_lease(second[0])))
        await asyncio.sleep(.02)
        self.assertFalse(pending.done());self.assertEqual(calls,[first[0]])
        self.assertEqual(len(self.archive.read_leases),2)
        with self.archive.database() as db:self.archive.make_room(db,self.root,16)
        self.assertFalse(old[1].exists());self.assertTrue(first[1].exists() and second[1].exists())
        with self.archive.database() as db:
            with self.assertRaises(camera_archive.ArchiveError):self.archive.make_room(db,self.root,7)
        gate.set();self.assertTrue(await pending);await queue.finish()
        self.assertEqual(calls,[first[0],second[0]]);self.assertEqual(self.archive.read_leases,{})
    async def test_fatal_consumer_releases_active_and_pending_and_unblocks_submit(self):
        first=self.file('a');second=self.file('b');gate=asyncio.Event();errors=[]
        class Fatal(BaseException):pass
        async def process(*args):await gate.wait();raise Fatal()
        queue=self.queue(process,lambda error:errors.append(type(error).__name__))
        await queue.submit(first[0],'first',{},first[1],self.archive.acquire_read_lease(first[0]))
        pending=asyncio.create_task(queue.submit(second[0],'first',{},second[1],self.archive.acquire_read_lease(second[0])))
        await asyncio.sleep(.01);gate.set()
        self.assertFalse(await asyncio.wait_for(pending,1));await queue.finish()
        self.assertEqual(errors,['Fatal']);self.assertEqual(self.archive.read_leases,{})
    async def test_cancel_pending_submit_does_not_release_active_reader(self):
        first=self.file('a');second=self.file('b');gate=asyncio.Event()
        async def process(*args):await gate.wait()
        queue=self.queue(process)
        first_lease=self.archive.acquire_read_lease(first[0])
        await queue.submit(first[0],'first',{},first[1],first_lease)
        pending=asyncio.create_task(queue.submit(second[0],'first',{},second[1],self.archive.acquire_read_lease(second[0])))
        await asyncio.sleep(.01);pending.cancel()
        with self.assertRaises(asyncio.CancelledError):await pending
        self.assertIn(first_lease,self.archive.read_leases)
        gate.set();await queue.finish();self.assertEqual(self.archive.read_leases,{})
    async def test_failed_handoff_is_idempotent_and_default_callback_still_blocks(self):
        ident,path=self.file('a')
        def failed(*args):raise ValueError('fixture handoff')
        with self.assertRaises(ValueError):self.archive.notify_file(failed,ident,'first',{},path,True)
        self.assertEqual(self.archive.read_leases,{});self.assertNotIn(ident,self.archive.readers)
        calls=[]
        self.archive.notify_file(lambda *args:calls.append(len(args)),ident,'first',{},path)
        self.assertEqual(calls,[4]);self.assertNotIn(ident,self.archive.readers)
    async def test_destination_change_is_rejected_while_only_postprocess_lease_remains(self):
        ident,path=self.file('a');lease=self.archive.acquire_read_lease(ident)
        self.assertFalse(self.archive.state['running']);self.assertFalse(self.archive.reservations)
        with self.assertRaises(camera_archive.ArchiveError):self.archive.save({'directory':str(self.base/'other')})
        self.archive.release_read_lease(lease)
        self.archive.save({'directory':str(self.base/'other')})
        self.assertEqual(self.archive.config['directory'],str(self.base/'other'))

class ReplayIntegration(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.fixture=replay_fixtures.Replay('test_serial_recovery_respects_selected_cameras_and_keeps_scheduling_disabled')
        await self.fixture.asyncSetUp();self.replay=self.fixture.replay
    async def asyncTearDown(self):await self.fixture.asyncTearDown()
    async def test_complete_waits_for_last_ocr_not_only_transfer(self):
        began=asyncio.Event();release=asyncio.Event();original=self.replay.decode
        async def decode(path):
            began.set();await release.wait()
            async for item in original(path):yield item
        self.replay.decode=decode;self.replay.start(7)
        task=asyncio.create_task(self.replay.execute())
        await asyncio.wait_for(began.wait(),1);await asyncio.sleep(.03)
        self.assertEqual(self.replay.state['phase'],'running');self.assertEqual(self.replay.state['files'],0)
        self.assertFalse(task.done());self.assertLessEqual(len(self.fixture.archive.read_leases),2)
        release.set();await asyncio.wait_for(task,2)
        self.assertEqual(self.replay.state['phase'],'completed');self.assertEqual(self.replay.state['files'],2)
        with self.fixture.recognition.database() as db:self.assertEqual(db.execute('SELECT COUNT(*) FROM plate_replay_pending').fetchone()[0],0)
    async def test_cancel_execute_with_full_queue_releases_pins_and_preserves_pending(self):
        began=asyncio.Event()
        async def blocked(*args):began.set();await asyncio.Event().wait()
        self.replay.process_file=blocked;self.replay.start(7)
        task=asyncio.create_task(self.replay.execute());await asyncio.wait_for(began.wait(),1)
        for _ in range(50):
            if len(self.fixture.archive.read_leases)==2:break
            await asyncio.sleep(.01)
        self.assertEqual(len(self.fixture.archive.read_leases),2)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):await asyncio.wait_for(task,2)
        self.assertEqual(self.fixture.archive.read_leases,{})
        self.assertEqual(self.replay.state['phase'],'interrupted')
        with self.fixture.recognition.database() as db:
            self.assertEqual(db.execute('SELECT COUNT(*) FROM plate_replay_files').fetchone()[0],0)
            self.assertEqual(db.execute('SELECT COUNT(*) FROM plate_replay_pending').fetchone()[0],2)
    async def test_restart_restores_pin_before_rotation_and_completes_pending(self):
        self.replay.start(7);ident='a'*64;event=dict(self.fixture.event);relative='first/'+datetime.fromisoformat(event['start']).strftime('%Y%m%d')+'/'+ident+'.mp4'
        path=self.fixture.archive.owned_path(Path(self.fixture.archive.config['directory']),relative);path.parent.mkdir(parents=True);path.write_bytes(b'fixture-video')
        with self.fixture.archive.database() as db:db.execute('INSERT INTO files VALUES (?,?,?,?,?,?,0)',(ident,'first',event['start'],event['end'],relative,13))
        with self.fixture.recognition.database() as db:db.execute('INSERT INTO plate_replay_pending VALUES (?,?,?,?)',(self.replay.state['id'],ident,'first','1'))
        self.replay.state['phase']='interrupted';self.replay.publish(True)
        restored=plate_backfill.Backfill(self.fixture.recognition)
        try:
            self.assertEqual(len(restored.resume_pending),1)
            with self.fixture.archive.database() as db:
                with self.assertRaises(camera_archive.ArchiveError):self.fixture.archive.make_room(db,Path(self.fixture.archive.config['directory']),0)
            restored.decode=self.replay.decode
            async def worker():
                await self.replay.worker();restored.process=self.replay.process
            restored.worker=worker
            restored.postprocess=plate_backfill.PostprocessQueue(self.fixture.archive,restored.process_file,lambda:False,restored.pipeline_failed)
            self.assertTrue(await restored.enqueue_file(*restored.resume_pending[0]));await restored.postprocess.finish()
            self.assertEqual(self.fixture.archive.read_leases,{})
            with self.fixture.recognition.database() as db:
                self.assertTrue(db.execute('SELECT 1 FROM plate_replay_files WHERE id=?',(ident,)).fetchone())
                self.assertFalse(db.execute('SELECT 1 FROM plate_replay_pending WHERE id=?',(ident,)).fetchone())
        finally:restored.job.close()
    async def test_failed_analysis_has_no_checkpoint_and_remains_pending(self):
        async def bad(path):raise ValueError('fixture decode failure');yield
        self.replay.decode=bad;self.replay.start(7);await asyncio.wait_for(self.replay.execute(),2)
        self.assertEqual(self.replay.state['phase'],'completed_with_errors')
        with self.fixture.recognition.database() as db:
            self.assertEqual(db.execute('SELECT COUNT(*) FROM plate_replay_files').fetchone()[0],0)
            self.assertGreater(db.execute('SELECT COUNT(*) FROM plate_replay_pending').fetchone()[0],0)
        self.assertEqual(self.fixture.archive.read_leases,{})
    async def test_same_process_retry_reloads_pending_even_when_sd_listing_returns_nothing(self):
        decode=self.replay.decode
        async def bad(path):raise ValueError('fixture decode failure');yield
        self.replay.decode=bad;self.replay.start(7);await self.replay.execute()
        self.assertEqual(self.replay.state['phase'],'completed_with_errors')
        with self.fixture.recognition.database() as db:pending=db.execute('SELECT id FROM plate_replay_pending').fetchall()
        self.assertTrue(pending)
        self.replay.retry_failed(self.replay.state['id']);self.replay.decode=decode
        with patch.object(self.fixture.archive.provider.Device,'list_events',return_value=[]):await self.replay.execute()
        with self.fixture.recognition.database() as db:
            self.assertEqual(db.execute('SELECT COUNT(*) FROM plate_replay_pending').fetchone()[0],0)
            for ident, in pending:self.assertTrue(db.execute('SELECT 1 FROM plate_replay_files WHERE id=?',(ident,)).fetchone())
        self.assertEqual(self.fixture.archive.read_leases,{})
    async def test_pending_restore_is_reentrant_and_directory_hash_validated_before_pin(self):
        self.replay.start(7);ident='a'*64;event=self.fixture.event
        relative='first/'+datetime.fromisoformat(event['start']).strftime('%Y%m%d')+'/'+ident+'.mp4'
        path=self.fixture.archive.owned_path(Path(self.fixture.archive.config['directory']),relative);path.parent.mkdir(parents=True);path.write_bytes(b'fixture-video')
        with self.fixture.archive.database() as db:db.execute('INSERT INTO files VALUES (?,?,?,?,?,?,0)',(ident,'first',event['start'],event['end'],relative,13))
        with self.fixture.recognition.database() as db:db.execute('INSERT INTO plate_replay_pending VALUES (?,?,?,?)',(self.replay.state['id'],ident,'first','1'))
        self.replay.restore_pending();self.replay.restore_pending()
        self.assertEqual(len(self.fixture.archive.read_leases),1);self.assertEqual(len(self.replay.resume_pending),1)
        self.replay.cancel()
        self.assertEqual(self.fixture.archive.read_leases,{})
        self.replay.state['phase']='queued';self.replay.cancelled=False;self.replay.restore_pending()
        self.assertEqual(len(self.fixture.archive.read_leases),1)
        original=self.fixture.archive.config['directory'];self.fixture.archive.config['directory']=str(self.fixture.base/'other')
        try:
            with self.assertRaises(ValueError):self.replay.restore_pending()
            self.assertEqual(self.fixture.archive.read_leases,{})
        finally:self.fixture.archive.config['directory']=original
    async def test_explicit_new_job_supersedes_old_pending_metadata_only(self):
        self.replay.start(7);old_id=self.replay.state['id']
        with self.fixture.recognition.database() as db:db.execute('INSERT INTO plate_replay_pending VALUES (?,?,?,?)',(old_id,'a'*64,'first','1'))
        self.replay.state['phase']='completed_with_errors';self.replay.start(7)
        self.assertNotEqual(self.replay.state['id'],old_id)
        with self.fixture.recognition.database() as db:self.assertEqual(db.execute('SELECT COUNT(*) FROM plate_replay_pending').fetchone()[0],0)
    async def test_old_worker_and_strict_capabilities_handshake(self):
        for caps,expected in ((None,{}),({'_historical_detail':1,'_debug_metrics':'true'},{}),({'_historical_detail':True,'_debug_metrics':True},{'_historical_detail':True,'_debug_metrics':True})):
            ready={'ready':True}
            if caps is not None:ready['capabilities']=caps
            class Output:
                async def readline(self):return json.dumps(ready).encode()+b'\n'
            process=SimpleNamespace(pid=999999,returncode=None,stdout=Output())
            self.replay.process=None
            with patch.object(plate_backfill.asyncio,'create_subprocess_exec',return_value=process),patch.object(self.replay.job,'assign'):
                await plate_backfill.Backfill.worker(self.replay)
            self.assertEqual(self.replay.worker_capabilities,expected)
        self.replay.process=None
    async def test_supported_worker_flags_and_sanitized_metrics_without_private_values(self):
        captured=[];original=self.replay.worker
        async def worker():
            await original()
            self.replay.process.stdin.write=lambda raw:captured.append(json.loads(raw))
        self.replay.worker=worker
        self.replay.worker_capabilities={'_historical_detail':True,'_debug_metrics':True};self.replay.start(7)
        await self.replay.process_file('a'*64,'first',self.fixture.event,Path('unused'))
        self.assertTrue(captured);self.assertTrue(captured[0]['_historical_detail']);self.assertTrue(captured[0]['_debug_metrics'])
        self.replay.worker_metrics({'plate':'PRIVATE-FIXTURE','password':'fixture-secret','detector_calls':5,'ocr_calls':True,'detector':{'count':1,'minimum':.8,'maximum':.8,'sum':.8,'below_0_8':0},'ocr':{'count':1,'minimum':float('nan'),'maximum':1,'sum':1,'below_0_8':0}})
        data=json.dumps(self.replay.state['performance'])
        self.assertNotIn('PRIVATE-FIXTURE',data);self.assertNotIn('fixture-secret',data)
        self.assertEqual(self.replay.state['performance']['worker']['detector_calls'],5)
        self.assertNotIn('ocr_calls',self.replay.state['performance']['worker']);self.assertNotIn('ocr',self.replay.state['performance']['worker'])
    async def test_constructor_directory_change_suspends_job_without_aborting_service(self):
        self.replay.start(7);self.replay.state['phase']='completed_with_errors';self.replay.publish(True)
        self.fixture.archive.save({'directory':str(self.fixture.base/'other')})
        restored=plate_backfill.Backfill(self.fixture.recognition)
        try:
            self.assertEqual(restored.state['phase'],'error');self.assertTrue(restored.pending_unavailable)
            self.assertEqual(self.fixture.archive.read_leases,{})
        finally:restored.job.close()
    async def test_constructor_bad_pending_or_database_error_suspends_only_job(self):
        self.replay.start(7)
        with self.fixture.recognition.database() as db:
            for char in ('a','b','c'):db.execute('INSERT INTO plate_replay_pending VALUES (?,?,?,?)',(self.replay.state['id'],char*64,'first','1'))
        restored=plate_backfill.Backfill(self.fixture.recognition)
        try:self.assertEqual(restored.state['phase'],'error');self.assertEqual(self.fixture.archive.read_leases,{})
        finally:restored.job.close()
        with patch.object(self.fixture.recognition,'database',side_effect=sqlite3.OperationalError('fixture database unavailable')):
            restored=plate_backfill.Backfill(self.fixture.recognition)
        try:self.assertEqual(restored.state['phase'],'error');self.assertEqual(self.fixture.archive.read_leases,{})
        finally:restored.job.close()
    async def test_restored_failures_do_not_clear_cancel_or_download_third_file(self):
        self.replay.start(7);event=self.fixture.event
        for char in ('a','b'):
            ident=char*64;relative='first/'+datetime.fromisoformat(event['start']).strftime('%Y%m%d')+'/'+ident+'.mp4'
            path=self.fixture.archive.owned_path(Path(self.fixture.archive.config['directory']),relative);path.parent.mkdir(parents=True,exist_ok=True);path.write_bytes(b'fixture-video')
            with self.fixture.archive.database() as db:db.execute('INSERT INTO files VALUES (?,?,?,?,?,?,0)',(ident,'first',event['start'],event['end'],relative,13))
            with self.fixture.recognition.database() as db:db.execute('INSERT INTO plate_replay_pending VALUES (?,?,?,?)',(self.replay.state['id'],ident,'first','1'))
        async def bad(path):raise ValueError('fixture restored decode failure');yield
        self.replay.decode=bad;await asyncio.wait_for(self.replay.execute(),2)
        self.assertEqual(self.fixture.downloads,[]);self.assertTrue(self.fixture.archive.cancel.is_set())
        with self.fixture.recognition.database() as db:self.assertEqual(db.execute('SELECT COUNT(*) FROM plate_replay_pending').fetchone()[0],2)
        self.replay.restore_pending();self.assertEqual(len(self.replay.resume_pending),2)
        self.replay.cancel();self.assertEqual(self.fixture.archive.read_leases,{})

class BoundaryTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.fixture=replay_fixtures.Replay('test_historical_readings_use_source_time_and_do_not_suppress_live_readings');await self.fixture.asyncSetUp()
        self.replay=self.fixture.replay;self.replay.start(7);self.anchor=datetime.now(timezone.utc).replace(microsecond=0)-timedelta(hours=1)
        async def decode(path):yield 0,b'\xff\xd8fixture\xff\xd9'
        self.replay.decode=decode
    async def asyncTearDown(self):await self.fixture.asyncTearDown()
    async def clip(self,char,seconds,camera='first',lens='1'):
        stamp=self.anchor+timedelta(seconds=seconds)
        await self.replay.process_file(char if len(char)==64 else char*64,camera,{'start':stamp.isoformat(),'end':(stamp+timedelta(seconds=1)).isoformat(),'lens':lens},Path('unused'))
    def count(self):
        with self.fixture.recognition.database() as db:return db.execute('SELECT COUNT(*) FROM plates').fetchone()[0]
    async def test_two_contiguous_clips_confirm_with_current_clip_provenance(self):
        await self.clip('a',0);await self.clip('b',1)
        self.assertEqual(self.count(),1)
        source=hashlib.sha256(('b'*64+'cam-ip-first-1'+'AB123CD'+str(int((self.anchor+timedelta(seconds=1)).timestamp())//60)).encode()).hexdigest()
        with self.fixture.recognition.database() as db:self.assertTrue(db.execute('SELECT 1 FROM plate_sources WHERE source=?',(source,)).fetchone())
    async def test_camera_lens_gap_nonmonotonic_and_job_changes_reset_votes(self):
        for mode in ('camera','lens','gap','backwards','job'):
            self.replay.reset_history();before=self.count()
            first=hashlib.sha256((mode+'a').encode()).hexdigest();second=hashlib.sha256((mode+'b').encode()).hexdigest()
            await self.clip(first,30)
            if mode=='camera':await self.clip(second,31,camera='second')
            elif mode=='lens':
                self.replay.state['channels'].append('cam-ip-first-2');self.fixture.recognition.config['cameras']['cam-ip-first-2']={'enabled':True,'roi':[0,0,1,1]}
                await self.clip(second,31,lens='2')
            elif mode=='gap':await self.clip(second,45)
            elif mode=='backwards':await self.clip(second,29)
            else:self.replay.reset_history();await self.clip(second,31)
            self.assertEqual(self.count(),before,mode)
    async def test_overlap_timestamp_is_not_a_second_independent_vote(self):
        await self.clip('a',0);await self.clip('b',0);self.assertEqual(self.count(),0)
        await self.clip('c',1);self.assertEqual(self.count(),1)
    async def test_two_confirmed_adjacent_clips_do_not_duplicate_within_sixty_seconds(self):
        async def decode(path):yield 0,b'\xff\xd8fixture\xff\xd9';yield 1,b'\xff\xd8fixture\xff\xd9'
        self.replay.decode=decode
        await self.clip('a',0);await self.clip('b',2);self.assertEqual(self.count(),1)
    async def test_missing_ocr_is_not_a_vote_and_old_observation_expires(self):
        await self.clip('a',0)
        async def worker():
            await self.fixture.replay.worker_original()
            async def readline():return b'{"items":[]}\n'
            self.replay.process.stdout.readline=readline
        self.replay.worker_original=self.replay.worker;self.replay.worker=worker
        await self.clip('b',1);self.assertEqual(self.count(),0)
        self.replay.worker=self.replay.worker_original
        await self.clip('c',16);self.assertEqual(self.count(),0)
    async def test_native_token_lens_uses_relative_token_not_absolute_channel(self):
        self.assertEqual(self.replay.event_lens({'token':'NativeRecording_2','channel':34}),'2')
        self.assertEqual(self.replay.event_lens({'lens':'1','token':'NativeRecording_2','channel':34}),'1')
