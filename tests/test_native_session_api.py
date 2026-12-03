# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""camera_native_session_api: SDK structure fill compared with the original-SDK capture,
handles and wire behaviour on a loopback fake camera. No DLL, no real camera."""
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
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from localcamhub_app.cameras.hikvision import camera_native as native
from localcamhub_app.cameras.hikvision import camera_native_runtime as rt
from localcamhub_app.cameras.hikvision import camera_native_session_api as api
from localcamhub_app.cameras.hikvision.camera_native_auth import word_elapsed

FIXTURE = json.loads((Path(__file__).resolve().parent / 'fixtures' / 'test_session_sdk_fixtures.json').read_text(encoding='utf-8'))
TEST_HOST = '192.0.2.77'
CHALLENGE = b'0123456789abcdef'
SALT = b'synthetic-salt'.ljust(64, b'\0')
_CONNECT = socket.create_connection


def pattern(kind, offset):
    if kind == 'identity':
        return offset & 0xFF
    return (255 - offset) & 0xFF if kind == 'complement' else (offset * 7 + 13) & 0xFF


def body(kind=None, overrides=None):
    data = bytearray(252) if kind is None else bytearray(pattern(kind, i) for i in range(252))
    if kind is None:
        data[53] = 1; data[54] = 1
    data[:4] = b'\x11\x22\x33\x44'
    for offset, value in (overrides or {}).items():
        data[offset] = value
    return bytes(data)


def frame(word, status, payload=b'', returned=0):
    return struct.pack('!4I', 16 + len(payload), word, status, returned) + payload


class FakeCamera:
    """Loopback camera speaking the native login and verifying the auth word."""
    def __init__(self, info=None, *, returned=0x05000000, login='ok', replies=None):
        self.info = info or body(); self.returned = returned; self.login_mode = login; self.replies = dict(replies or {})
        self.lock = threading.Lock(); self.log = []; self.sessions = {}; self.released = threading.Event()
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
        self._patch.stop(); self.released.set(); self.server.shutdown(); self.server.server_close()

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
        sock.settimeout(10)
        try:
            while True:
                header = self._exact(sock, 16)
                if header is None:
                    return
                size, family, auth, command = struct.unpack('!4I', header)
                payload = self._exact(sock, size - 16) if size > 16 else b''
                with self.lock:
                    self.log.append((command, header + payload))
                reply = self._login(payload) if command == 0x10000 else self._command(auth, command, payload)
                if reply == 'close':
                    return
                if reply == 'stall':
                    self.released.wait(15); return
                sock.sendall(reply)
        except OSError:
            return

    def _login(self, payload):
        if len(payload) > 116:
            if self.login_mode == 'close_first':
                return 'close'
            if self.login_mode == 'stall_first':
                return 'stall'
            self.username = payload[20:68].rstrip(b'\0')
            key = serialization.load_der_public_key(payload[68:])
            return frame(0x5A5A0001, 0x01000063, key.encrypt(CHALLENGE, padding.PKCS1v15()) + SALT)
        primary, secondary = payload[20:52], payload[52:68]
        digest = hashlib.sha256(self.username + SALT + b'synthetic-only').hexdigest().encode()
        if not (primary == hmac.new(CHALLENGE, self.username, hashlib.md5).digest().ljust(32, b'\0')
                and secondary == hmac.new(CHALLENGE, digest, hashlib.md5).digest()):
            return frame(1, 1, bytes(252), self.returned)
        with self.lock:
            self.sessions[self.info[:4]] = 12345678
        return frame(12345678, 1, self.info, self.returned)

    def _command(self, auth, command, payload):
        ident = payload[4:8]
        with self.lock:
            seed = self.sessions.get(ident)
        if seed is None or word_elapsed(auth, ident, seed, command, CHALLENGE) > 5:  # timed word, short tests
            return frame(1, 0)
        if command in self.replies:
            return self.replies[command]
        if command == 0x10100:
            with self.lock:
                self.sessions.pop(ident, None)
        return frame(1, 1)

    def commands(self):
        with self.lock:
            return [c for c, _ in self.log]

    def packets(self, command):
        with self.lock:
            return [p for c, p in self.log if c == command]


def ready_api():
    runtime = rt.Runtime(); runtime.init(); return api.SessionApi(runtime)


class StructureFillVersusSdk(unittest.TestCase):
    BUILDERS = {'V1': (api.device_info, api.DEVICEINFO_SIZE), 'V30': (api.device_info_v30, api.DEVICEINFO_V30_SIZE),
                'V40': (api.device_info_v40, api.DEVICEINFO_V40_SIZE)}

    def test_every_written_byte_matches_capture(self):
        for name, (builder, size) in self.BUILDERS.items():
            measured = FIXTURE['device_info'][name]
            self.assertTrue(measured['login_ok'])
            self.assertEqual(measured['written_upto'], size)
            self.assertEqual(set(map(int, measured['map'])), set(range(size)))
            pinned = {int(offset): 0 for offset in FIXTURE['refusing_second_reply_bytes']}  # as in the capture runs
            for kind in ('complement', 'mul'):
                source = body(kind, pinned); out = builder(source)
                for offset, entry in measured['map'].items():
                    offset = int(offset)
                    expected = (source[entry['from']] if 'from' in entry else entry['const'] if 'const' in entry else entry[kind])
                    with self.subTest(api=name, kind=kind, offset=offset):
                        self.assertEqual(out[offset], expected)

    def test_derived_bytes_follow_single_bit_capture(self):
        derived = FIXTURE['derived_v40_bytes']
        self.assertEqual(api.device_info_v40(body())[65], derived['65']['zero_body_value'])
        for target, info in derived.items():
            for source, bits in info['sources'].items():
                for bit, value in bits['bits'].items():
                    out = api.device_info_v40(body(None, {int(source): int(bit)}))
                    self.assertEqual(out[int(target)], value)
                self.assertEqual(api.device_info_v40(body(None, {int(source): 0xFF}))[int(target)], bits['0xff'])

    def test_parse_v30_dto(self):
        info = api.device_info_v30(body(None, {4: ord('S'), 5: ord('N'), 52: 3, 53: 2, 54: 1}))
        dto = api.parse_v30(info)
        self.assertEqual((dto['serial'], dto['channels'], dto['start_channel'], dto['dvr_type'], dto['device_type']), ('SN', 2, 1, 3, 3))


class LoginOnLoopback(unittest.TestCase):
    def test_login_v40_v30_v1_and_device_info(self):
        info = body('complement', {53: 1, 54: 1, 73: 0})
        with FakeCamera(info) as camera:
            sessions = ready_api()
            uid = sessions.login_v40(TEST_HOST, 'synthetic', 'synthetic-only')
            self.assertEqual(uid, 0); self.assertEqual(sessions.runtime.get_last_error(), 0)
            self.assertEqual(sessions.device_info_v40(uid), api.device_info_v40(info))
            self.assertEqual(sessions.runtime.get_sdk_state()[0], 1)
            uid2, v30 = sessions.login_v30(TEST_HOST, 8000, 'synthetic', 'synthetic-only')
            self.assertEqual((uid2, v30), (1, api.device_info_v30(info)))
            uid3, v1 = sessions.login(TEST_HOST, 8000, 'synthetic', 'synthetic-only')
            self.assertEqual((uid3, v1), (2, api.device_info(info)))
            first = camera.packets(0x10000)[0]
            self.assertEqual(first[16:24].hex(), '05013d4b00000001')  # native form, not the SDK's ...0101
            for user in (uid, uid2, uid3):
                self.assertTrue(sessions.logout(user))
            self.assertEqual(sessions.runtime.get_sdk_state()[0], 0)

    def test_session_outlives_the_login_deadline(self):
        with FakeCamera(body('complement', {53: 1, 54: 1, 73: 0})):
            sessions = ready_api(); uid = sessions.login_v40(TEST_HOST, 'synthetic', 'synthetic-only')
            self.assertGreaterEqual(uid, 0)
            self.assertEqual(sessions.session(uid).deadline, float('inf'))
            self.assertTrue(sessions.logout(uid))

    def test_measured_sdk_refusals(self):
        words = FIXTURE['second_reply_fourth_word']
        for word, outcome in words.items():
            with self.subTest(word=word), FakeCamera(returned=int(word, 16)) as camera:
                sessions = ready_api(); uid = sessions.login_v40(TEST_HOST, 'synthetic', 'synthetic-only')
                self.assertEqual(uid >= 0, outcome['login_ok'])
                self.assertEqual(sessions.runtime.get_last_error(), outcome['error'])
                if uid >= 0:
                    sessions.logout(uid)
                else:  # the opened native session is released at once
                    self.assertIn(0x10100, camera.commands())
        # Byte 73 bit 0x40 gave error 154 only on the synthetic SDK bench; a real camera sets it
        # and the SDK accepts that login (physical read check 2026-11-27), so native accepts it.
        for value in FIXTURE['refusing_byte_bits']['73']:
            with self.subTest(byte73=value), FakeCamera(body(None, {73: int(value)})):
                sessions = ready_api(); uid = sessions.login_v40(TEST_HOST, 'synthetic', 'synthetic-only')
                self.assertEqual((uid >= 0, sessions.runtime.get_last_error()), (True, 0))
                sessions.logout(uid)

    def test_error_routes_like_sdk(self):
        routes = json.loads((Path(__file__).resolve().parent / 'fixtures' / 'test_runtime_sdk_fixtures.json').read_text(encoding='utf-8'))['error_routes']
        with FakeCamera(login='close_first'):
            sessions = ready_api()
            self.assertEqual(sessions.login_v40(TEST_HOST, 'synthetic', 'synthetic-only'), -1)
            self.assertEqual(sessions.runtime.get_last_error(), routes['close_after_first_packet']['error'])
        sessions = ready_api()
        with patch.object(native.socket, 'create_connection', side_effect=ConnectionRefusedError()):
            self.assertEqual(sessions.login_v40(TEST_HOST, 'synthetic', 'synthetic-only'), -1)
        self.assertEqual(sessions.runtime.get_last_error(), routes['closed_port']['error'])
        with FakeCamera(login='stall_first'):
            sessions = ready_api(); sessions.runtime.set_connect_time(300, 1)
            started = time.monotonic()
            self.assertEqual(sessions.login_v40(TEST_HOST, 'synthetic', 'synthetic-only'), -1)
            self.assertLess(time.monotonic() - started, 12)
            self.assertEqual(sessions.runtime.get_last_error(), routes['silent_after_first_packet']['error'])

    def test_wrong_password_is_error_1_and_bad_input_17(self):
        with FakeCamera():
            sessions = ready_api()
            self.assertEqual(sessions.login_v40(TEST_HOST, 'synthetic', 'wrong'), -1)
            self.assertEqual(sessions.runtime.get_last_error(), rt.PASSWORD_ERROR)
        sessions = ready_api()
        self.assertEqual(sessions.login_v40('127.0.0.1', 'synthetic', 'x'), -1)
        self.assertEqual(sessions.runtime.get_last_error(), rt.PARAMETER_ERROR)
        with self.assertRaises(ValueError):
            sessions.login_v40(TEST_HOST, 'synthetic', 'x', port=8443)

    def test_async_login_callback(self):
        measured = FIXTURE['async_login']
        with FakeCamera() as camera:
            sessions = ready_api(); seen = []; done = threading.Event()
            uid = sessions.login_v40(TEST_HOST, 'synthetic', 'synthetic-only', asynchronous=True,
                                     callback=lambda *a: (seen.append(a), done.set()), user=1234)
            self.assertEqual(uid >= 0, measured['immediate_uid'] >= 0)
            self.assertTrue(done.wait(10))
            self.assertEqual(seen[0][:2], (uid, measured['callbacks'][0]['result']))
            self.assertEqual(seen[0][3], 1234); self.assertEqual(len(seen[0][2]), 80)
            self.assertTrue(sessions.logout(uid))
            self.assertIn(0x10100, camera.commands())


class LogoutAliveChannels(unittest.TestCase):
    def test_logout_wire_and_errors_like_sdk(self):
        wire = FIXTURE['wire']
        with FakeCamera() as camera:
            sessions = ready_api(); uid = sessions.login_v40(TEST_HOST, 'synthetic', 'synthetic-only')
            self.assertTrue(sessions.logout(uid))
            packets = camera.packets(0x10100)
            self.assertEqual(len(packets), 1)
            measured = wire['Logout']['packets'][0]
            self.assertEqual(len(packets[0]), measured['size']); self.assertEqual(hex(struct.unpack_from('!I', packets[0], 4)[0]), measured['family'])
            self.assertEqual(packets[0][32:].hex(), measured['tail_hex'])
            self.assertEqual([int(sessions.logout(uid)), sessions.runtime.get_last_error()], wire['Logout']['second_call'])
        self.assertEqual(int(sessions.logout(999)), 0); self.assertEqual(sessions.runtime.get_last_error(), rt.PARAMETER_ERROR)
        self.assertIs(api.SessionApi.logout_v30, api.SessionApi.logout)

    def test_test_alive_like_sdk(self):
        wire = FIXTURE['wire']
        for label, reply in (('ack', None), ('status2', frame(0, 2)), ('status0', frame(0, 0)), ('close', 'close')):
            replies = {} if reply is None else {0x10200: reply}
            with self.subTest(label=label), FakeCamera(replies=replies) as camera:
                sessions = ready_api(); uid = sessions.login_v40(TEST_HOST, 'synthetic', 'synthetic-only')
                measured = wire['TestDVRAlive_' + label]
                self.assertEqual(int(sessions.test_alive(uid)), measured['result'])
                self.assertEqual(sessions.runtime.get_last_error(), measured['error'])
                packet = camera.packets(0x10200)[0]
                expected = wire['TestDVRAlive_ack']['packets'][0]
                self.assertEqual((len(packet), packet[32:].hex()), (expected['size'], expected['tail_hex']))
                self.assertEqual(len(camera.packets(0x10200)), 1)
                sessions.logout(uid)
        sessions = ready_api(); self.assertFalse(sessions.test_alive(999)); self.assertEqual(sessions.runtime.get_last_error(), rt.USERNOTEXIST)

    def test_channel_mapping_like_sdk(self):
        measured = FIXTURE['wire']['SDKChannelToISAPI']
        with FakeCamera():
            sessions = ready_api(); uid = sessions.login_v40(TEST_HOST, 'synthetic', 'synthetic-only')
            for key, (value, error) in measured.items():
                channel, direction = map(int, key.split(','))
                self.assertEqual(sessions.sdk_channel_to_isapi(uid, channel, bool(direction)), value)
            sessions.logout(uid)
        self.assertEqual([sessions.sdk_channel_to_isapi(999, 1), sessions.runtime.get_last_error()], FIXTURE['wire']['SDKChannelToISAPI_invalid_user'])
        with FakeCamera(body(None, {54: 33})):
            sessions = ready_api(); uid = sessions.login_v40(TEST_HOST, 'synthetic', 'synthetic-only')
            with self.assertRaises(NotImplementedError):
                sessions.sdk_channel_to_isapi(uid, 33)
            sessions.logout(uid)


class Activation(unittest.TestCase):
    def test_first_request_shape_matches_sdk(self):
        measured = FIXTURE['activate']['ack']['packets'][0]
        der = rsa.generate_private_key(public_exponent=65537, key_size=1024).public_key().public_bytes(
            serialization.Encoding.DER, serialization.PublicFormat.PKCS1)
        packet = api.activation_request(der)
        size, family, auth, command = struct.unpack_from('!4I', packet)
        self.assertEqual((size, hex(family), hex(command)), (measured['size'], measured['family'], measured['command']))
        self.assertEqual(packet[20:24].hex(), measured['session_id']); self.assertEqual(len(packet) - 32, measured['tail_len'])
        self.assertEqual(packet[32:39], bytes.fromhex(measured['tail_hex'])[:7])

    def test_transport_refuses_and_never_sends(self):
        with patch.object(socket, 'create_connection', side_effect=AssertionError('no socket')):
            with self.assertRaises(PermissionError):
                api.activate_device(TEST_HOST, 'Synthetic-1')
            with self.assertRaises(PermissionError):
                api.activate_device(TEST_HOST, 'Synthetic-1', _allow_destructive=1)
            with self.assertRaises(NotImplementedError):
                api.activate_device(TEST_HOST, 'Synthetic-1', _allow_destructive=True)


class MainSubProtocol(unittest.TestCase):
    def test_bytes_57_58_follow_bit_0_of_reply_byte_73(self):
        # Measured on the bench over all 128 accepted values of byte 73 (2026-11-27).
        for value, expected in ((0, 0), (1, 2), (2, 0), (3, 2), (0x9f, 2), (0x80, 0)):
            info = api.device_info_v30(body(None, {73: value}))
            self.assertEqual((info[57], info[58], info[69]), (expected, expected, value))
            self.assertEqual(api.device_info_v40(body(None, {73: value}))[57:59], bytes((expected, expected)))


if __name__ == '__main__':
    unittest.main()
