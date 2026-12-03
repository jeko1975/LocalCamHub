# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Replay fixtures only: no camera, SDK, FFmpeg, OCR binary or external network."""
import asyncio
import base64
from datetime import datetime,timezone,timedelta
import json
from pathlib import Path
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from localcamhub_app.server import camera_archive
from localcamhub_app.plates import plate_backfill
from localcamhub_app.plates import plate_recognition

class Replay(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp=tempfile.TemporaryDirectory();self.base=Path(self.temp.name);self.downloads=[];self.queries=[]
        self.rows={name:{'enabled':True,'host':'192.0.2.10','password':'fixture-only','username':'fixture','label':name,'paths':'/Streaming/Channels/101','port':'554'} for name in ('first','second','disabled')}
        stamp=datetime.now(timezone.utc)-timedelta(days=1)
        self.event={'id':'fixture-event','start':stamp.isoformat(),'end':(stamp+timedelta(minutes=1)).isoformat(),'lens':'1','native_size':1}
        owner=self
        class Device:
            def __init__(self,row):self.row=row
            def discover(self):return self
            def list_events(self,start,end):
                owner.queries.append(self.row['label']);when=datetime.fromisoformat(owner.event['start']);return [owner.event] if start<=when<end else []
        def download(row,event,path,binary,budget,**kwargs):
            owner.downloads.append(row['label']);path.write_bytes(b'fixture-mp4');kwargs['progress'](11);return 11
        provider=SimpleNamespace(Device=Device,download=download,RecordingError=ValueError)
        self.archive=camera_archive.Archive(self.base,lambda:self.rows,provider);self.archive.save({'directory':str(self.base/'archive'),'max_gb':1});self.archive.prepare_directory(self.archive.config)
        self.recognition=plate_recognition.Recognition(self.base,lambda:self.rows,lambda path:None,self.archive)
        self.recognition.config['cameras']={f'cam-ip-{name}-1':{'enabled':name!='disabled','roi':[0,0,1,1]} for name in self.rows}
        self.replay=plate_backfill.Backfill(self.recognition)
        async def decode(path):
            yield 0,b'\xff\xd8jpeg-fixture\xff\xd9'
            yield 1,b'\xff\xd8jpeg-fixture\xff\xd9'
        class Input:
            def write(self,raw):pass
            async def drain(self):pass
        class Output:
            async def readline(self):return json.dumps({'items':[{'plate':'AB123CD','confidence':.95,'box':[.1,.1,.5,.3],'snapshot':base64.b64encode(b'\xff\xd8fixture\xff\xd9').decode()}]}).encode()+b'\n'
        async def communicate():return b'',b''
        async def worker():self.replay.process=SimpleNamespace(returncode=0,stdin=Input(),stdout=Output(),communicate=communicate)
        self.replay.decode=decode;self.replay.worker=worker
    async def asyncTearDown(self):
        self.replay.job.close();self.recognition.job.close();self.archive.close();self.temp.cleanup()
    async def test_serial_recovery_respects_selected_cameras_and_keeps_scheduling_disabled(self):
        before=dict(self.archive.config);self.replay.start(7);await self.replay.execute()
        self.assertEqual(self.downloads,['first','second']);self.assertNotIn('disabled',self.queries);self.assertEqual(self.archive.config,before)
        self.assertEqual(self.replay.state['phase'],'completed');self.assertEqual(self.replay.state['frames'],4);self.assertEqual(self.replay.state['files'],2)
        with self.recognition.database() as db:
            self.assertEqual(db.execute('SELECT COUNT(*) FROM plates').fetchone()[0],2);self.assertEqual(db.execute('SELECT COUNT(*) FROM plate_replay_files').fetchone()[0],2)
        with self.archive.database() as db:self.assertIsNone(db.execute("SELECT 1 FROM meta WHERE key LIKE 'cursor:%'").fetchone())
    async def test_sd_replay_excludes_non_hikvision_providers_without_affecting_live_configuration(self):
        self.rows['second']['provider']='tapo'
        self.replay.start(7)
        self.assertEqual(self.replay.state['channels'],['cam-ip-first-1'])
        await self.replay.execute()
        self.assertEqual(self.downloads,['first']);self.assertNotIn('second',self.queries)
        self.assertTrue(self.recognition.config['cameras']['cam-ip-second-1']['enabled'])
        self.rows['first']['provider']='generic'
        with self.assertRaises(ValueError):self.replay.start(7)

    async def test_restart_replay_reuses_downloads_and_completed_analysis(self):
        self.replay.start(7);await self.replay.execute();self.replay.start(7);await self.replay.execute()
        self.assertEqual(self.downloads,['first','second']);self.assertEqual(self.replay.state['frames'],0)
        with self.recognition.database() as db:self.assertEqual(db.execute('SELECT COUNT(*) FROM plates').fetchone()[0],2)
    async def test_pending_checkpoint_and_operator_request_are_bounded_and_idempotent(self):
        for value in (0,8,True,'7'):
            with self.assertRaises(ValueError):self.replay.start(value)
        ident='a'*32;self.replay.request.write_text(json.dumps({'schema':1,'action':'start','days':7,'id':ident}),encoding='utf-8');self.replay.consume_request();self.assertFalse(self.replay.request.exists());self.assertEqual(self.replay.state['id'],ident)
        restored=plate_backfill.Backfill(self.recognition)
        try:self.assertEqual(restored.state['phase'],'queued');self.assertEqual(restored.state['id'],ident)
        finally:restored.job.close()
        self.replay.cancel();self.assertEqual(self.replay.state['phase'],'cancelled')
    async def test_archive_rotation_preserves_a_video_while_it_is_being_analysed(self):
        root=self.archive.prepare_directory(self.archive.config);ident='c'*64;relative='first/20260101/'+ident+'.mp4';path=self.archive.owned_path(root,relative);path.parent.mkdir(parents=True);path.write_bytes(b'12345678')
        with self.archive.database() as db:
            db.execute('INSERT INTO files VALUES (?,?,?,?,?,?,0)',(ident,'first','2026-01-01','2026-01-02',relative,8));db.commit()
            with self.archive.reading(ident):
                with self.assertRaises(camera_archive.ArchiveError):self.archive.make_room(db,root,4)
                self.assertTrue(path.exists())
            self.archive.make_room(db,root,4);self.assertFalse(path.exists())
    async def test_diagnostics_never_include_plate_text_or_camera_password(self):
        self.recognition.count('captured','cam-ip-first-1');self.recognition.count('analysed','cam-ip-first-1')
        with self.assertLogs(plate_recognition.LOG,level='INFO') as capture:self.recognition.report(True)
        text='\n'.join(capture.output)+(self.base/'plate_diagnostics.json').read_text(encoding='utf-8')
        self.assertNotIn('AB123CD',text);self.assertNotIn('fixture-only',text);self.assertIn('captured:cam-ip-first-1',text)
    async def test_historical_readings_use_source_time_and_do_not_suppress_live_readings(self):
        now=datetime.now(timezone.utc);items=[{'plate':'AB123CD','confidence':.95,'box':[.1,.1,.5,.3]}];history={'source':'fixture'}
        for delta in (0,1,70,71):self.recognition.record('cam-ip-first-1',items,(now-timedelta(days=1)+timedelta(seconds=delta)).isoformat(),history)
        repeated={'source':'fixture'}
        for delta in (0,1,70,71):self.recognition.record('cam-ip-first-1',items,(now-timedelta(days=1)+timedelta(seconds=delta)).isoformat(),repeated)
        for _ in range(2):self.recognition.record('cam-ip-first-1',items,now.isoformat())
        with self.recognition.database() as db:self.assertEqual(db.execute('SELECT COUNT(*) FROM plates').fetchone()[0],3)

    async def test_incomplete_video_does_not_block_later_days_or_other_cameras(self):
        now=datetime.now(timezone.utc);old=self.event;download=self.archive.provider.download
        class Device:
            def __init__(self,row):pass
            def discover(self):return self
            def list_events(self,start,end):
                events=[]
                for days,ident in ((2,'broken'),(1,'complete')):
                    stamp=now-timedelta(days=days)
                    if start<=stamp<end:events.append({**old,'id':ident,'start':stamp.isoformat(),'end':(stamp+timedelta(minutes=1)).isoformat()})
                return events
        def sometimes(row,event,*args,**kwargs):
            if event['id']=='broken':raise ValueError('fixture transfer failure')
            return download(row,event,*args,**kwargs)
        self.archive.provider.Device=Device;self.archive.provider.download=sometimes
        self.replay.start(7);await self.replay.execute()
        self.assertEqual(self.downloads,['first','second']);self.assertEqual(self.replay.state['phase'],'completed_with_errors');self.assertEqual(self.replay.state['files'],2);self.assertEqual(self.replay.state['errors'],2)
        # Reopen the same interrupted job and force re-listing its partial day.
        with self.archive.database() as db:db.execute("DELETE FROM meta WHERE key LIKE 'replay_cursor:%'")
        original_id=self.replay.state['id'];self.replay.state['phase']='queued';await self.replay.execute()
        self.assertEqual(self.replay.state['id'],original_id);self.assertEqual(self.replay.state['errors'],2);self.assertEqual(self.replay.state['files'],2)
        with self.archive.database() as db:self.assertEqual(db.execute('SELECT COUNT(*) FROM replay_failures').fetchone()[0],2)
        self.replay.start(7);self.assertNotEqual(self.replay.state['id'],original_id);await self.replay.execute();self.assertEqual(self.replay.state['errors'],2)
        with self.archive.database() as db:self.assertEqual(db.execute('SELECT COUNT(*) FROM replay_failures').fetchone()[0],4)

    async def test_progress_exposes_download_errors_during_transfer_without_ocr_callbacks(self):
        started=threading.Event();release=threading.Event()
        def cycle(slot,**kwargs):
            self.archive.state.update(running=True,cycle_id='fixture-cycle',slot=slot,downloaded=1,errors=2,camera='first');started.set();release.wait(2);self.archive.state['running']=False;return True
        self.replay.start(7)
        with patch.object(self.archive,'cycle',side_effect=cycle),patch.object(plate_backfill,'PROGRESS_POLL_SECONDS',.01):
            task=asyncio.create_task(self.replay.execute())
            try:
                self.assertTrue(await asyncio.to_thread(started.wait,1));self.replay.last_publish=0;await asyncio.sleep(.05)
                state=json.loads(self.replay.path.read_text(encoding='utf-8'));self.assertEqual(state['phase'],'running');self.assertEqual(state['download_errors'],2);self.assertEqual(state['errors'],2);self.assertEqual(state['downloaded'],1)
            finally:release.set();await task
        self.assertEqual(self.replay.state['errors'],2);self.assertEqual(self.replay.state['phase'],'completed_with_errors')

    async def test_shutdown_checkpoints_downloads_completed_after_last_heartbeat(self):
        started=threading.Event()
        def cycle(slot,**kwargs):
            self.archive.state.update(running=True,cycle_id='fixture-shutdown',slot=slot,downloaded=0,errors=0);started.set()
            self.archive.cancel.wait(2)
            self.archive.state.update(downloaded=2,errors=1,running=False);return True
        self.replay.start(7)
        with patch.object(self.archive,'cycle',side_effect=cycle):
            task=asyncio.create_task(self.replay.execute())
            self.assertTrue(await asyncio.to_thread(started.wait,1));task.cancel()
            with self.assertRaises(asyncio.CancelledError):await task
        state=json.loads(self.replay.path.read_text(encoding='utf-8'))
        self.assertEqual(state['phase'],'interrupted');self.assertEqual(state['downloaded'],2);self.assertEqual(state['download_errors'],1);self.assertEqual(state['errors'],1)

    async def test_busy_archive_does_not_repeat_previous_cycle_counters(self):
        self.replay.start(7);slot='plate-replay:'+self.replay.state['id']
        self.replay.state['downloaded']=3
        self.archive.state.update(running=False,cycle_id='already-counted',slot=slot,downloaded=3,errors=0)
        with patch.object(self.archive,'cycle',return_value=False):await self.replay.execute()
        self.assertEqual(self.replay.state['phase'],'waiting');self.assertEqual(self.replay.state['downloaded'],3)

    async def test_new_start_is_rejected_until_cancelled_transfer_has_stopped(self):
        self.replay.start(7);self.replay.executing=True;self.replay.cancel()
        with self.assertRaises(ValueError):self.replay.start(7)
        self.replay.executing=False;self.replay.start(7);self.assertFalse(self.replay.cancelled)

    async def test_new_archive_video_is_pinned_atomically_before_analysis_callback(self):
        root=self.archive.prepare_directory(self.archive.config);ident='d'*64;relative='first/20260101/'+ident+'.mp4';target=self.archive.owned_path(root,relative);target.parent.mkdir(parents=True);temp=target.with_suffix('.part');temp.write_bytes(b'12345678');self.archive.reserve_space(root,ident,2*1024**2)
        with self.archive.database() as db:self.archive.finish_file(db,root,ident,'first','2026-01-01','2026-01-02',temp,relative,8,pin=True)
        self.assertIn(ident,self.archive.readers)
        with self.archive.reading(ident):self.assertTrue(target.exists())
        self.assertNotIn(ident,self.archive.readers)

    async def test_deployment_interruption_waits_in_same_process_then_resumes_after_restart(self):
        self.replay.start(7);ident=self.replay.state['id']
        def interrupted(slot,**kwargs):
            self.archive.state.update(cycle_id='deploy-cycle',slot=slot,deployment_interrupted=True,downloaded=1,errors=0);return False
        with patch.object(self.archive,'cycle',side_effect=interrupted) as cycle:
            await self.replay.execute();await self.replay.execute();self.assertEqual(cycle.call_count,1)
            async def sleep(_):self.replay.stopping=True
            with patch.object(plate_backfill.asyncio,'sleep',side_effect=sleep):await self.replay.run()
            self.assertEqual(cycle.call_count,1)
        self.assertTrue(self.replay.awaiting_restart);self.assertEqual(self.replay.state['phase'],'interrupted');self.assertEqual(self.replay.state['downloaded'],1)
        restored=plate_backfill.Backfill(self.recognition)
        try:
            self.assertFalse(restored.awaiting_restart);self.assertEqual(restored.state['phase'],'queued');self.assertEqual(restored.state['id'],ident)
            with patch.object(self.archive,'cycle',return_value=True) as cycle:await restored.execute();cycle.assert_called_once()
        finally:restored.job.close()

    async def test_retry_failed_request_is_exact_matching_and_rejects_cancelled_or_executing(self):
        self.replay.start(7);ident=self.replay.state['id']
        valid={'schema':1,'action':'retry_failed','id':ident}
        for value in ({**valid,'id':'b'*32},{**valid,'days':7},{**valid,'url':'https://invalid.example'}, {**valid,'schema':True},{**valid,'id':'../unsafe'}):
            self.replay.request.write_text(json.dumps(value),encoding='utf-8')
            with self.assertRaises(ValueError):self.replay.consume_request()
        for phase,executing in (('cancelled',False),('completed',False),('queued',True)):
            self.replay.state['phase']=phase;self.replay.executing=executing;self.replay.request.write_text(json.dumps(valid),encoding='utf-8')
            with self.assertRaises(ValueError):self.replay.consume_request()
        self.replay.executing=False
        self.assertEqual(list(self.base.glob('plate_backfill_retry-*.json')),[])

    async def test_retry_failed_protects_backup_preserves_other_jobs_and_completed_files(self):
        download=self.archive.provider.download;broken=True
        def transfer(row,*args,**kwargs):
            if broken and row['label']=='first':raise ValueError('fixture failed transfer')
            return download(row,*args,**kwargs)
        self.archive.provider.download=transfer;self.replay.start(7);await self.replay.execute()
        self.assertEqual(self.replay.state['phase'],'completed_with_errors');self.assertEqual(self.replay.state['download_errors'],1)
        checkpoint=dict(self.replay.state);slot='plate-replay:'+checkpoint['id'];other='plate-replay:'+('e'*32)
        with self.archive.database() as db:
            db.execute('INSERT INTO replay_failures VALUES (?,?,?)',(other,'other-file','worker_exit'))
            for key in ('cursor:first','initial_cutoff','replay_cursor:'+other+':first'):db.execute('INSERT OR REPLACE INTO meta VALUES (?,?)',(key,'preserved'))
            files=db.execute('SELECT * FROM files').fetchall()
        with self.recognition.database() as db:
            completed=db.execute('SELECT * FROM plate_replay_files').fetchall();sources=db.execute('SELECT * FROM plate_sources').fetchall()
        self.replay.request.write_text(json.dumps({'schema':1,'action':'retry_failed','id':checkpoint['id']}),encoding='utf-8')
        protected=[]
        def protect(path):
            protected.append(path)
            if path.name.startswith('plate_backfill_retry-'):
                self.assertEqual(path.stat().st_size,0)
                with self.archive.database() as db:self.assertEqual(db.execute('SELECT COUNT(*) FROM replay_failures WHERE slot=?',(slot,)).fetchone()[0],1)
        with patch.object(self.recognition,'protect',side_effect=protect):self.replay.consume_request()
        backups=list(self.base.glob('plate_backfill_retry-*.json'));self.assertEqual(len(backups),1)
        backup=json.loads(backups[0].read_text());self.assertEqual(len(backup['replay_failures']),1);self.assertTrue(backup['cursors'])
        self.assertTrue(any(p.name.startswith('plate_backfill_retry-') for p in protected));self.assertFalse(self.replay.request.exists())
        for key in ('id','start','end','days','downloaded','files','frames'):self.assertEqual(self.replay.state[key],checkpoint[key])
        self.assertEqual(self.replay.state['phase'],'queued');self.assertEqual(self.replay.state['download_errors'],0);self.assertEqual(self.replay.state['errors'],0)
        with self.archive.database() as db:
            self.assertEqual(db.execute('SELECT * FROM files').fetchall(),files)
            self.assertEqual(db.execute('SELECT slot FROM replay_failures').fetchall(),[(other,)])
            self.assertEqual(db.execute('SELECT COUNT(*) FROM meta').fetchone()[0],3)
        with self.recognition.database() as db:
            self.assertEqual(db.execute('SELECT * FROM plate_replay_files').fetchall(),completed);self.assertEqual(db.execute('SELECT * FROM plate_sources').fetchall(),sources)
        broken=False;await self.replay.execute()
        self.assertEqual(self.replay.state['phase'],'completed');self.assertEqual(self.replay.state['files'],2);self.assertEqual(self.replay.state['downloaded'],2);self.assertEqual(self.replay.state['errors'],0)
        self.assertEqual(self.downloads,['second','first'])

    async def test_retry_failure_to_protect_backup_rolls_back_before_deletion(self):
        self.replay.start(7);slot='plate-replay:'+self.replay.state['id']
        with self.archive.database() as db:db.execute('INSERT INTO replay_failures VALUES (?,?,?)',(slot,'failed','worker_exit'))
        with patch.object(self.recognition,'protect',side_effect=OSError('fixture ACL failure')):
            with self.assertRaises(OSError):self.replay.retry_failed(self.replay.state['id'])
        with self.archive.database() as db:self.assertEqual(db.execute('SELECT COUNT(*) FROM replay_failures').fetchone()[0],1)
        self.assertFalse(list(self.base.glob('plate_backfill_retry-*')))

    async def test_retry_backup_size_limit_preserves_failures_and_analysis_errors(self):
        self.replay.start(7);slot='plate-replay:'+self.replay.state['id']
        self.replay.state.update(errors=3,analysis_errors=2,download_errors=1)
        with self.archive.database() as db:db.execute('INSERT INTO replay_failures VALUES (?,?,?)',(slot,'failed','x'*(1024**2)))
        with self.assertRaises(ValueError):self.replay.retry_failed(self.replay.state['id'])
        self.assertFalse(list(self.base.glob('plate_backfill_retry-*')));self.assertEqual(self.replay.state['errors'],3)
        with self.archive.database() as db:
            self.assertEqual(db.execute('SELECT COUNT(*) FROM replay_failures').fetchone()[0],1)
            db.execute('UPDATE replay_failures SET reason=? WHERE slot=?',('worker_exit',slot))
        self.replay.retry_failed(self.replay.state['id'])
        self.assertEqual(self.replay.state['download_errors'],0);self.assertEqual(self.replay.state['errors'],2);self.assertEqual(self.replay.state['analysis_errors'],2)


    async def test_replay_distinguishes_expired_confirmed_readings_from_saved_readings(self):
        self.recognition.clock=lambda:datetime.now(timezone.utc)+timedelta(days=10)
        self.replay.start(7);await self.replay.execute()
        self.assertEqual(self.replay.state['phase'],'completed')
        self.assertEqual(self.replay.state['readings_saved'],0)
        self.assertEqual(self.replay.state['readings_expired'],2)
        self.assertIn('oltre i 7 giorni',self.replay.state['message'])
        with self.recognition.database() as db:
            self.assertEqual(db.execute('SELECT COUNT(*) FROM plates').fetchone()[0],0)
            self.assertEqual(db.execute('SELECT COUNT(*) FROM plate_sources').fetchone()[0],0)
        self.assertEqual(self.replay.state['errors'],0)
