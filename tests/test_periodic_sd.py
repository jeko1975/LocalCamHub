# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Periodic SD regressions: synthetic providers/media, no SDK/camera/network."""
import asyncio,base64,hashlib,io,json,sqlite3,tempfile,threading,unittest
from contextlib import closing
from datetime import datetime,timedelta,timezone
from pathlib import Path
from types import SimpleNamespace
from PIL import Image
from localcamhub_app.server import camera_archive as archive
from localcamhub_app.plates import plate_live_postprocess as post
from localcamhub_app.plates import plate_recognition
from localcamhub_app.plates import plate_secondpass
from localcamhub_app.plates.plate_replay_permit import HistoricalPermit
from test_plate_live_postprocess import Engine

ROW=dict(label='Synthetic',enabled=True,host='192.168.50.55',username='synthetic',password='synthetic-only',paths='/one',provider='hikvision',port='554')
NAME='cam-ip-fixture-1'

def event(n=1):
    end=datetime.now(timezone.utc).replace(microsecond=0)-timedelta(minutes=10-n)
    return dict(id='synthetic-event-'+str(n),start=end.__sub__(timedelta(seconds=3)).isoformat(),end=end.isoformat())

class PeriodicStorage(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.base=Path(self.tmp.name);self.rows={'fixture':dict(ROW),'other':dict(ROW,label='Other')};self.downloaded=[];self.scans=[];owner=self
        class Device:
            def __init__(self,row):self.row=row
            def discover(self):return self
            def list_events(self,start,end):owner.scans.append(self.row['label']);return [event(1),event(2)]
        def download(row,e,target,binary,budget,**kwargs):
            owner.downloaded.append((row['label'],e['id']));target.write_bytes(b'synthetic-media');return target.stat().st_size
        self.provider=SimpleNamespace(Device=Device,download=download)
        self.a=archive.Archive(self.base,lambda:self.rows,self.provider)
    def tearDown(self):self.a.close();self.tmp.cleanup()
    def enable(self,**config):return self.a.save(dict(enabled=True,directory=str(self.base/'media'),sd_cameras=['fixture'],**config))
    def test_new_defaults_seven_disabled_no_selection_and_legacy_INI(self):
        self.assertFalse(self.a.config['enabled']);self.assertEqual(self.a.config['initial_days'],7);self.assertEqual(self.a.config['sd_cameras'],[])
        self.a.config_path.write_text('[archive]\ninitial_days=3\n',encoding='utf-8-sig');c=self.a.load();self.assertEqual(c['initial_days'],3);self.assertIsNone(c['sd_cameras'])
        self.a.config_path.write_text('[archive]\n',encoding='utf-8-sig');self.assertEqual(self.a.load()['initial_days'],7)
    def test_empty_enabled_rejected_null_legacy_and_roundtrip(self):
        with self.assertRaisesRegex(archive.ArchiveError,'almeno una'):archive.normalize(dict(enabled=True,sd_cameras=[],directory=str(self.base)))
        self.a.save(dict(enabled=False,sd_cameras=None));self.assertIsNone(self.a.load()['sd_cameras'])
        self.a.save(dict(sd_cameras=[]));self.assertEqual(self.a.load()['sd_cameras'],[])
        with self.assertRaises(archive.ArchiveError):self.a.save(dict(sd_cameras=['unavailable']))
    def test_late_device_cutoff_fixed_across_restart_and_days_change(self):
        self.enable();now=datetime.now(timezone.utc).replace(microsecond=0)
        with self.a.database() as db:
            db.execute('INSERT OR REPLACE INTO meta VALUES (?,?)',('initial_cutoff',(now-timedelta(days=90)).isoformat()))
            first=self.a.ordinary_start(db,'fixture',now);self.assertEqual(first,now-timedelta(days=7))
        self.a.save(dict(initial_days=2))
        with self.a.database() as db:self.assertEqual(self.a.ordinary_start(db,'fixture',now+timedelta(days=30)),first)
        restored=archive.Archive(self.base,lambda:self.rows,self.provider)
        with restored.database() as db:self.assertEqual(restored.ordinary_start(db,'fixture',now+timedelta(days=60)),first)
        restored.close()
    def test_existing_cursor_never_rewinds_from_new_days(self):
        self.enable();now=datetime.now(timezone.utc).replace(microsecond=0);cursor=now-timedelta(hours=1)
        with self.a.database() as db:
            db.execute('INSERT INTO meta VALUES (?,?)',('cursor:fixture',cursor.isoformat()));db.commit()
            self.assertEqual(self.a.ordinary_start(db,'fixture',now),cursor-timedelta(minutes=10))
        self.a.save(dict(initial_days=365))
        with self.a.database() as db:self.assertEqual(db.execute('SELECT value FROM meta WHERE key=?',('cursor:fixture',)).fetchone()[0],cursor.isoformat())
    def test_selected_only_new_callback_and_tombstone_no_redownload(self):
        self.enable();seen=[]
        def callback(ident,camera,e,path,lease):seen.append(ident);self.a.release_read_lease(lease);return True
        self.a.cycle('one',new_files_only=True,on_file=callback,deferred_on_file=True)
        self.assertEqual(len(self.downloaded),2);self.assertEqual(set(x[0] for x in self.downloaded),{'Synthetic'});self.assertEqual(len(seen),2);self.assertEqual(self.a.read_leases,{})
        with self.a.database() as db:
            self.assertEqual(db.execute('SELECT COUNT(*) FROM periodic_sd_files').fetchone()[0],2)
            self.a.make_room(db,self.base/'media',0)
        self.a.cycle('two',new_files_only=True,on_file=callback,deferred_on_file=True)
        self.assertEqual(len(self.downloaded),2);self.assertEqual(len(seen),2)
    def test_dynamic_deselection_stops_remaining_events_without_reset_history(self):
        self.enable();download=self.provider.download
        def change(*args,**kw):
            value=download(*args,**kw);self.a.save(dict(sd_cameras=['other']));return value
        self.provider.download=change;self.a.cycle('selected')
        self.assertEqual(len(self.downloaded),1)
        with self.a.database() as db:self.assertIsNone(db.execute('SELECT value FROM meta WHERE key=?',('cursor:fixture',)).fetchone())
        self.a.state.update(running=True,slot='plate-replay:synthetic');self.a.cancel.clear();self.a.save(dict(enabled=False));self.assertFalse(self.a.cancel.is_set())
    def test_clip_failing_in_three_cycles_is_abandoned_and_cursor_moves_on(self):
        self.enable();download=self.provider.download
        def flaky(row,e,target,binary,budget,**kwargs):
            if e['id']=='synthetic-event-1':raise archive.sd.RetryableRecordingError('Filmato SD incompleto: riprovare.')
            return download(row,e,target,binary,budget,**kwargs)
        self.provider.download=flaky
        def cursor():
            with self.a.database() as db:return db.execute('SELECT value FROM meta WHERE key=?',('cursor:fixture',)).fetchone()
        with self.assertLogs(archive.LOG.name,level='WARNING') as logs:
            for n in (1,2):
                self.a.cycle('cycle-'+str(n),new_files_only=True)
                # The other clips of the window still download, but the first two failures hold
                # the cursor, so the following days are never searched.
                self.assertIsNone(cursor());self.assertEqual(self.downloaded,[('Synthetic','synthetic-event-2')])
            self.a.cycle('cycle-3',new_files_only=True)
        self.assertIsNotNone(cursor());self.assertEqual(self.downloaded,[('Synthetic','synthetic-event-2')])
        # The synthetic device returns the same clip in every daily window: once the clip is
        # abandoned, each window logs it again, but it is never retried.
        self.assertTrue(any('archive_download_abandoned' in line and 'attempts=3' in line for line in logs.output))
        with self.a.database() as db:
            self.assertEqual(db.execute("SELECT value FROM meta WHERE key LIKE 'sd_failures:%'").fetchone()[0],'3|cycle-3')
        self.a.cycle('cycle-4',new_files_only=True)
        self.assertEqual(self.downloaded,[('Synthetic','synthetic-event-2')])
    def test_old_cursor_jumps_to_the_backlog_limit(self):
        # 30/11/2026: cursors stuck weeks behind downloaded only clips already outside the
        # plate retention. The periodic cycle now never searches before the limit.
        self.enable();now=datetime.now(timezone.utc).replace(microsecond=0);starts=[];owner=self
        class Device:
            def __init__(self,row):self.row=row
            def discover(self):return self
            def list_events(self,start,end):starts.append(start);owner.scans.append(self.row['label']);return [event(1),event(2)]
        self.provider.Device=Device
        with self.a.database() as db:
            db.execute('INSERT OR REPLACE INTO meta VALUES (?,?)',('initial_cutoff:fixture',(now-timedelta(days=60)).isoformat()))
            db.execute('INSERT OR REPLACE INTO meta VALUES (?,?)',('cursor:fixture',(now-timedelta(days=40)).isoformat()));db.commit()
        with self.assertLogs(archive.LOG.name,level='WARNING') as logs:self.a.cycle('backlog',new_files_only=True)
        self.assertTrue(any('archive_backlog_skipped' in line for line in logs.output))
        limit=now-timedelta(days=archive.PERIODIC_MAX_BACKLOG_DAYS)
        self.assertGreaterEqual(min(starts),limit-timedelta(minutes=5));self.assertLess(min(starts),limit+timedelta(minutes=5))
        # Fourteen daily windows, not forty.
        self.assertLessEqual(len(starts),archive.PERIODIC_MAX_BACKLOG_DAYS+1)
    def test_recent_days_first_alternating_cameras_and_cursor_on_the_done_prefix(self):
        # 01/12/2026: the newest daily window of every camera comes before the backlog.
        self.a.save(dict(enabled=True,directory=str(self.base/'media'),sd_cameras=['fixture','other']));now=datetime.now(timezone.utc).replace(microsecond=0);scans=[]
        class Device:
            def __init__(self,row):self.row=row
            def discover(self):return self
            def list_events(self,start,end):scans.append((self.row['label'],start,end));return [event(1),event(2)]
        self.provider.Device=Device
        with self.a.database() as db:
            for name in ('fixture','other'):
                db.execute('INSERT OR REPLACE INTO meta VALUES (?,?)',('initial_cutoff:'+name,(now-timedelta(days=30)).isoformat()))
                db.execute('INSERT OR REPLACE INTO meta VALUES (?,?)',('cursor:'+name,(now-timedelta(days=3)).isoformat()))
            db.commit()
        download=self.provider.download;calls=[]
        def oldest_fails(row,e,target,binary,budget,**kwargs):
            calls.append(row['label'])
            # The first download of each camera (its newest window) works; the next ones fail.
            if calls.count(row['label'])>1:raise archive.sd.RetryableRecordingError('Filmato SD incompleto: riprovare.')
            return download(row,e,target,binary,budget,**kwargs)
        self.provider.download=oldest_fails
        self.a.cycle('recent',new_files_only=True)
        self.assertEqual([s[0] for s in scans[:2]],['Synthetic','Other'])
        ends=[s[2] for s in scans if s[0]=='Synthetic']
        self.assertEqual(ends,sorted(ends,reverse=True))
        self.assertGreater(ends[0],now-timedelta(minutes=5))
        # Only the newest window succeeded: the cursor does not jump over the failed older days.
        with self.a.database() as db:
            self.assertEqual(db.execute("SELECT value FROM meta WHERE key='cursor:fixture'").fetchone()[0],(now-timedelta(days=3)).isoformat())
            self.assertEqual(db.execute("SELECT value FROM meta WHERE key='cycle_done'").fetchone()[0],'recent')
    def test_interrupted_cycle_resumes_once_at_start(self):
        self.enable(times=['09:00','17:00'],weekdays=list(range(7)))
        now=datetime(2026,12,1,10,30)
        with self.a.database() as db:
            self.assertIsNone(self.a.resume_slot(now))  # never worked: no catch-up on first activation
            db.execute("INSERT INTO meta VALUES ('cursor:fixture','2026-12-01T08:00:00Z')");db.commit()
        self.assertEqual(self.a.resume_slot(now),'2026-12-01T09:00')
        self.assertEqual(self.a.resume_slot(datetime(2026,12,1,8,0)),'2026-11-30T17:00')
        with self.a.database() as db:db.execute("INSERT OR REPLACE INTO meta VALUES ('cycle_done','2026-12-01T09:00')");db.commit()
        self.assertIsNone(self.a.resume_slot(now))
    def test_lens_metadata_required_on_dual_and_single_only_fallback(self):
        self.assertEqual(self.a.periodic_lens('fixture',event()),'1')
        self.rows['fixture']['paths']='/one,/two'
        self.assertIsNone(self.a.periodic_lens('fixture',event()))
        self.assertEqual(self.a.periodic_lens('fixture',{**event(),'lens':2}),'2')
        self.assertEqual(self.a.periodic_lens('fixture',{**event(),'token':'NativeRecording_1'}),'1')
        self.assertIsNone(self.a.periodic_lens('fixture',{**event(),'channel':3}))

class RecognitionFixture:
    def __init__(self,base,a,rows):
        self.base=base;self.archive=a;self.rows=rows;self.db=base/'plates.sqlite3';self.backfill=SimpleNamespace(ocr_permit=HistoricalPermit());self.config_revision=0;self.config_lock=threading.RLock();self.calls=[];self.metrics={}
        self.config=dict(cameras={NAME:dict(enabled=True,postprocess_motion=True,roi=[0,0,1,1])},interval=1,confidence=.8,confirmations=2,retention_days=14)
    def retention_cutoff(self):return datetime.now(timezone.utc)-timedelta(days=14)
    def sd_postprocess_channels(self):return (NAME,) if self.config['cameras'][NAME]['enabled'] and self.archive.sd_selected('fixture') else ()
    def record(self,*args):self.calls.append(args)

class PeriodicConsumer(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.base=Path(self.tmp.name);self.rows={'fixture':dict(ROW)}
        self.a=archive.Archive(self.base,lambda:self.rows);self.a.save(dict(enabled=True,sd_cameras=['fixture'],directory=str(self.base/'media')))
        self.r=RecognitionFixture(self.base,self.a,lambda:self.rows);self.s=post.LivePostprocess(self.r);self.s.engine_factory=Engine
        Engine.starts=Engine.closed=0;Engine.fail=Engine.incomplete=False;Engine.pause=Engine.resume=Engine.revoke=None;Engine.items=[]
    async def asyncTearDown(self):await self.s.close();self.a.close();self.tmp.cleanup()
    def file(self,n=1,live=False):
        ident=f'{n:064x}';e=event();rel='fixture/'+datetime.now(timezone.utc).strftime('%Y%m%d')+'/'+ident+'.mp4';path=self.a.owned_path(self.base/'media',rel);path.parent.mkdir(parents=True,exist_ok=True);path.write_bytes(b'synthetic')
        with self.a.database() as db:
            db.execute('INSERT INTO files VALUES (?,?,?,?,?,?,0)',(ident,'fixture',e['start'],e['end'],rel,path.stat().st_size))
            db.execute('INSERT INTO '+('live_files VALUES (?, ?, ?)' if live else 'periodic_sd_files VALUES (?,?)'),(ident,'1','mp4') if live else (ident,'1'))
        return ident,e,path
    async def submit(self,n=1):
        ident,e,path=self.file(n);self.assertTrue(await self.s.admit_sd(ident,'fixture',e));lease=self.a.acquire_read_lease(ident);self.assertTrue(self.s.submit_sd(ident,'fixture',e,path,lease));return ident
    def count(self,table):
        with closing(sqlite3.connect(self.r.db)) as db:return db.execute('SELECT COUNT(*) FROM '+table).fetchone()[0]
    async def test_new_SD_uses_separate_journal_done_and_preserves_full_frame_argument(self):
        await self.submit();item=self.s.queue.get_nowait()
        try:await self.s.process(item)
        finally:self.s.release(item);self.s.queue.task_done()
        self.assertEqual(self.count('plate_sd_ocr_done'),1);self.assertEqual(self.count('plate_live_ocr_done'),0);self.assertEqual(self.count('plate_sd_ocr_queue'),0)
        self.assertTrue(self.r.calls[0][3]['sd_postprocess']);self.assertNotIn('live_postprocess',self.r.calls[0][3]);self.assertEqual(self.r.calls[0][4],b'fake-jpeg')
        with self.a.database() as db:self.assertEqual(db.execute('SELECT COUNT(*) FROM replay_failures').fetchone()[0],0)
    async def test_restore_only_pending_with_fresh_signature_and_no_archive_scan(self):
        ident=await self.submit();item=self.s.queue.get_nowait();self.s.queue.task_done();self.s.release(item);await self.s.close()
        self.file(2);self.s=post.LivePostprocess(self.r);self.assertEqual(self.s.queue.qsize(),1);self.assertEqual(len(self.a.read_leases),1)
        await self.s.close();self.r.config['cameras'][NAME]['roi']=[.2,0,1,1];self.s=post.LivePostprocess(self.r);self.assertEqual(self.s.queue.qsize(),0);self.assertEqual(self.a.read_leases,{})
    async def test_admission_is_shared_bounded_and_wait_holds_no_lease(self):
        for n in range(1,9):
            ident,e,path=self.file(n,True);self.assertTrue(self.s.submit(NAME,ident,self.a.acquire_read_lease(ident)))
        ident,e,path=self.file(9);waiting=asyncio.create_task(self.s.admit_sd(ident,'fixture',e));await asyncio.sleep(.02);self.assertFalse(waiting.done());self.assertEqual(len(self.a.read_leases),8)
        first=self.s.queue.get_nowait();self.s.queue.task_done();self.s.release(first);self.assertTrue(await asyncio.wait_for(waiting,1));self.assertEqual(self.s.queue.qsize()+len(self.s.sd_admissions),8)
        other,_,_=self.file(10,True);self.assertFalse(self.s.submit(NAME,other,self.a.acquire_read_lease(other)));self.s.abandon_sd(ident)
    async def test_stop_unblocks_admission_and_releases_all_pins(self):
        for n in range(1,9):await self.submit(n)
        ident,e,path=self.file(9);waiting=asyncio.create_task(self.s.admit_sd(ident,'fixture',e));await asyncio.sleep(.02);self.a.stop.set();self.assertFalse(await asyncio.wait_for(waiting,1));await self.s.close();self.assertEqual(self.a.read_leases,{})
    async def test_revocation_during_decode_never_marks_done(self):
        await self.submit();item=self.s.queue.get_nowait();Engine.revoke=lambda:self.a.save(dict(enabled=False))
        try:
            with self.assertRaises(post.Revoked):await self.s.process(item)
        finally:self.s.release(item);self.s.queue.task_done()
        self.assertEqual(self.count('plate_sd_ocr_done'),0);self.assertEqual(len(self.r.calls),1)
    async def test_ambiguous_dual_lens_is_not_accumulated_as_lens_one(self):
        self.rows['fixture']['paths']='/one,/two';ident,e,path=self.file();self.assertIsNone(await self.s.admit_sd(ident,'fixture',e));self.assertEqual(self.s.sd_admissions,{});self.assertGreater(self.s.stats['skipped'],0)
    async def test_one_consumer_and_shared_ordinary_permit_cover_SD_and_live(self):
        await self.submit();ident,e,path=self.file(2,True);self.assertTrue(self.s.submit(NAME,ident,self.a.acquire_read_lease(ident)))
        entered=asyncio.Event();release=asyncio.Event()
        async def history():
            async with self.r.backfill.ocr_permit.hold('ordinary'):entered.set();await release.wait()
        owner=asyncio.create_task(history());await entered.wait();consumer=asyncio.create_task(self.s.run());await asyncio.sleep(.02);self.assertEqual(Engine.starts,0);self.assertEqual(self.s.public()["active_source"],"sd")
        release.set();await owner;await asyncio.wait_for(self.s.queue.join(),2);self.assertEqual(Engine.starts,2);self.assertEqual(Engine.closed,2);self.assertEqual(self.count('plate_sd_ocr_done'),1);self.assertEqual(self.count('plate_live_ocr_done'),1)
        result=self.s.public();self.assertEqual((result['sd_files'],result['live_files']),(1,1));self.assertEqual(result['sd_frames']+result['live_frames'],result['frames']);self.assertEqual(result['sd_readings_saved']+result['live_readings_saved'],result['readings_saved']);self.assertEqual(result['active_source'],'')
        await self.s.close();result=(await asyncio.gather(consumer,return_exceptions=True))[0];self.assertIsInstance(result,asyncio.CancelledError);self.assertEqual(self.a.read_leases,{})

class StartupReadiness(unittest.IsolatedAsyncioTestCase):
    async def test_due_periodic_download_journals_while_HTTP_startup_is_blocked(self):
        with tempfile.TemporaryDirectory() as tmp:
            base=Path(tmp);rows=lambda:{'fixture':dict(ROW)}
            class Device:
                def __init__(self,row):pass
                def discover(self):return self
                def list_events(self,start,end):return [event(1),event(2)]
            def download(row,e,target,binary,budget,**kw):target.write_bytes(b'synthetic');return target.stat().st_size
            a=archive.Archive(base,rows,SimpleNamespace(Device=Device,download=download));a.save(dict(enabled=True,sd_cameras=['fixture'],initial_days=1,directory=str(base/'media')))
            app={'recording_archive':a}
            class App(dict):pass
            app=App(app);app.cleanup_ctx=[];app.router=SimpleNamespace(add_get=lambda *a:None,add_post=lambda *a:None)
            service=plate_recognition.install(app,base,rows,lambda *a:None,None,lambda p:None)
            service.config=plate_recognition.normalize(dict(cameras={NAME:dict(enabled=True)}));service.live_postprocess.engine_factory=Engine
            entered=asyncio.Event();release=asyncio.Event()
            async def startup():entered.set();await release.wait()
            async def idle():await asyncio.Event().wait()
            service.startup=startup;service.run=idle;service.backfill.run=idle
            context=app.cleanup_ctx[-1](app);starting=asyncio.create_task(context.__anext__());await entered.wait()
            self.assertTrue(callable(getattr(a,'on_periodic_sd_file',None)))
            due=[True]
            a.due_slot=lambda now:'synthetic-due' if due.pop() else None
            scheduled=asyncio.create_task(a.run())
            try:
                for _ in range(100):
                    if service.live_postprocess.queue.qsize()==2 and not a.state['running']:break
                    await asyncio.sleep(.01)
                self.assertEqual(service.live_postprocess.queue.qsize(),2);self.assertFalse(starting.done())
                with closing(sqlite3.connect(service.db)) as db:self.assertEqual(db.execute('SELECT COUNT(*) FROM plate_sd_ocr_queue').fetchone()[0],2)
            finally:
                a.stop.set();scheduled.cancel();await asyncio.gather(scheduled,return_exceptions=True);release.set();await starting
                await context.aclose();a.close()

class PeriodicRealRecord(unittest.TestCase):
    def test_revoked_config_while_record_thread_waits_on_lock_never_commits(self):
        with tempfile.TemporaryDirectory() as tmp:
            base=Path(tmp);rows=lambda:{'fixture':dict(ROW)};a=archive.Archive(base,rows);a.save(dict(enabled=True,sd_cameras=['fixture'],directory=str(base/'media')))
            r=plate_recognition.Recognition(base,rows,lambda p:None,a);r.config=plate_recognition.normalize(dict(confirmations=1,cameras={NAME:dict(enabled=True)}))
            spec=plate_secondpass.AnalysisSpec.from_config(NAME,r.config,requested_profile=plate_secondpass.DETAIL,capabilities={'_historical_detail':True,'_debug_metrics':True})
            history=dict(source='1'*64,analysis_pass=spec.pass_token,sd_postprocess=True,live_config_revision=r.config_revision,sd_config_revision=a.sd_revision)
            entered=threading.Event();errors=[]
            def record():
                entered.set()
                try:r.record(NAME,[],datetime.now(timezone.utc).isoformat(),history,b'not-used')
                except Exception as error:errors.append(type(error))
            with r.config_lock:
                thread=threading.Thread(target=record);thread.start();self.assertTrue(entered.wait(1));r.config_revision+=1
            thread.join(1);self.assertFalse(thread.is_alive());self.assertEqual(errors,[ValueError])
            with r.database() as db:self.assertEqual(db.execute('SELECT COUNT(*) FROM plates').fetchone()[0],0)
            self.assertEqual(list((base/'media').rglob('*.jpg')),[]);a.close()

    def test_SD_fullframe_crop_atomic_and_live_duplicate_before_image_allocation(self):
        with tempfile.TemporaryDirectory() as tmp:
            base=Path(tmp);rows=lambda:{'fixture':dict(ROW)};a=archive.Archive(base,rows);a.save(dict(enabled=True,sd_cameras=['fixture'],directory=str(base/'media')))
            when=datetime.now(timezone.utc)-timedelta(minutes=2);r=plate_recognition.Recognition(base,rows,lambda p:None,a,clock=lambda:when+timedelta(seconds=30));r.config=plate_recognition.normalize(dict(confirmations=1,retention_days=14,cameras={NAME:dict(enabled=True)}))
            buf=io.BytesIO();Image.new('RGB',(16,16),'white').save(buf,'JPEG');jpg=buf.getvalue();item=dict(plate='SYN1234',confidence=.95,box=[0,0,1,1],snapshot=base64.b64encode(jpg).decode())
            spec=plate_secondpass.AnalysisSpec.from_config(NAME,r.config,requested_profile=plate_secondpass.DETAIL,capabilities={'_historical_detail':True,'_debug_metrics':True})
            history=dict(source='1'*64,analysis_pass=spec.pass_token,sd_postprocess=True,live_config_revision=r.config_revision,sd_config_revision=a.sd_revision)
            r.record(NAME,[item],when.isoformat(),history,jpg)
            with r.database() as db:self.assertEqual(db.execute('SELECT COUNT(*) FROM plates').fetchone()[0],1);self.assertEqual(db.execute('SELECT COUNT(*) FROM plate_frames').fetchone()[0],1)
            self.assertEqual(len(list((base/'media').rglob('*.jpg'))),2);r.record(NAME,[item],frame=jpg)
            with r.database() as db:self.assertEqual(db.execute('SELECT COUNT(*) FROM plates').fetchone()[0],1)
            self.assertEqual(len(list((base/'media').rglob('*.jpg'))),2)
            a.save(dict(enabled=False));history['source']='2'*64
            with self.assertRaises(ValueError):r.record(NAME,[item],when.isoformat(),history,jpg)
            a.close()

if __name__=='__main__':unittest.main()
