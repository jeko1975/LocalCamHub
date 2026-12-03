# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Deterministic asyncio doubles only. No SQLite, media, model, SDK or network."""
import asyncio
from contextlib import contextmanager
import unittest
from localcamhub_app.plates.plate_replay_permit import HistoricalPermit,PermitBusy,PermitClosed

class Permit(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):self.permit=HistoricalPermit();self.tasks=[]
    async def asyncTearDown(self):
        for task in self.tasks:task.cancel()
        await asyncio.gather(*self.tasks,return_exceptions=True)
    def spawn(self,coro):
        task=asyncio.create_task(coro);self.tasks.append(task);return task
    async def job(self,label,kind,order,release=None):
        async with self.permit.hold(kind):
            order.append(label)
            if release is not None:await release.wait()
    async def tick(self):await asyncio.sleep(0)
    async def test_single_holder_and_fifo_within_each_class(self):
        order=[];release=asyncio.Event()
        first=self.spawn(self.job('one','ordinary',order,release));await self.tick()
        rest=[self.spawn(self.job(str(n),'ordinary',order)) for n in range(5)];await self.tick()
        self.assertEqual(order,['one']);self.assertEqual(self.permit.snapshot()['ordinary_waiting'],5)
        release.set();await asyncio.gather(first,*rest);self.assertEqual(order,['one',*map(str,range(5))]);self.assertIsNone(self.permit.snapshot()['active'])
    async def test_new_ordinary_has_priority_over_older_waiting_replay(self):
        order=[];release=asyncio.Event()
        active=self.spawn(self.job('active','replay',order,release));await self.tick()
        replay=self.spawn(self.job('replay','replay',order));await self.tick()
        ordinary=self.spawn(self.job('new','ordinary',order));await self.tick()
        self.assertEqual(order,['active']);release.set();await asyncio.gather(active,replay,ordinary);self.assertEqual(order,['active','new','replay'])
    async def test_cancel_waiter_removes_it_without_affecting_holder(self):
        order=[];release=asyncio.Event();active=self.spawn(self.job('active','ordinary',order,release));await self.tick()
        waiting=self.spawn(self.job('cancelled','replay',order));await self.tick();waiting.cancel()
        with self.assertRaises(asyncio.CancelledError):await waiting
        self.assertEqual(self.permit.snapshot()['replay_waiting'],0);self.assertEqual(self.permit.snapshot()['active'],'ordinary')
        release.set();await active;self.assertEqual(order,['active'])
    async def test_cancel_immediately_after_grant_does_not_leak_permit(self):
        release=asyncio.Event();order=[];waiting=None
        async def holder():
            async with self.permit.hold('ordinary'):await release.wait()
            # Release dispatches synchronously; cancel waiter before yielding.
            waiting.cancel()
        active=self.spawn(holder());await self.tick()
        waiting=self.spawn(self.job('never','replay',order));await self.tick()
        release.set();await active
        with self.assertRaises(asyncio.CancelledError):await waiting
        self.assertEqual(order,[])
        async with self.permit.hold('ordinary'):pass
        self.assertIsNone(self.permit.snapshot()['active'])
    async def test_cancel_holder_releases_before_next_enters(self):
        order=[];release=asyncio.Event();holder=self.spawn(self.job('active','replay',order,release));await self.tick()
        nextjob=self.spawn(self.job('next','ordinary',order));await self.tick();holder.cancel()
        with self.assertRaises(asyncio.CancelledError):await holder
        await nextjob;self.assertEqual(order,['active','next'])
    async def test_body_baseexception_releases(self):
        class Fatal(BaseException):pass
        with self.assertRaises(Fatal):
            async with self.permit.hold('ordinary'):raise Fatal()
        async with self.permit.hold('replay'):pass
        self.assertIsNone(self.permit.snapshot()['active'])
    async def test_timeout_waiter_releases_queued_ticket(self):
        order=[];release=asyncio.Event();holder=self.spawn(self.job('holder','ordinary',order,release));await self.tick()
        with self.assertRaises(TimeoutError):
            async with asyncio.timeout(.01):
                async with self.permit.hold('replay'):self.fail('entered')
        self.assertEqual(self.permit.snapshot()['replay_waiting'],0);release.set();await holder
    async def test_replay_never_acquires_lease_while_waiting(self):
        lease=[];order=[];release=asyncio.Event();holder=self.spawn(self.job('holder','ordinary',order,release));await self.tick()
        @contextmanager
        def factory():
            lease.append('acquire')
            try:yield 'path'
            finally:lease.append('release')
        async def replay():
            async with self.permit.replay_file(factory,lambda:True) as path:self.assertEqual(path,'path')
        task=self.spawn(replay());await self.tick();self.assertEqual(lease,[])
        release.set();await asyncio.gather(holder,task);self.assertEqual(lease,['acquire','release'])
    async def test_cancel_waiting_replay_never_calls_lease_or_recheck(self):
        order=[];release=asyncio.Event();holder=self.spawn(self.job('holder','ordinary',order,release));await self.tick();calls=[]
        async def replay():
            async with self.permit.replay_file(lambda:calls.append('lease'),lambda:calls.append('check')):pass
        task=self.spawn(replay());await self.tick();task.cancel()
        with self.assertRaises(asyncio.CancelledError):await task
        self.assertEqual(calls,[]);release.set();await holder
    async def test_failed_revalidation_acquires_no_lease(self):
        calls=[]
        with self.assertRaises(ValueError):
            async with self.permit.replay_file(lambda:calls.append('lease'),lambda:False):pass
        self.assertEqual(calls,[]);self.assertIsNone(self.permit.snapshot()['active'])
    async def test_revalidation_exception_releases_and_never_leases(self):
        calls=[]
        def recheck():raise OSError('fixture recheck')
        with self.assertRaises(OSError):
            async with self.permit.replay_file(lambda:calls.append('lease'),recheck):pass
        self.assertEqual(calls,[]);self.assertIsNone(self.permit.snapshot()['active'])
    async def test_lease_enter_exception_releases_permit(self):
        @contextmanager
        def factory():
            raise OSError('fixture enter')
            yield
        with self.assertRaises(OSError):
            async with self.permit.replay_file(factory,lambda:True):pass
        self.assertIsNone(self.permit.snapshot()['active'])
    async def test_async_recheck_is_rejected_and_closed_without_running(self):
        calls=[]
        async def recheck():calls.append('ran');return True
        with self.assertRaises(ValueError):
            async with self.permit.replay_file(lambda:calls.append('lease'),recheck):pass
        self.assertEqual(calls,[]);self.assertIsNone(self.permit.snapshot()['active'])
    async def test_async_lease_factory_is_rejected_and_closed(self):
        calls=[]
        async def factory():calls.append('ran')
        with self.assertRaises(ValueError):
            async with self.permit.replay_file(factory,lambda:True):pass
        self.assertEqual(calls,[]);self.assertIsNone(self.permit.snapshot()['active'])
    async def test_wrong_loop_is_rejected_without_state_change(self):
        before=self.permit.snapshot()
        async def wrong():
            with self.assertRaises(RuntimeError):
                async with self.permit.hold('replay'):pass
        await asyncio.to_thread(lambda:asyncio.run(wrong()))
        self.assertEqual(self.permit.snapshot(),before)
    async def test_failed_lease_exit_releases_permit(self):
        @contextmanager
        def factory():
            yield 'path';raise OSError('fixture exit')
        with self.assertRaises(OSError):
            async with self.permit.replay_file(factory,lambda:True):pass
        self.assertIsNone(self.permit.snapshot()['active'])
    async def test_close_rejects_queue_and_new_work_but_keeps_holder(self):
        order=[];release=asyncio.Event();holder=self.spawn(self.job('holder','ordinary',order,release));await self.tick()
        waiters=[self.spawn(self.job(kind,kind,order)) for kind in ('ordinary','replay')];await self.tick();self.permit.close()
        for task in waiters:
            with self.assertRaises(PermitClosed):await task
        self.assertEqual(self.permit.snapshot()['active'],'ordinary')
        with self.assertRaises(PermitClosed):
            async with self.permit.hold('replay'):pass
        release.set();await holder;self.assertIsNone(self.permit.snapshot()['active'])
    async def test_nonreentrant_and_invalid_kind_fail_without_queue_mutation(self):
        async with self.permit.hold('ordinary'):
            with self.assertRaises(RuntimeError):
                async with self.permit.hold('replay'):pass
        with self.assertRaises(ValueError):
            async with self.permit.hold('other'):pass
        self.assertEqual(self.permit.snapshot()['ordinary_waiting'],0)
    async def test_bounded_replay_queue_cannot_fill_ordinary_slots(self):
        self.permit=HistoricalPermit(1);order=[];release=asyncio.Event();holder=self.spawn(self.job('holder','ordinary',order,release));await self.tick()
        replay=self.spawn(self.job('replay','replay',order));await self.tick()
        async def overflow():
            async with self.permit.hold('replay'):pass
        with self.assertRaises(PermitBusy):await self.spawn(overflow())
        ordinary=self.spawn(self.job('new','ordinary',order));await self.tick();release.set();await asyncio.gather(holder,replay,ordinary);self.assertEqual(order,['holder','new','replay'])
