# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""camera_native_session_v2 / camera_native_auth_sdk: the SDK's ...0101 session form on a
loopback fake camera, against the bench capture. No DLL, no real camera."""
import hashlib
import hmac
import json
from pathlib import Path
import socket
import socketserver
import struct
import threading
import time
import unittest
from unittest.mock import patch
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import padding
from localcamhub_app.cameras.hikvision import camera_native as native
from localcamhub_app.cameras.hikvision import camera_native_auth_sdk as auth_sdk
from localcamhub_app.cameras.hikvision import camera_native_keepalive as keepalive
from localcamhub_app.cameras.hikvision import camera_native_runtime as rt
from localcamhub_app.cameras.hikvision import camera_native_session_api as api
from localcamhub_app.cameras.hikvision import camera_native_session_v2 as v2

FIXTURE = json.loads((Path(__file__).resolve().parent / 'fixtures' / 'test_session_lifetime_sdk_fixtures.json').read_text(encoding='utf-8'))
TEST_HOST = '192.0.2.77'
CHALLENGE = b'0123456789abcdef'
SALT = b'5a' * 32
BASE = 0x5A5A0001
MAC = bytes.fromhex('020000a1b2c3')  # synthetic, locally administered
USER, PASSWORD = b'synthetic', b'synthetic-only'
_CONNECT = socket.create_connection


def frame(word, status, payload=b'', returned=0):
    return struct.pack('!4I', 16 + len(payload), word, status, returned) + payload


def info(session_id, count=1):
    data = bytearray(252); data[:4] = session_id; data[53] = count; data[54] = 1
    return bytes(data)


class Clock:
    def __init__(self):
        self.now = 1000

    def __call__(self):
        return self.now


class FakeCamera:
    """Speaks the ...0101 login and checks every auth word with the measured SDK formula."""

    def __init__(self, clock, *, statuses=None, alive_words=(), fail_relogin=False, replies=None, bad_layout_from=None):
        self.clock = clock; self.statuses = dict(statuses or {}); self.alive_words = list(alive_words)
        self.replies = dict(replies or {}); self.bad_layout_from = bad_layout_from
        self.fail_relogin = fail_relogin; self.lock = threading.Lock(); self.log = []; self.logins = 0
        self.sessions = {}; self.bad_auth = 0
        camera = self

        class Handler(socketserver.BaseRequestHandler):
            def handle(self):
                camera._serve(self.request)

        class Server(socketserver.ThreadingTCPServer):
            daemon_threads = True; allow_reuse_address = False
        self.server = Server(('127.0.0.1', 0), Handler); self.port = self.server.server_address[1]

    def __enter__(self):
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self._patch = patch.object(native.socket, 'create_connection', self.connect); self._patch.start(); return self

    def __exit__(self, *args):
        self._patch.stop(); self.server.shutdown(); self.server.server_close()

    def connect(self, address, timeout=None, *args, **kwargs):
        if tuple(address) != (TEST_HOST, 8000):
            raise AssertionError('Destinazione non sintetica bloccata.')
        return _CONNECT(('127.0.0.1', self.port), timeout)

    @staticmethod
    def _exact(sock, count):
        data = bytearray()
        while len(data) < count:
            chunk = sock.recv(count - len(data))
            if not chunk:
                return None
            data.extend(chunk)
        return bytes(data)

    def _serve(self, sock):
        sock.settimeout(10); state = {}
        try:
            while True:
                header = self._exact(sock, 16)
                if header is None:
                    return
                size, _, auth, command = struct.unpack('!4I', header)
                payload = self._exact(sock, size - 16) if size > 16 else b''
                with self.lock:
                    self.log.append((command, header + payload))
                reply = self._login(state, payload) if command == 0x10000 else self._command(auth, command, payload)
                if reply is None:
                    return
                sock.sendall(reply)
        except OSError:
            return

    def _login(self, state, payload):
        if 'user' not in state:
            if payload[:8] != v2.LOGIN_PREFIX or payload[18:20] != v2.LOGIN_SUFFIX:
                return frame(0, 23)
            with self.lock:
                self.logins += 1; number = self.logins
            if self.fail_relogin and number > 1:
                return None
            state.update(user=payload[20:68].rstrip(b'\0'), prefix=payload[:20], mac=payload[12:18], number=number)
            key = serialization.load_der_public_key(payload[68:])
            return frame(BASE + number - 1, 0x01000063, key.encrypt(CHALLENGE, padding.PKCS1v15()) + SALT)
        if payload[:20] != state['prefix']:
            return frame(0, 23)
        digest = hashlib.sha256(state['user'] + SALT + PASSWORD).hexdigest().encode()
        if payload[20:52] != hmac.new(CHALLENGE, state['user'], hashlib.md5).digest().ljust(32, b'\0') or \
                payload[52:68] != hmac.new(CHALLENGE, digest, hashlib.md5).digest():
            return frame(1, 1, bytes(252), 0x05000000)
        session_id = bytes((0x10, 0x20, 0x30, state['number']))
        with self.lock:
            self.sessions[session_id] = {'base': BASE + state['number'] - 1, 'tick': self.clock(), 'seed': 0, 'mac': state['mac']}
        bad = self.bad_layout_from is not None and state['number'] >= self.bad_layout_from
        return frame(12345678, 1, info(session_id, 9 if bad else 1), 0x05000000)

    def _command(self, auth, command, payload):
        session_id, mac = payload[4:8], payload[8:14]
        with self.lock:
            session = self.sessions.get(session_id)
        expected = None if session is None or mac != session['mac'] else auth_sdk.sdk_auth_word(
            session_id, command, CHALLENGE, mac, session['base'], self.clock() - session['tick'], session['seed'])
        if auth != expected:
            with self.lock:
                self.bad_auth += 1
            return frame(0, 151)
        queue = self.statuses.get(command)
        if queue:
            return frame(0, queue.pop(0))
        if command in self.replies:
            return self.replies[command]
        if command == 0x10200:
            word = self.alive_words.pop(0) if self.alive_words else 0
            session['seed'] = word
            return frame(word, 1)
        if command == 0x10100:
            with self.lock:
                self.sessions.pop(session_id, None)
        return frame(1, 1, struct.pack('!6I', 2026, 11, 27, 10, 0, 0)) if command == 0x20500 else frame(1, 1)

    def sequence(self):
        with self.lock:
            out = ['login' if c == 0x10000 else '%#x@%s' % (c, p[20:24].hex()) for c, p in self.log]
        return [item for index, item in enumerate(out) if not (item == 'login' and index and out[index - 1] == 'login')]


def session(clock, **kwargs):
    item = v2.SessionV2({'host': TEST_HOST, 'username': USER.decode(), 'password': PASSWORD.decode()}, mac=MAC, clock=clock, **kwargs)
    return item


def get_time(item):
    with item.wire() as wire:
        wire.send(item.command(0x20500)); return wire.frame()


def alive(item):
    with item.wire() as wire:
        wire.send(item.command(0x10200)); return wire.frame()


class AuthWordVersusSdk(unittest.TestCase):
    def test_formula_reproduces_every_bench_sample(self):
        samples = FIXTURE['formula']['samples_null_session']
        self.assertGreaterEqual(len(samples), 20)
        self.assertEqual(FIXTURE['formula']['mismatched'], 0)
        self.assertTrue({s['seed'] for s in samples} - {0}, 'samples must include alive-reply seeds')
        for sample in samples:
            with self.subTest(sample=sample):
                word = auth_sdk.sdk_auth_word(b'\0\0\0\0', sample['command'], bytes.fromhex(sample['challenge']), MAC,
                                              sample['base'], sample['elapsed'], sample['seed'])
                self.assertEqual(word, sample['auth'])  # null session: the MAC does not enter

    def test_mask_term(self):
        self.assertEqual(auth_sdk.auth_mask(0, MAC), 0)
        self.assertEqual(auth_sdk.auth_mask(0xFFFFFFFF, MAC), sum(MAC[:5]) + (MAC[5] & 0x7F))
        self.assertEqual(auth_sdk.auth_mask(0x01020304, bytes(6)), 0)
        with self.assertRaises(ValueError):
            auth_sdk.auth_mask(1, b'\0' * 5)

    def test_time_and_base_are_additive(self):
        word = auth_sdk.sdk_auth_word(b'\1\2\3\4', 0x20500, CHALLENGE, MAC, BASE, 0)
        self.assertEqual(auth_sdk.sdk_auth_word(b'\1\2\3\4', 0x20500, CHALLENGE, MAC, BASE, 7), (word + 7) & 0xFFFFFFFF)
        self.assertEqual(auth_sdk.sdk_auth_word(b'\1\2\3\4', 0x20500, CHALLENGE, MAC, 0xFFFFFFFF, 1), (word - BASE) & 0xFFFFFFFF)
        with self.assertRaises(ValueError):
            auth_sdk.sdk_auth_word(b'\1\2\3', 0x20500, CHALLENGE, MAC, BASE, 0)


class BenchCapture(unittest.TestCase):
    def test_session_v2_was_byte_identical_on_the_bench(self):
        identity = dict(FIXTURE['identity']); identity.pop('attempts')
        self.assertTrue(identity and all(identity.values()), identity)

    def test_relogin_sequences_matched_the_sdk(self):
        for name, outcome in FIXTURE['relogin'].items():
            if 'native' in outcome:
                with self.subTest(case=name):
                    self.assertTrue(outcome['same_sequence'])
        self.assertEqual(FIXTURE['relogin']['logout_151']['sdk']['sequence'], ['0x10100@10203001'])


class LoginAndRequests(unittest.TestCase):
    def test_login_form_and_request_header(self):
        clock = Clock()
        with FakeCamera(clock) as camera:
            item = session(clock).login(); item.deadline = float('inf')
            self.assertEqual(get_time(item)[1], 1)
            clock.now += 9  # the auth word must follow the elapsed tick seconds
            self.assertEqual(get_time(item)[1], 1)
            item.close()
            login = camera.log[0][1]
            self.assertEqual(login[16:24], v2.LOGIN_PREFIX); self.assertEqual(login[24:28], bytes((1, 0, 0, 127)))
            self.assertEqual(login[28:34], MAC); self.assertEqual(login[34:36], b'\x6f\x00')
            request = camera.log[2][1]
            self.assertEqual(request[4:8], b'\x63\0\0\0'); self.assertEqual(request[24:30], MAC); self.assertEqual(request[30:32], b'\0\0')
            self.assertEqual(camera.bad_auth, 0)
            self.assertEqual(camera.sequence(), ['login', '0x20500@10203001', '0x20500@10203001', '0x10100@10203001'])

    def test_a_frozen_auth_word_is_refused_like_the_camera_does(self):
        clock = Clock()
        with FakeCamera(clock) as camera:
            item = session(clock, relogin=False).login(); item.deadline = float('inf')
            packet = item.command(0x20500); clock.now += 6
            with item.wire() as wire:
                wire.send(packet); self.assertEqual(wire.frame()[1], 151)
            item.close()

    def test_alive_reply_word_becomes_the_seed(self):
        clock = Clock()
        with FakeCamera(clock, alive_words=[77, 0, 0x80000000]) as camera:
            item = session(clock).login(); item.deadline = float('inf')
            for expected in (77, 0, 0x80000000):
                self.assertEqual(alive(item)[1], 1); self.assertEqual(item.auth_seed, expected)
                self.assertEqual(get_time(item)[1], 1)  # signed with the new seed
            item.close()
            self.assertEqual(camera.bad_auth, 0)

    def test_get_and_status_replies_do_not_move_the_seed(self):
        clock = Clock()
        with FakeCamera(clock, statuses={0x10200: [23]}) as camera:
            item = session(clock).login(); item.deadline = float('inf')
            self.assertEqual(alive(item)[1], 23); self.assertEqual(get_time(item)[1], 1)
            self.assertEqual(item.auth_seed, 0); item.close()
            self.assertEqual(camera.bad_auth, 0)

    def test_session_api_factory(self):
        clock = Clock()
        with FakeCamera(clock, alive_words=[5]):
            runtime = rt.Runtime(); runtime.init()
            sessions = api.SessionApi(runtime, session_factory=lambda row, **kw: v2.SessionV2(row, mac=MAC, clock=clock, **kw))
            uid = sessions.login_v40(TEST_HOST, USER.decode(), PASSWORD.decode())
            self.assertGreaterEqual(uid, 0)
            clock.now += 120
            self.assertTrue(sessions.test_alive(uid))
            self.assertEqual(sessions.session(uid).auth_seed, 5)
            self.assertTrue(sessions.logout(uid))


class Relogin(unittest.TestCase):
    def test_one_refusal_relogs_and_resends(self):
        for status in (151, 30, 34):
            clock = Clock()
            with self.subTest(status=status), FakeCamera(clock, statuses={0x20500: [status]}) as camera:
                item = session(clock).login(); item.deadline = float('inf')
                self.assertEqual(get_time(item)[1], 1); item.close()
                # the replaced session is logged out before the resend (not done by the SDK)
                self.assertEqual(camera.sequence(), ['login', '0x20500@10203001', 'login', '0x10100@10203001',
                                                     '0x20500@10203002', '0x10100@10203002'])
                self.assertEqual(item.relogins, 1); self.assertEqual(item.released, [True])
                self.assertEqual(camera.sessions, {})

    def test_three_attempts_then_the_status(self):
        clock = Clock()
        with FakeCamera(clock, statuses={0x20500: [151] * 5}) as camera:
            item = session(clock).login(); item.deadline = float('inf')
            self.assertEqual(get_time(item)[1], 151); item.close()
            self.assertEqual(camera.sequence(), ['login', '0x20500@10203001', 'login', '0x10100@10203001', '0x20500@10203002',
                                                 'login', '0x10100@10203002', '0x20500@10203003', 'login', '0x10100@10203003',
                                                 '0x10100@10203004'])
            self.assertEqual(camera.sessions, {})

    def test_alive_relogs_once_and_reports_alive(self):
        clock = Clock()
        with FakeCamera(clock, statuses={0x10200: [151]}) as camera:
            item = session(clock).login(); item.deadline = float('inf')
            self.assertEqual(alive(item)[1], 1); item.close()
            self.assertEqual(camera.sequence(), ['login', '0x10200@10203001', 'login', '0x10100@10203001', '0x10100@10203002'])

    def test_logout_never_relogs(self):
        clock = Clock()
        with FakeCamera(clock, statuses={0x10100: [151]}) as camera:
            item = session(clock).login(); item.close()
            self.assertEqual(camera.sequence(), ['login', '0x10100@10203001'])

    def test_failed_relogin_keeps_the_old_session(self):
        clock = Clock()
        with FakeCamera(clock, statuses={0x20500: [151]}, fail_relogin=True) as camera:
            item = session(clock).login(); item.deadline = float('inf')
            with self.assertRaises(native.NativeError):
                get_time(item)
            self.assertEqual(item.session_id, bytes((0x10, 0x20, 0x30, 1)))
            self.assertEqual(get_time(item)[1], 1); item.close()

    def test_relogin_can_be_disabled(self):
        clock = Clock()
        with FakeCamera(clock, statuses={0x20500: [151]}) as camera:
            item = session(clock, relogin=False).login(); item.deadline = float('inf')
            self.assertEqual(get_time(item)[1], 151); item.close()
            self.assertEqual(camera.sequence(), ['login', '0x20500@10203001', '0x10100@10203001'])


class ReloginLifecycle(unittest.TestCase):
    def test_login_after_close_re_enables_relogin(self):
        clock = Clock()
        with FakeCamera(clock, statuses={0x20500: [151]}) as camera:
            item = session(clock).login(); item.close()
            self.assertFalse(item.auto_relogin)  # a logout never re-logs in
            item.login(); item.deadline = float('inf')
            self.assertTrue(item.auto_relogin)
            self.assertEqual(get_time(item)[1], 1); self.assertEqual(item.relogins, 1)
            item.close()
            self.assertEqual(camera.sessions, {})

    def test_disabled_relogin_stays_disabled_across_login(self):
        clock = Clock()
        with FakeCamera(clock):
            item = session(clock, relogin=False).login(); item.close(); item.login()
            self.assertFalse(item.auto_relogin); item.close()

    def test_old_session_logout_failure_is_not_retried(self):
        clock = Clock()
        with FakeCamera(clock, statuses={0x20500: [151], 0x10100: [151]}) as camera:
            item = session(clock).login(); item.deadline = float('inf')
            self.assertEqual(get_time(item)[1], 1)
            self.assertEqual(item.released, [True])  # answered (refused): ignored, never resent
            item.close()
            self.assertEqual(camera.sequence(), ['login', '0x20500@10203001', 'login', '0x10100@10203001',
                                                 '0x20500@10203002', '0x10100@10203002'])

    def test_relogin_refused_for_its_layout_releases_the_new_session(self):
        clock = Clock()
        with FakeCamera(clock, statuses={0x20500: [151]}, bad_layout_from=2) as camera:
            item = session(clock).login(); item.deadline = float('inf')
            with self.assertRaises(native.NativeError):
                get_time(item)
            self.assertEqual(item.session_id, bytes((0x10, 0x20, 0x30, 1)))
            self.assertNotIn(bytes((0x10, 0x20, 0x30, 2)), camera.sessions)
            item.close(); self.assertEqual(camera.sessions, {})


class ReloginAwareReaders(unittest.TestCase):
    """camera_native_alt_reads and camera_native_ezviz_isapi read the raw header: the
    re-login decision must still apply to them."""

    def test_alt_reads_shape_read_relogs_and_resends(self):
        from localcamhub_app.cameras.hikvision import camera_native_alt_reads as alt
        from localcamhub_app.cameras.hikvision import camera_native_config as cfg
        wire = cfg.lookup(165, 'GET').wire
        clock = Clock()
        with FakeCamera(clock, statuses={wire: [151]}, replies={wire: frame(1, 1, struct.pack('<I', 148) + bytes(144))}) as camera:
            item = session(clock).login(); item.deadline = float('inf')
            shape = alt.shape_read(item, 165)
            item.close()
            self.assertEqual((shape.outcome, shape.status, shape.size), ('answered', 1, 148))
            self.assertEqual(item.relogins, 1)
            self.assertEqual(camera.sequence(), ['login', '%#x@10203001' % wire, 'login', '0x10100@10203001',
                                                 '%#x@10203002' % wire, '0x10100@10203002'])

    def test_ezviz_isapi_fetch_relogs_and_resends(self):
        from localcamhub_app.cameras.hikvision import camera_native_ezviz_isapi as ez
        payload = b'{"servicesSwitch":{"hiksdk":1}}'
        body = struct.pack('<3I', 12 + len(payload), 0, 1) + payload
        clock = Clock()
        with FakeCamera(clock, statuses={ez.COMMAND: [151]}, replies={ez.COMMAND: frame(7, 1, body)}) as camera:
            item = session(clock).login(); item.deadline = float('inf')
            self.assertEqual(ez.fetch(item, 'services_switch'), payload)
            item.close()
            self.assertEqual(item.relogins, 1)
            self.assertEqual(camera.sequence(), ['login', '%#x@10203001' % ez.COMMAND, 'login', '0x10100@10203001',
                                                 '%#x@10203002' % ez.COMMAND, '0x10100@10203002'])


class BackgroundKeepalive(unittest.TestCase):
    def test_bench_cadence_recorded(self):
        self.assertGreaterEqual(FIXTURE['idle']['idle_seconds'], 240)
        self.assertEqual(FIXTURE['idle']['commands_while_idle'], ['0x10200', '0x10200'])
        self.assertEqual(FIXTURE['idle']['seconds_after_login'], [120, 240])
        self.assertEqual(keepalive.INTERVAL_SECONDS, 120)

    def test_beats_on_schedule_update_the_seed_and_relogin(self):
        clock = Clock()
        with FakeCamera(clock, alive_words=[41], statuses={0x10200: [0, 151]}) as camera:
            item = session(clock).login(); item.deadline = float('inf')
            beats = keepalive.Keepalive(item, interval=0.15)
            with beats:
                deadline = time.monotonic() + 5
                while beats.beats < 3 and time.monotonic() < deadline:
                    time.sleep(.02)
            seed = item.auth_seed; item.close()
        self.assertEqual(seed, 41)
        # statuses pop first: beat 1 -> 0 (not alive, seed unchanged), beat 2 -> 151 (re-login,
        # reported alive), beat 3 -> word 41 (seed)
        self.assertEqual(beats.results[:3], [0, 1, 1])
        self.assertEqual(camera.logins, 2); self.assertEqual(camera.bad_auth, 0)
        self.assertEqual(camera.sequence()[:6], ['login', '0x10200@10203001', '0x10200@10203001', 'login', '0x10100@10203001',
                                                 '0x10200@10203002'])

    def test_failed_beat_is_recorded_and_the_schedule_goes_on(self):
        item = session(Clock())
        item.session_id = b'\1\2\3\4'  # never logged in: every beat fails before sending
        with patch.object(v2.SessionV2, 'command', side_effect=native.NativeNetworkError('x')):
            beats = keepalive.Keepalive(item, interval=60, start=0, monotonic=lambda: 0.0)
            self.assertEqual(beats.next_due(), 60)
            self.assertEqual(beats.beat(), 'NativeNetworkError'); self.assertEqual(beats.next_due(), 120)


class ClientMac(unittest.TestCase):
    def test_adapter_of_the_source_address_then_first_adapter(self):
        listed = [(b'\x02\0\0\0\0\1', ['10.0.0.5']), (b'\x02\0\0\0\0\2', ['192.168.1.9', '192.168.2.9'])]
        with patch.object(v2, 'adapters', return_value=listed):
            self.assertEqual(v2.client_mac('192.168.2.9'), b'\x02\0\0\0\0\2')
            self.assertEqual(v2.client_mac('127.0.0.1'), b'\x02\0\0\0\0\1')

    def test_explicit_mac_is_validated(self):
        with self.assertRaises(native.NativeError):
            v2.SessionV2({'host': TEST_HOST, 'username': 'u', 'password': 'p'}, mac=b'\0' * 5)


if __name__ == '__main__':
    unittest.main()
