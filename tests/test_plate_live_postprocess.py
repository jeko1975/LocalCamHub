# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Synthetic moving-live OCR queue tests, without cameras/SDK or private media."""
import asyncio
from contextlib import contextmanager, closing
from datetime import datetime,timedelta,timezone
import json
from pathlib import Path
import sqlite3
import tempfile
import threading
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from localcamhub_app.plates import plate_live_postprocess as live
from localcamhub_app.plates import plate_secondpass
from localcamhub_app.plates.plate_replay_permit import HistoricalPermit


class Archive:
    def __init__(self, base):
        self.base=Path(base);self.config={'directory':str(self.base),'live_motion_cameras':['cam-ip-fixture-1']}
        self.storage_lock=threading.RLock();self.stop=threading.Event();self.read_leases={};self.records={};self.cancel=threading.Event()
    def motion_file(self, ident):return self.records.get(ident)
    def acquire_read_lease(self, ident):
        token='lease-'+str(len(self.read_leases))+'-'+ident;self.read_leases[token]=ident;return token
    def release_read_lease(self, token):self.read_leases.pop(token,None)


class Recognition:
    def __init__(self, base):
        self.base=Path(base);self.db=self.base/'plates.sqlite3';self.archive=Archive(base);self.backfill=SimpleNamespace(ocr_permit=HistoricalPermit())
        self.config={'cameras':{'cam-ip-fixture-1':{'enabled':True,'postprocess_motion':True,'roi':[0,0,1,1]}},'interval':1,'confidence':.8,'confirmations':2,'retention_days':14}
        self.config_revision=0;self.config_lock=threading.RLock();self.calls=[]
    def retention_cutoff(self):return datetime.now(timezone.utc)-timedelta(days=14)
    def record(self,*args):self.calls.append(args)


class Job:
    def close(self):pass


class Pipe:
    def __init__(self, owner):self.owner=owner
    def write(self, body):self.owner.requests.append(json.loads(body))
    async def drain(self):pass
    async def readline(self):
        return json.dumps({'items':Engine.items,'metrics':{'detector_calls':5,'ocr_calls':0}}).encode()+b'\n'


class Engine:
    starts=0;closed=0;fail=False;pause=None;resume=None;revoke=None;incomplete=False
    items=[]
    def __init__(self, recognition, permit):
        self.recognition=recognition;self.permit=permit;self.requests=[];self.worker_capabilities={'_historical_detail':True,'_debug_metrics':True};self.job=Job();self.process=SimpleNamespace(stdin=Pipe(self),stdout=Pipe(self))
    async def worker(self):
        type(self).starts+=1
        if type(self).pause:
            type(self).pause.set();await type(self).resume.wait()
        if type(self).fail:raise ValueError('Synthetic worker failure')
    def analysis_spec(self,name,config):return plate_secondpass.AnalysisSpec.from_config(name,config,requested_profile=plate_secondpass.DETAIL,capabilities=self.worker_capabilities)
    def check_analysis_spec(self,name,spec):
        if self.analysis_spec(name,self.recognition.config)!=spec:raise ValueError('Spec changed')
    async def record_frame(self,*args):self.recognition.record(*args)
    async def cleanup_ocr_processes(self):type(self).closed+=1
    async def decode(self,path):
        yield 0,b'fake-jpeg'
        if type(self).revoke:type(self).revoke()
        if type(self).incomplete:raise ValueError('Synthetic broken EOF')
        yield 1,b'fake-jpeg'


class LivePostprocessTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.recognition=Recognition(self.temp.name)
        Engine.starts=Engine.closed=0;Engine.fail=Engine.incomplete=False;Engine.pause=Engine.resume=Engine.revoke=None
        Engine.items=[]
        self.service=live.LivePostprocess(self.recognition);self.service.engine_factory=Engine
    async def asyncTearDown(self):
        await self.service.close();self.temp.cleanup()
    def item(self, number=1):
        ident=f'{number:064x}';start=datetime.now(timezone.utc)-timedelta(minutes=2)
        self.recognition.archive.records[ident]=(Path(self.temp.name)/'synthetic.mp4','fixture',start.isoformat(),(start+timedelta(seconds=60)).isoformat(),'1')
        lease=self.recognition.archive.acquire_read_lease(ident)
        return ident,lease
    def queue(self,number=1):
        ident,lease=self.item(number);self.assertTrue(self.service.submit('cam-ip-fixture-1',ident,lease));return self.service.queue.get_nowait()
    def rows(self,table):
        with closing(sqlite3.connect(self.recognition.db)) as db:return db.execute('SELECT * FROM '+table).fetchall()

    async def test_submit_is_opt_in_and_rejected_tokens_are_released(self):
        ident,lease=self.item();self.recognition.config['cameras']['cam-ip-fixture-1']['postprocess_motion']=False
        self.assertFalse(self.service.submit('cam-ip-fixture-1',ident,lease));self.assertEqual(self.recognition.archive.read_leases,{})
        self.assertEqual(self.rows('plate_live_ocr_queue'),[]);self.assertFalse(self.recognition.archive.cancel.is_set())

    async def test_queue_is_bounded_without_leaking_rejected_pin(self):
        for i in range(1,9):
            ident,lease=self.item(i);self.assertTrue(self.service.submit('cam-ip-fixture-1',ident,lease))
        ident,lease=self.item(9);self.assertFalse(self.service.submit('cam-ip-fixture-1',ident,lease))
        self.assertEqual(self.service.queue.qsize(),8);self.assertNotIn(lease,self.recognition.archive.read_leases)

    async def test_only_queued_ids_restore_and_revalidate_signature_with_fresh_lease(self):
        item=self.queue();self.service.queue.task_done();self.service.release(item)
        await self.service.close()
        self.service=live.LivePostprocess(self.recognition);self.service.engine_factory=Engine
        self.assertEqual(self.service.queue.qsize(),1);self.assertEqual(len(self.recognition.archive.read_leases),1)
        await self.service.close();self.recognition.config['cameras']['cam-ip-fixture-1']['roi']=[.2,0,1,1]
        self.service=live.LivePostprocess(self.recognition)
        self.assertEqual(self.service.queue.qsize(),0);self.assertEqual(self.recognition.archive.read_leases,{})

    async def test_complete_clip_uses_versioned_dedup_history_and_separate_done_table(self):
        item=self.queue()
        try:await self.service.process(item)
        finally:self.service.release(item);self.service.queue.task_done()
        self.assertEqual(len(self.rows('plate_live_ocr_done')),1);self.assertEqual(self.rows('plate_live_ocr_queue'),[])
        self.assertEqual(len(self.recognition.calls),2)
        history=self.recognition.calls[0][3]
        self.assertTrue(history['live_postprocess']);self.assertEqual(history['live_config_revision'],0)
        self.assertTrue(plate_secondpass.valid_pass_token(history['analysis_pass']));self.assertEqual(history['source'],item['ident'])
        with closing(sqlite3.connect(self.recognition.db)) as db:
            tables={row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        self.assertEqual(tables,{'plate_live_ocr_queue','plate_live_ocr_done'})
        self.assertFalse(self.recognition.archive.cancel.is_set());self.assertEqual(Engine.closed,1)

    async def test_broken_eof_does_not_certify_completed_file_and_still_closes_engine(self):
        item=self.queue();Engine.incomplete=True
        try:
            with self.assertRaises(ValueError):await self.service.process(item)
        finally:self.service.release(item);self.service.queue.task_done()
        self.assertEqual(self.rows('plate_live_ocr_done'),[]);self.assertEqual(Engine.closed,1)

    async def test_revision_revocation_during_decode_stops_further_records_and_completion(self):
        item=self.queue();Engine.revoke=lambda:setattr(self.recognition,'config_revision',1)
        try:
            with self.assertRaises(live.Revoked):await self.service.process(item)
        finally:self.service.release(item);self.service.queue.task_done()
        self.assertEqual(len(self.recognition.calls),1);self.assertEqual(self.rows('plate_live_ocr_done'),[])

    async def test_ordinary_sd_permit_delays_worker_start_and_cleanup_retains_permit(self):
        item=self.queue();entered=asyncio.Event();release=asyncio.Event()
        async def sd_owner():
            async with self.recognition.backfill.ocr_permit.hold('ordinary'):
                entered.set();await release.wait()
        owner=asyncio.create_task(sd_owner());await entered.wait()
        processing=asyncio.create_task(self.service.process(item));await asyncio.sleep(.02)
        self.assertEqual(Engine.starts,0);self.assertEqual(self.recognition.backfill.ocr_permit.snapshot()['replay_waiting'],1)
        release.set();await owner;await processing
        self.assertEqual(Engine.starts,1);self.assertEqual(Engine.closed,1)
        self.service.release(item);self.service.queue.task_done()

    async def test_one_retry_then_visible_error_does_not_cancel_sd_and_releases_pin(self):
        ident,lease=self.item();self.assertTrue(self.service.submit('cam-ip-fixture-1',ident,lease));Engine.fail=True
        worker=asyncio.create_task(self.service.run())
        await asyncio.wait_for(self.service.queue.join(),3)
        await self.service.close();await asyncio.gather(worker,return_exceptions=True)
        rows=self.rows('plate_live_ocr_queue');self.assertEqual(rows[0][3],'error');self.assertEqual(rows[0][4],2)
        self.assertEqual(Engine.starts,2);self.assertEqual(Engine.closed,2)
        self.assertEqual(self.recognition.archive.read_leases,{});self.assertFalse(self.recognition.archive.cancel.is_set())

    async def test_shutdown_keeps_pending_journal_for_restart_and_drains_worker_pin(self):
        ident,lease=self.item();self.assertTrue(self.service.submit('cam-ip-fixture-1',ident,lease))
        Engine.pause=asyncio.Event();Engine.resume=asyncio.Event()
        worker=asyncio.create_task(self.service.run());await asyncio.wait_for(Engine.pause.wait(),2)
        await self.service.close();await asyncio.gather(worker,return_exceptions=True)
        self.assertEqual(self.recognition.archive.read_leases,{});self.assertEqual(self.rows('plate_live_ocr_done'),[])
        self.assertEqual(self.rows('plate_live_ocr_queue')[0][3],'pending');self.assertEqual(Engine.closed,1)

    async def test_real_record_deduplicates_prior_live_row_before_allocating_snapshot(self):
        from localcamhub_app.plates.plate_recognition import Recognition as RealRecognition
        await self.service.close()
        archive=Archive(self.temp.name)
        real=RealRecognition(self.temp.name,lambda:[],lambda path:None,archive)
        self.addCleanup(real.job.close)
        real.config=self.recognition.config;real.config_revision=0;real.config_lock=threading.RLock()
        real.backfill=SimpleNamespace(ocr_permit=HistoricalPermit())
        self.recognition=real;self.service=live.LivePostprocess(real);self.service.engine_factory=Engine
        item=self.queue();first=plate_secondpass.instant(archive.records[item['ident']][2])
        with real.database() as db:
            db.execute('INSERT INTO plates VALUES (?,?,?,?,?,?)',('fixture-existing','fixture',(first+timedelta(seconds=5)).isoformat(),'AB123CD',.95,'[]'))
            db.execute('INSERT INTO plate_media VALUES (?,?,?)',('fixture-existing','','1'))
        Engine.items=[{'plate':'AB123CD','confidence':.95,'box':[.1,.2,.3,.4],'snapshot':'c3ludGhldGlj'}]
        with patch.object(archive,'save_snapshot',create=True,side_effect=AssertionError('Duplicate allocated an image')):
            try:await self.service.process(item)
            finally:self.service.release(item);self.service.queue.task_done()
        with real.database() as db:
            self.assertEqual(db.execute('SELECT COUNT(*) FROM plates').fetchone()[0],1)
            self.assertEqual(db.execute('SELECT COUNT(*) FROM plate_sources').fetchone()[0],1)
        self.assertEqual(self.service.stats['readings_saved'],0)

    async def test_skip_notification_is_limited_to_enabled_postprocessing_and_gc_is_retention_bounded(self):
        self.service.note_skipped('cam-ip-unknown-1');self.assertEqual(self.service.stats['skipped'],0)
        self.service.note_skipped('cam-ip-fixture-1');self.assertEqual(self.service.stats['skipped'],1)
        with self.service.database() as db:
            db.execute('INSERT INTO plate_live_ocr_done VALUES (?,?,?,?,?,?)',('a'*64,'cam-ip-fixture-1','s','p',(datetime.now(timezone.utc)-timedelta(days=15)).isoformat(),1))
            db.execute('INSERT INTO plate_live_ocr_done VALUES (?,?,?,?,?,?)',('b'*64,'cam-ip-fixture-1','s','p',datetime.now(timezone.utc).isoformat(),1))
        self.service.collect();self.assertEqual(len(self.rows('plate_live_ocr_done')),1)

    async def test_missing_archive_fails_off_without_leases_or_worker(self):
        await self.service.close();self.recognition.archive=None;self.service=live.LivePostprocess(self.recognition)
        await self.service.run()
        self.assertFalse(self.service.submit('cam-ip-fixture-1','a'*64,None))
        self.assertFalse(self.service.available);self.assertEqual(self.service.queue.qsize(),0);self.assertEqual(Engine.starts,0)

    async def test_failed_worker_cleanup_never_creates_a_done_marker(self):
        item=self.queue()
        async def failed_cleanup(engine):
            Engine.closed+=1
            raise RuntimeError('Synthetic cleanup failure')
        with patch.object(Engine,'cleanup_ocr_processes',failed_cleanup):
            try:
                with self.assertRaises(RuntimeError):await self.service.process(item)
            finally:self.service.release(item);self.service.queue.task_done()
        self.assertEqual(self.rows('plate_live_ocr_done'),[]);self.assertEqual(Engine.closed,1)


if __name__=='__main__':unittest.main()
