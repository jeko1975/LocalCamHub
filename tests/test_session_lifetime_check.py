# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""tools/session_lifetime_check.py: read-only guard and procedure on the loopback fake camera.
No camera is contacted; time is simulated."""
from pathlib import Path
import socket
import socketserver
import struct
import sys
import threading
import time
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'tools'))
from localcamhub_app.cameras.hikvision import camera_native as native  # noqa: E402
import physical_read_check as prc  # noqa: E402
import session_lifetime_check as check  # noqa: E402
from test_native_session_v2 import MAC, PASSWORD, TEST_HOST, USER, Clock, FakeCamera  # noqa: E402

_REAL_CONNECT = socket.create_connection
ROW = {'host': TEST_HOST, 'username': USER.decode(), 'password': PASSWORD.decode()}


class Sink:
    """Loopback server that records whatever reaches it (must stay empty for refused packets)."""
    def __init__(self):
        self.received = bytearray(); sink = self

        class Handler(socketserver.BaseRequestHandler):
            def handle(self):
                while True:
                    chunk = self.request.recv(4096)
                    if not chunk:
                        return
                    sink.received.extend(chunk)
        self.server = socketserver.ThreadingTCPServer(('127.0.0.1', 0), Handler); self.server.daemon_threads = True
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def connect(self, address, timeout=None, *args, **kwargs):
        return _REAL_CONNECT(('127.0.0.1', self.server.server_address[1]), timeout)

    def close(self):
        self.server.shutdown(); self.server.server_close()


class Guard(unittest.TestCase):
    def test_allowlist_is_read_only(self):
        self.assertEqual(check.ALLOWED, {0x10000, 0x10100, 0x10200, 0x20500})
        self.assertFalse(check.ALLOWED & prc.DENIED)

    def test_other_destinations_and_commands_are_refused_before_sending(self):
        sink = Sink(); log = []
        try:
            with check.guard(TEST_HOST, log, connect=sink.connect):
                with self.assertRaises(check.Refused):
                    socket.create_connection(('192.0.2.78', 8000))
                with self.assertRaises(check.Refused):
                    socket.create_connection((TEST_HOST, 80))
                sock = socket.create_connection((TEST_HOST, 8000), 2)
                for command in (0x20501, 0x30100, 0x113003):
                    with self.assertRaises(check.Refused):
                        sock.sendall(struct.pack('!4I', 16, 0x63000000, 0, command))
                with self.assertRaises(check.Refused):
                    sock.sendall(struct.pack('!4I', 16, 0x63000000, 0, 0x20500) * 2)  # two packets at once
                sock.sendall(struct.pack('!4I', 16, 0x63000000, 0, 0x20500)); sock.close()
            self.assertIs(socket.create_connection.__module__, 'socket')
            deadline = time.monotonic() + 5
            while len(sink.received) < 16 and time.monotonic() < deadline:
                time.sleep(.02)  # the sink thread reads asynchronously
        finally:
            sink.close()
        self.assertEqual(len(sink.received), 16)
        self.assertEqual([kind for kind, _ in log], ['refused', 'refused', 'refused', 'sent'])


class Procedure(unittest.TestCase):
    def run_on_fake(self, variant, **camera_options):
        clock = Clock(); log = []

        def sleep(seconds):
            clock.now += int(round(seconds))
        with FakeCamera(clock, **camera_options) as camera, check.guard(TEST_HOST, log, connect=camera.connect):
            result = check.run_variant(ROW, variant, (10, 30, 60, 300), alive_before_get=True, sleep=sleep,
                                       monotonic=lambda: float(clock.now), mac=MAC, clock=clock)
        return result, camera, log

    def test_v2_strict_keeps_one_session_on_the_fake(self):
        result, camera, log = self.run_on_fake('v2-strict')
        self.assertTrue(result['login']['ok']); self.assertEqual(result['logout'], {'sent': True, 'status': 1})
        self.assertEqual([c['at_seconds'] for c in result['checks']], [10, 30, 60, 300])
        self.assertTrue(all(c['get']['ok'] and c['alive']['status'] == 1 and c['relogins'] == 0 for c in result['checks']))
        self.assertEqual(camera.logins, 1); self.assertEqual(camera.bad_auth, 0)
        self.assertEqual({c for kind, c in log}, {0x10000, 0x10100, 0x10200, 0x20500})

    def test_v2_sdk_runs_the_background_keepalive(self):
        clock = Clock(); log = []
        with FakeCamera(clock) as camera, check.guard(TEST_HOST, log, connect=camera.connect):
            result = check.run_variant(ROW, 'v2-sdk', (1, 2), sleep=lambda s: time.sleep(.2), keepalive_interval=0.05,
                                       mac=MAC, clock=clock)
        self.assertTrue(all(c['get']['ok'] for c in result['checks']))
        self.assertGreaterEqual(result['keepalive']['beats'], 1); self.assertEqual(camera.bad_auth, 0)
        self.assertIn(0x10200, {c for _, c in log})

    def test_v2_counts_relogins(self):
        result, camera, _ = self.run_on_fake('v2', statuses={0x20500: [151]})
        self.assertTrue(all(c['get']['ok'] for c in result['checks']))
        self.assertEqual([c['relogins'] for c in result['checks']], [1, 1, 1, 1]); self.assertEqual(camera.logins, 2)

    def test_v2_strict_reports_the_status(self):
        result, camera, _ = self.run_on_fake('v2-strict', statuses={0x20500: [151]})
        self.assertEqual(result['checks'][0]['get']['status'], 151); self.assertFalse(result['checks'][0]['get']['ok'])
        self.assertTrue(result['checks'][1]['get']['ok']); self.assertEqual(camera.logins, 1)

    def test_login_failure_is_recorded_not_raised(self):
        result, camera, _ = self.run_on_fake('native')  # the fake speaks only the ...0101 form
        self.assertIn('error', result['login']); self.assertEqual(result['checks'], [])

    def test_main_needs_go_ahead_and_an_output_outside_the_repository(self):
        with self.assertRaises(SystemExit):
            check.main(['--ini', 'x.ini', '--camera', 'c', '--output', str(Path.cwd() / 'out.json')])
        with self.assertRaises(SystemExit) as raised:
            check.main(['--ini', 'x.ini', '--camera', 'c', '--output', str(ROOT / 'out.json'), '--owner-go-ahead'])
        self.assertIn('outside the repository', str(raised.exception))


class NativeTimed(unittest.TestCase):
    """native-timed (R1) against the native ...0001 fake with a 5 s tolerance on the word."""
    def run_native(self, variant):
        import native_control_test_support as support
        from unittest import mock
        now = [1000.0]; log = []

        def sleep(seconds):
            now[0] += seconds
        with support.FakeCamera(blobs={0x20500: struct.pack('!6I', 2026, 11, 27, 10, 0, 0)}) as camera, check.guard(support.TEST_HOST, log, connect=camera.connect), \
                mock.patch.object(native, 'tick_seconds', lambda: int(now[0])):
            camera.clock = lambda: now[0]
            result = check.run_variant(support.ROW, variant, (10, 30, 60, 300), sleep=sleep, monotonic=lambda: now[0])
        return result, camera

    def test_native_timed_keeps_the_session(self):
        result, camera = self.run_native('native-timed')
        self.assertTrue(result['login']['ok'])
        self.assertEqual([c['get']['status'] for c in result['checks']], [1, 1, 1, 1])
        self.assertEqual([c['auth_elapsed_seconds'] for c in result['checks']], [10, 30, 60, 300])
        self.assertEqual(result['logout'], {'sent': True, 'status': 1}); self.assertEqual(camera.late_auth, 0)

    def test_native_frozen_baseline_gets_151_like_the_cameras(self):
        result, camera = self.run_native('native')
        self.assertEqual([c['get']['status'] for c in result['checks']], [151, 151, 151, 151])
        self.assertEqual(result['logout']['status'], 151)  # recorded, not raised (R5)

    def test_variants(self):
        self.assertIn('native-timed', check.VARIANTS); self.assertNotIn('native-hold', check.VARIANTS)
        self.assertFalse(check.make_session(ROW, 'native').timed_auth)
        self.assertFalse(check.make_session(ROW, 'native-keepsock').timed_auth)
        self.assertTrue(check.make_session(ROW, 'native-timed').timed_auth)


class KeepLoginSocket(unittest.TestCase):
    """native-keepsock / native-onesock keep the login connection open until close()."""
    def run_wires(self, variant):
        from unittest import mock
        opened = []
        class FakeWire:
            def __init__(self, host, deadline, stop=None, idle=8):
                self.closed = False; self.deadline = deadline; self.idle = idle; self.last = 0; opened.append(self)
            def close(self): self.closed = True
        session = check.make_session(ROW, variant)
        with mock.patch.object(check.native, 'Wire', FakeWire):
            with session.wire() as login: pass
            self.assertFalse(login.closed)
            with session.wire() as later: pass
            return session, login, later, opened

    def test_keepsock_uses_new_connections_and_keeps_the_login_one(self):
        session, login, later, opened = self.run_wires('native-keepsock')
        self.assertIsNot(later, login); self.assertTrue(later.closed); self.assertFalse(login.closed)
        self.assertEqual(len(opened), 2)

    def test_onesock_reuses_the_login_connection(self):
        session, login, later, opened = self.run_wires('native-onesock')
        self.assertIs(later, login); self.assertFalse(login.closed); self.assertEqual(len(opened), 1)

    def test_both_variants_are_accepted(self):
        self.assertIn('native-keepsock', check.VARIANTS); self.assertIn('native-onesock', check.VARIANTS)


if __name__ == '__main__':
    unittest.main()
