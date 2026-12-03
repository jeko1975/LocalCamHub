"""A cancelled publisher must keep its completed segment without orphaning a lease."""
import asyncio
from contextlib import contextmanager
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch

from localcamhub_app.cameras import stream_recordings as streams


class FakeJob:
    def assign(self, pid):
        pass

    def close(self):
        pass


class FinishedProcess:
    def __init__(self, payload):
        self.stdout = self
        self.payload = payload
        self.pid = 1
        self.returncode = 0

    async def read(self, size):
        result, self.payload = self.payload, b''
        return result

    async def wait(self):
        return 0

    async def communicate(self):
        return b'', b''


class SlowArchive:
    def __init__(self, directory):
        self.base = Path(directory)
        (self.base / 'ffmpeg.exe').write_bytes(b'fake executable; never started')
        self.stop = threading.Event()
        self.config = {
            'directory': str(self.base), 'live_format': 'mp4',
            'live_motion_cameras': ['cam-ip-fixture-1'],
            'live_motion_sensitivity': 60, 'live_motion_padding': 15,
        }
        self.motion_revision = 0
        self.finish_entered = threading.Event()
        self.finish_continue = threading.Event()
        self.leases = {}
        self.reservations = {}
        self.published = []

    def prepare_directory(self, config, cleanup):
        return self.base

    def reserve_space(self, root, ident, amount, *, kind):
        self.reservations[ident] = amount
        return amount

    def release_space(self, ident):
        self.reservations.pop(ident, None)

    def owned_path(self, root, relative):
        return root / relative

    @contextmanager
    def database(self):
        yield object()

    def finish_file(self, db, root, ident, camera, start, end, temp, relative,
                    size, lens, *, lease=False):
        self.finish_entered.set()
        if not self.finish_continue.wait(3):
            raise AssertionError('Test did not release finalization')
        target = root / relative
        temp.replace(target)
        self.published.append(target)
        self.release_space(ident)
        if lease:
            token = 'synthetic-finished-lease'
            self.leases[token] = ident
            return token

    def release_read_lease(self, token):
        self.leases.pop(token, None)


class CaptureCancellationTests(unittest.IsolatedAsyncioTestCase):
    async def test_cancellation_during_threaded_finalization_releases_late_lease_and_keeps_video(self):
        payload = b'x' * 4096
        with tempfile.TemporaryDirectory() as directory:
            archive = SlowArchive(directory)
            process = FinishedProcess(payload)

            async def create_process(*args, **kwargs):
                return process

            with patch.object(streams, 'KillJob', FakeJob), \
                 patch.object(streams, 'command', return_value=['synthetic-no-process']), \
                 patch.object(streams, 'input_url', return_value='synthetic-no-camera'), \
                 patch.object(streams.asyncio, 'create_subprocess_exec', create_process):
                recorder = streams.Recorder(archive)
                task = asyncio.create_task(recorder.capture('cam-ip-fixture-1', {'row': {'label': 'Fixture'}}))
                try:
                    entered = await asyncio.wait_for(asyncio.to_thread(archive.finish_entered.wait, 2), 3)
                    self.assertTrue(entered, 'Finalization must be running before cancellation')
                    task.cancel()
                    await asyncio.sleep(0)
                    self.assertFalse(task.done(), 'Cancellation must await the still-running publishing thread')
                    archive.finish_continue.set()
                    with self.assertRaises(asyncio.CancelledError):
                        await asyncio.wait_for(task, 3)
                    self.assertEqual(len(archive.published), 1)
                    self.assertEqual(archive.published[0].read_bytes(), payload)
                    self.assertEqual(archive.leases, {}, 'A token created after cancellation must be released')
                    self.assertEqual(archive.reservations, {})
                    self.assertTrue(recorder.motion.queue.empty(), 'Cancelled captures must not enqueue pruning')
                finally:
                    archive.finish_continue.set()
                    if not task.done():
                        task.cancel()
                    await asyncio.gather(task, return_exceptions=True)
                    recorder.job.close()


if __name__ == '__main__':
    unittest.main()
