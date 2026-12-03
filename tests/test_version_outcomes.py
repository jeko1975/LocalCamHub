# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Offline outcome/ledger fixtures; no camera, model, media or server writes."""
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
import asyncio,json,sqlite3,unittest
from unittest.mock import patch
from localcamhub_app.plates import plate_backfill
from localcamhub_app.plates import plate_secondpass
import test_plate_backfill as fixtures

class Outcomes(unittest.IsolatedAsyncioTestCase):
    asyncSetUp=fixtures.Replay.asyncSetUp
    asyncTearDown=fixtures.Replay.asyncTearDown
    async def prepare(self,caps=None):
        self.replay.start(7);self.ident='a'*64;self.name='cam-ip-first-1';self.bodies=[]
        original=self.replay.worker
        async def worker():
            await original();self.replay.worker_capabilities={} if caps is None else caps
            self.replay.process.stdin.write=lambda raw:self.bodies.append(json.loads(raw))
            read=self.replay.process.stdout.readline
            async def readline():
                data=json.loads(await read())
                if caps and caps.get('_debug_metrics') is True:data['metrics']={'detector_calls':5}
                return json.dumps(data).encode()
            self.replay.process.stdout.readline=readline
        self.replay.worker=worker
        with self.recognition.database() as db:db.execute('INSERT INTO plate_replay_pending VALUES (?,?,?,?)',(self.replay.state['id'],self.ident,'first','1'))
    async def runfile(self):return await self.replay.process_file(self.ident,'first',self.event,Path('fixture.mp4'))
    def ledger(self):
        with self.recognition.database() as db:return (db.execute('SELECT profile FROM plate_replay_versions').fetchall(),db.execute('SELECT COUNT(*) FROM plate_replay_files').fetchone()[0],db.execute('SELECT COUNT(*) FROM plate_replay_pending').fetchone()[0])
    async def test_detail_eof_marks_effective_spec_and_legacy_atomically(self):
        await self.prepare({'_historical_detail':True,'_debug_metrics':True});result=await self.runfile()
        self.assertEqual((result.status,result.frames,result.reached_eof),('completed',2,True));self.assertEqual(result.spec.profile,plate_secondpass.DETAIL)
        self.assertEqual(self.ledger(),([(plate_secondpass.DETAIL,)],1,0));self.assertTrue(all(body.get('_historical_detail') is True for body in self.bodies))
        self.assertEqual((await self.runfile()).status,'skipped');self.assertEqual(self.replay.state['files'],1)
    async def test_partial_detail_completes_unversioned_without_job_error(self):
        for key in ('detail_pass_errors','detail_ocr_errors'):
            with self.subTest(key=key):
                await self.prepare({'_historical_detail':True,'_debug_metrics':True});worker=self.replay.worker
                async def partial_worker():
                    await worker();read=self.replay.process.stdout.readline
                    async def readline():
                        data=json.loads(await read());data['metrics']={'detector_calls':5,key:1};return json.dumps(data).encode()
                    self.replay.process.stdout.readline=readline
                self.replay.worker=partial_worker;result=await self.runfile()
                self.assertEqual(result.status,'completed');self.assertTrue(result.detail_partial);self.assertIsNone(result.spec);self.assertFalse(result.version_recorded);self.assertEqual(result.attempted_spec.profile,plate_secondpass.DETAIL)
                self.assertEqual(self.ledger(),([],1,0));self.assertEqual(self.replay.state['errors'],0)
                self.replay.worker=worker;self.replay.state['phase']='completed'
                with self.recognition.database() as db:
                    db.execute('DELETE FROM plate_replay_versions');db.execute('DELETE FROM plate_replay_files')
    async def test_missing_debug_capability_never_certifies_detail(self):
        await self.prepare({'_historical_detail':True});result=await self.runfile()
        self.assertTrue(result.detail_partial);self.assertIsNone(result.spec);self.assertFalse(result.version_recorded);self.assertEqual(result.attempted_spec.profile,plate_secondpass.DETAIL);self.assertEqual(self.replay.state['errors'],0)
    async def test_missing_or_malformed_metrics_complete_unversioned(self):
        for metrics in (None,[],{}, {'detector_calls':4},{'detector_calls':True},{'detector_calls':-1},{'detector_calls':5,'ocr_calls':True},{'detector_calls':5,'ocr_calls':-1},{'detector_calls':5,'ocr_calls':33},{'detector_calls':5,'detail_pass_errors':True},{'detector_calls':5,'detail_ocr_errors':-1}):
            with self.subTest(kind=type(metrics).__name__):
                await self.prepare({'_historical_detail':True,'_debug_metrics':True});worker=self.replay.worker
                async def partial_worker():
                    await worker();read=self.replay.process.stdout.readline
                    async def readline():
                        data=json.loads(await read());data['metrics']=metrics;return json.dumps(data).encode()
                    self.replay.process.stdout.readline=readline
                self.replay.worker=partial_worker;result=await self.runfile()
                self.assertTrue(result.detail_partial);self.assertIsNone(result.spec);self.assertFalse(result.version_recorded);self.assertEqual(self.ledger(),([],1,0));self.assertEqual(self.replay.state['errors'],0)
                self.replay.worker=worker;self.replay.state['phase']='completed'
                with self.recognition.database() as db:
                    db.execute('DELETE FROM plate_replay_versions');db.execute('DELETE FROM plate_replay_files')
    async def test_old_worker_only_completes_legacy_and_skip_never_promotes(self):
        await self.prepare({'_historical_detail':1});result=await self.runfile()
        self.assertEqual(result.spec.profile,plate_secondpass.LEGACY);self.assertTrue(all('_historical_detail' not in body for body in self.bodies))
        self.replay.worker_capabilities={'_historical_detail':True};self.assertEqual((await self.runfile()).status,'skipped')
        self.assertEqual(self.ledger(),([(plate_secondpass.LEGACY,)],1,0))
    async def test_explicit_legacy_option_never_certifies_detail(self):
        await self.prepare({'_historical_detail':True});self.replay.historical_detail=False
        self.assertEqual((await self.runfile()).spec.profile,plate_secondpass.LEGACY)
        self.assertTrue(all('_historical_detail' not in body for body in self.bodies))
    async def test_cancellation_generator_return_is_not_eof(self):
        await self.prepare({'_historical_detail':True})
        async def decode(path):
            yield 0,b'frame';self.replay.cancelled=True
        self.replay.decode=decode;result=await self.runfile()
        self.assertEqual(result.status,'cancelled');self.assertFalse(result.reached_eof);self.assertEqual(self.ledger(),([],0,1));self.assertEqual(self.replay.state['errors'],0)
    async def test_no_frames_never_marks_eof(self):
        await self.prepare()
        async def decode(path):
            if False:yield 0,b''
        self.replay.decode=decode;result=await self.runfile()
        self.assertEqual(result.status,'error');self.assertEqual(self.ledger(),([],0,1));self.assertEqual(self.replay.state['analysis_errors'],1)
    async def test_decode_error_after_valid_frame_preserves_pending(self):
        await self.prepare({'_historical_detail':True})
        async def decode(path):
            yield 0,b'frame';raise ValueError('fixture decode error')
        self.replay.decode=decode;result=await self.runfile()
        self.assertEqual(result.status,'error');self.assertEqual(result.frames,1);self.assertEqual(self.ledger(),([],0,1))
    async def test_config_change_in_roi_interval_confidence_or_confirmations_invalidates(self):
        for key in ('roi','interval','confidence','confirmations'):
            with self.subTest(key=key):
                await self.prepare({'_historical_detail':True})
                before=dict(self.recognition.config);original=self.replay.decode
                async def decode(path):
                    yield 0,b'frame'
                    if key=='roi':self.recognition.config['cameras'][self.name]['roi']=[0,.1,1,1]
                    else:self.recognition.config[key]={'interval':2,'confidence':.9,'confirmations':3}[key]
                    yield 1,b'frame'
                self.replay.decode=decode;result=await self.runfile()
                self.assertEqual(result.status,'error');self.assertEqual(self.ledger(),([],0,1))
                self.replay.decode=original;self.recognition.config=before;self.recognition.config['cameras'][self.name]['roi']=[0,0,1,1]
                self.replay.state['phase']='completed';self.replay.cancelled=False
                with self.recognition.database() as db:db.execute('DELETE FROM plate_replay_pending')
    async def test_worker_mode_change_mid_file_invalidates(self):
        await self.prepare({'_historical_detail':True});worker=self.replay.worker;calls=0
        async def changing_worker():
            nonlocal calls
            await worker();calls+=1
            if calls==2:self.replay.worker_capabilities={}
        self.replay.worker=changing_worker;result=await self.runfile()
        self.assertEqual(result.status,'error');self.assertEqual(self.ledger(),([],0,1))
    async def test_version_write_failure_rolls_back_legacy_and_pending_delete(self):
        await self.prepare({'_historical_detail':True,'_debug_metrics':True})
        def failure(db,*args,**kwargs):
            db.execute('INSERT INTO plate_replay_versions VALUES (?,?,?,?,?)',(self.ident,self.name,plate_secondpass.DETAIL,'b'*64,'2026-10-24T00:00:00Z'))
            raise sqlite3.OperationalError('fixture marker failure')
        with patch.object(plate_secondpass,'mark_completed',side_effect=failure):result=await self.runfile()
        self.assertEqual(result.status,'error');self.assertEqual(self.ledger(),([],0,1));self.assertEqual(self.replay.state['files'],0)
    async def test_cancel_during_checkpoint_rolls_back_every_marker(self):
        await self.prepare({'_historical_detail':True,'_debug_metrics':True});mark=plate_secondpass.mark_completed
        def cancel(*args,**kwargs):
            result=mark(*args,**kwargs);self.replay.cancelled=True;return result
        with patch.object(plate_secondpass,'mark_completed',side_effect=cancel):result=await self.runfile()
        self.assertEqual(result.status,'cancelled');self.assertEqual(self.ledger(),([],0,1));self.assertEqual(self.replay.state['files'],0)
    async def test_task_cancel_propagates_without_marking_or_losing_pending(self):
        await self.prepare({'_historical_detail':True})
        async def decode(path):
            yield 0,b'frame';raise asyncio.CancelledError()
        self.replay.decode=decode
        with self.assertRaises(asyncio.CancelledError):await self.runfile()
        self.assertEqual(self.ledger(),([],0,1))
    async def test_decoder_finalizer_failure_never_completes(self):
        await self.prepare({'_historical_detail':True})
        class Decoder:
            def __init__(self):self.n=0
            def __aiter__(self):return self
            async def __anext__(self):
                self.n+=1
                if self.n>1:raise StopAsyncIteration
                return 0,b'frame'
            async def aclose(self):
                if self.n:self.n=0;raise ValueError('fixture finalizer')
        self.replay.decode=lambda path:Decoder();result=await self.runfile()
        self.assertEqual(result.status,'error');self.assertEqual(self.ledger(),([],0,1))
    async def test_migration_failure_degrades_job_without_constructor_abort(self):
        await self.prepare()
        with patch.object(plate_secondpass,'migrate',side_effect=sqlite3.OperationalError('fixture migration')):other=plate_backfill.Backfill(self.recognition)
        try:self.assertEqual(other.state['phase'],'error');self.assertTrue(other.pending_unavailable);self.assertEqual(self.ledger(),([],0,1))
        finally:other.job.close()
    async def test_partial_worker_json_never_certifies_version(self):
        await self.prepare({'_historical_detail':True});worker=self.replay.worker
        async def bad_worker():
            await worker()
            async def readline():return b'{'
            self.replay.process.stdout.readline=readline
        self.replay.worker=bad_worker;result=await self.runfile()
        self.assertEqual(result.status,'error');self.assertEqual(self.ledger(),([],0,1))
    async def test_invalid_response_schema_never_certifies_even_valid_json(self):
        for response in ({},[],{'items':None},{'items':[None]},{'items':[{}]*33}):
            with self.subTest(shape=type(response).__name__):
                await self.prepare({'_historical_detail':True});worker=self.replay.worker
                async def bad_worker():
                    await worker()
                    async def readline():return json.dumps(response).encode()
                    self.replay.process.stdout.readline=readline
                self.replay.worker=bad_worker;result=await self.runfile()
                self.assertEqual(result.status,'error');self.assertEqual(self.ledger(),([],0,1))
                self.replay.worker=worker;self.replay.state['phase']='completed';self.replay.cancelled=False
                with self.recognition.database() as db:db.execute('DELETE FROM plate_replay_pending')
    async def test_decoder_rejects_partial_jpeg_tail_even_with_exit_zero(self):
        # Exercise real decode parser with an in-memory subprocess double.
        chunks=[b'\xff\xd8complete\xff\xd9\xff\xd8partial',b'']
        class Output:
            async def read(self,n):return chunks.pop(0)
        async def wait():return 0
        async def communicate():return b'',b''
        process=SimpleNamespace(pid=123,stdout=Output(),wait=wait,communicate=communicate,returncode=0)
        self.replay.decode=plate_backfill.Backfill.decode.__get__(self.replay)
        with patch.object(plate_backfill.asyncio,'create_subprocess_exec',return_value=process),patch.object(self.replay.job,'assign'):
            with self.assertRaises(ValueError):
                async for _ in self.replay.decode(Path('fixture.mp4')):pass
