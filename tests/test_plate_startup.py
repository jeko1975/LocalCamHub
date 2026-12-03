# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""The first expiry/GC must finish before the application exposes its ready context."""
import asyncio
from pathlib import Path
import tempfile
import threading
from types import SimpleNamespace
import unittest

from aiohttp import web
from localcamhub_app.plates import plate_recognition


class PlateStartupTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp=tempfile.TemporaryDirectory();self.base=Path(self.temp.name)
        self.app=web.Application()
        self.service=plate_recognition.install(self.app,self.base,lambda:{},lambda *args:None,SimpleNamespace(),lambda path:None)
        self.iterator=None
    async def asyncTearDown(self):
        if self.iterator is not None:await self.iterator.aclose()
        self.service.job.close();self.service.backfill.job.close();self.temp.cleanup()

    async def test_context_cannot_yield_ready_until_cleanup_and_gc_finish_and_run_does_not_repeat_them(self):
        entered=threading.Event();release=threading.Event();calls=[]
        def cleanup():
            calls.append('cleanup');entered.set()
            if not release.wait(3):raise AssertionError('Test did not release cleanup')
        async def gc():calls.append('gc')
        self.service.cleanup=cleanup;self.service.history_admin.collect_media_async=gc
        self.iterator=self.app.cleanup_ctx[-1](self.app)
        ready=asyncio.create_task(self.iterator.__anext__())
        try:
            self.assertTrue(await asyncio.to_thread(entered.wait,2));self.assertFalse(ready.done())
            self.assertEqual(calls,['cleanup']);release.set();await ready
            for _ in range(5):await asyncio.sleep(0)
            self.assertEqual(calls,['cleanup','gc'])
            self.assertIsNotNone(self.service.startup_at)
        finally:
            release.set()
            if not ready.done():ready.cancel()
            await asyncio.gather(ready,return_exceptions=True)

    async def test_standalone_run_uses_the_same_first_cleanup_gate(self):
        calls=[];desired=asyncio.Event()
        self.service.cleanup=lambda:calls.append('cleanup')
        async def gc():calls.append('gc')
        def selection():desired.set();return {}
        self.service.history_admin.collect_media_async=gc;self.service.desired=selection
        task=asyncio.create_task(self.service.run())
        try:
            await asyncio.wait_for(desired.wait(),2);self.assertEqual(calls,['cleanup','gc'])
        finally:
            task.cancel();await asyncio.gather(task,return_exceptions=True)

    async def test_cancelled_startup_drains_the_unlink_thread_before_it_exits(self):
        entered=threading.Event();release=threading.Event();finished=[]
        def cleanup():
            entered.set()
            if not release.wait(3):raise AssertionError('Test did not release cleanup')
            finished.append(True)
        self.service.cleanup=cleanup
        task=asyncio.create_task(self.service.startup())
        try:
            self.assertTrue(await asyncio.to_thread(entered.wait,2));task.cancel();await asyncio.sleep(0)
            self.assertFalse(task.done());release.set()
            with self.assertRaises(asyncio.CancelledError):await task
            self.assertEqual(finished,[True]);self.assertIsNone(self.service.startup_at)
        finally:
            release.set();await asyncio.gather(task,return_exceptions=True)

    async def test_concurrent_startup_callers_perform_exactly_one_maintenance_pass(self):
        calls=[]
        self.service.cleanup=lambda:calls.append('cleanup')
        async def gc():calls.append('gc');await asyncio.sleep(0)
        self.service.history_admin.collect_media_async=gc
        await asyncio.gather(self.service.startup(),self.service.startup())
        self.assertEqual(calls,['cleanup','gc'])


if __name__=='__main__':unittest.main()
