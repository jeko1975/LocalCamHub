# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Ordinary OCR permit hook fixtures only; no real camera, process, model or media."""
import asyncio
import threading
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from localcamhub_app.plates import plate_backfill
import test_plate_backfill as fixture
from localcamhub_app.plates.plate_replay_permit import PermitClosed

class Hook(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        await fixture.Replay.asyncSetUp(self);self.tasks=[]
    async def asyncTearDown(self):
        for task in self.tasks:task.cancel()
        await asyncio.gather(*self.tasks,return_exceptions=True)
        await fixture.Replay.asyncTearDown(self)
    def spawn(self,coro):
        task=asyncio.create_task(coro);self.tasks.append(task);return task
    async def call(self):return await self.replay.process_file('a'*64,'first',self.event,Path('fixture'))
    async def test_ordinary_wrapper_and_cooperative_replay_never_overlap(self):
        entered=asyncio.Event();release=asyncio.Event();order=[]
        async def ordinary(*args):
            order.append('ordinary');entered.set();await release.wait();return plate_backfill.ProcessOutcome('completed')
        self.replay._process_file=ordinary
        active=self.spawn(self.call());await entered.wait()
        async def replay():
            async with self.replay.ocr_permit.hold('replay'):order.append('replay')
        pending=self.spawn(replay());await asyncio.sleep(0);self.assertEqual(order,['ordinary'])
        release.set();await asyncio.gather(active,pending);self.assertEqual(order,['ordinary','replay'])
    async def test_same_permit_reused_and_idle_worker_preserved_on_success(self):
        permit=self.replay.ocr_permit;worker=object();self.replay.process=worker
        async def ordinary(*args):return plate_backfill.ProcessOutcome('completed')
        self.replay._process_file=ordinary
        with patch.object(plate_backfill,'stop_process') as stop:
            result=await self.call();await self.call()
            self.assertEqual(result.status,'completed');stop.assert_not_called()
        self.assertIs(self.replay.process,worker);self.assertIs(self.replay.ocr_permit,permit)
    async def test_preexisting_ordinary_lease_is_not_released_by_permit_wait(self):
        lease=self.archive.acquire_read_lease('a'*64);release=asyncio.Event();entered=asyncio.Event()
        async def replay():
            async with self.replay.ocr_permit.hold('replay'):entered.set();await release.wait()
        holder=self.spawn(replay());await entered.wait()
        async def ordinary(*args):return plate_backfill.ProcessOutcome('skipped')
        self.replay._process_file=ordinary;waiting=self.spawn(self.call());await asyncio.sleep(0)
        self.assertIn(lease,self.archive.read_leases);waiting.cancel()
        with self.assertRaises(asyncio.CancelledError):await waiting
        self.assertIn(lease,self.archive.read_leases);self.archive.release_read_lease(lease);release.set();await holder
    async def test_exception_releases_only_after_decoder_and_worker_cleanup(self):
        entered=asyncio.Event();release=asyncio.Event();stops=[];order=[]
        self.replay.decoder=SimpleNamespace(kind='decoder');self.replay.process=SimpleNamespace(kind='worker')
        async def ordinary(*args):raise RuntimeError('fixture')
        async def stop(process):
            if process is not None:
                stops.append(process.kind)
                if process.kind=='decoder':entered.set();await release.wait()
        self.replay._process_file=ordinary
        async def replay():
            async with self.replay.ocr_permit.hold('replay'):order.append('replay')
        with patch.object(plate_backfill,'stop_process',side_effect=stop):
            active=self.spawn(self.call());await entered.wait();pending=self.spawn(replay());await asyncio.sleep(0)
            self.assertEqual(order,[]);self.assertEqual(self.replay.ocr_permit.snapshot()['active'],'ordinary')
            release.set()
            with self.assertRaises(RuntimeError):await active
            await pending
        self.assertEqual(stops,['decoder','worker']);self.assertIsNone(self.replay.decoder);self.assertIsNone(self.replay.process)
    async def test_repeated_cancellation_keeps_permit_until_cleanup_done(self):
        entered=asyncio.Event();cleanup_entered=asyncio.Event();release=asyncio.Event();order=[]
        self.replay.process=SimpleNamespace(kind='worker')
        async def ordinary(*args):entered.set();await asyncio.Event().wait()
        async def stop(process):
            if process is not None:cleanup_entered.set();await release.wait();order.append('stopped')
        self.replay._process_file=ordinary
        async def replay():
            async with self.replay.ocr_permit.hold('replay'):order.append('replay')
        with patch.object(plate_backfill,'stop_process',side_effect=stop):
            active=self.spawn(self.call());await entered.wait();active.cancel();await cleanup_entered.wait()
            pending=self.spawn(replay());active.cancel();await asyncio.sleep(0);self.assertEqual(order,[])
            release.set()
            with self.assertRaises(asyncio.CancelledError):await active
            await pending
        self.assertEqual(order,['stopped','replay'])
    async def test_cancelled_outcome_cleans_worker_before_return(self):
        self.replay.process=object();stops=[]
        async def ordinary(*args):return plate_backfill.ProcessOutcome('cancelled')
        async def stop(process):stops.append(process)
        self.replay._process_file=ordinary
        with patch.object(plate_backfill,'stop_process',side_effect=stop):result=await self.call()
        self.assertEqual(result.status,'cancelled');self.assertEqual(len(stops),2);self.assertIsNone(self.replay.ocr_permit.snapshot()['active'])
    async def test_first_cancel_during_error_cleanup_terminates_queue_consumer(self):
        entered=asyncio.Event();release=asyncio.Event();self.replay.process=object();failures=[]
        async def ordinary(*args):return plate_backfill.ProcessOutcome('error',errors=1)
        async def stop(process):
            if process is not None:entered.set();await release.wait()
        self.replay._process_file=ordinary
        queue=plate_backfill.PostprocessQueue(self.archive,self.replay.process_file,lambda:False,lambda error:failures.append(type(error).__name__))
        with patch.object(plate_backfill,'stop_process',side_effect=stop):
            try:
                lease=self.archive.acquire_read_lease('a'*64)
                await queue.submit('a'*64,'first',self.event,Path('unused'),lease);await entered.wait()
                closing=self.spawn(queue.finish(cancel=True));await asyncio.sleep(0)
                self.assertFalse(closing.done());release.set();await asyncio.wait_for(asyncio.shield(closing),1)
                self.assertTrue(queue.task.cancelled());self.assertEqual(self.archive.read_leases,{});self.assertEqual(failures,[])
            finally:
                release.set();await queue.finish(cancel=True)
    async def test_cleanup_failure_closes_permit_instead_of_overlapping(self):
        self.replay.process=object()
        async def ordinary(*args):raise RuntimeError('fixture')
        async def stop(process):
            if process is not None:raise OSError('fixture cleanup')
        self.replay._process_file=ordinary
        with patch.object(plate_backfill,'stop_process',side_effect=stop):
            with self.assertRaises(OSError):await self.call()
        self.assertTrue(self.replay.ocr_permit.snapshot()['closed'])
        with self.assertRaises(PermitClosed):
            async with self.replay.ocr_permit.hold('replay'):pass
    async def test_cancelled_record_thread_drains_before_replay_even_if_it_fails(self):
        for failure in (False,True):
            with self.subTest(failure=failure):
                entered=asyncio.Event();release=threading.Event();order=[];loop=asyncio.get_running_loop()
                def record(*args):
                    loop.call_soon_threadsafe(entered.set);release.wait();order.append('record_done')
                    if failure:raise ValueError('fixture record')
                async def ordinary(*args):
                    await self.replay.record_frame('channel',[],'stamp',{})
                    return plate_backfill.ProcessOutcome('completed')
                self.replay._process_file=ordinary
                async def replay():
                    async with self.replay.ocr_permit.hold('replay'):order.append('replay')
                with patch.object(self.recognition,'record',side_effect=record):
                    active=self.spawn(self.call())
                    try:
                        await asyncio.wait_for(entered.wait(),1);active.cancel('original')
                        pending=self.spawn(replay());await asyncio.sleep(0);active.cancel('second');await asyncio.sleep(0)
                        self.assertEqual(order,[]);self.assertFalse(active.done());self.assertEqual(self.replay.ocr_permit.snapshot()['active'],'ordinary')
                    finally:release.set()
                    with self.assertRaises(asyncio.CancelledError) as error:await active
                    self.assertEqual(str(error.exception),'original');await pending
                self.assertEqual(order,['record_done','replay'])
