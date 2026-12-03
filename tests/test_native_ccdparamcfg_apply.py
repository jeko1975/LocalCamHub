# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Guarded SET1068 apply against an owned loopback fake camera; no SDK, no real host."""
from contextlib import contextmanager
import ctypes
import hashlib
import json
from pathlib import Path
import socket
import struct
import threading
import time
import unittest
from unittest import mock
from localcamhub_app.cameras.hikvision import camera_native as native
from localcamhub_app.cameras.hikvision import camera_native_ccdparamcfg as reader
from localcamhub_app.cameras.hikvision import camera_native_ccdparamcfg_set as target
from localcamhub_app.cameras.sd_recordings import RecordingError
from runtime_test_support import runtime_source

DATA = (Path(__file__).resolve().parent / 'fixtures' / 'test_ccdparamcfg_sdk_contract_fixtures.json').read_bytes()
if hashlib.sha256(DATA).hexdigest() != '73a0c9652c8189f324e5903d59828d58a6c34b869a8b262d8855371f79fa1746':
    raise ValueError('Frozen synthetic fixture mismatch.')
CASES = json.loads(DATA)['cases']
BASE = next(c for c in CASES if c['name'] == 'same_input_channel1')
POSITIVE = struct.pack('!4I', 16, 0x2a, 1, 0)
POSITIVE_7F = bytes.fromhex('000000111234567800000001000000637f')
ROW = {'host': '192.0.2.55', 'username': 'synthetic', 'password': 'synthetic-only'}


def wire_state(case=BASE):
    """Synthetic GET wire bytes whose SDK view is the fixture input (reserved ranges zeroed)."""
    return target.encode_payload(bytes.fromhex(case['input_hex']))


class FakeCamera:
    """Owned 127.0.0.1 listener: one request per connection, scripted SET replies."""
    def __init__(self, state, script=()):
        self.state = bytes(state)
        self.script = list(script)
        self.packets = []
        self.errors = []
        self.listener = socket.create_server(('127.0.0.1', 0))
        self.listener.settimeout(.2)
        self.port = self.listener.getsockname()[1]
        self.stop = threading.Event()
        self.thread = threading.Thread(target=self.serve, daemon=True)
        self.thread.start()

    def close(self):
        self.stop.set()
        self.thread.join(5)
        self.listener.close()

    @property
    def sets(self):
        return [p for p in self.packets if struct.unpack_from('!I', p, 12)[0] == target.WIRE_SET]

    @property
    def gets(self):
        return [p for p in self.packets if struct.unpack_from('!I', p, 12)[0] == target.WIRE_GET]

    def serve(self):
        while not self.stop.is_set():
            try:
                conn, _ = self.listener.accept()
            except socket.timeout:
                continue
            except OSError:
                return
            with conn:
                try:
                    self.handle(conn)
                except Exception as error:  # surfaced by tests through self.errors
                    self.errors.append(repr(error))

    @staticmethod
    def read(conn, count):
        data = bytearray()
        conn.settimeout(5)
        while len(data) < count:
            chunk = conn.recv(count - len(data))
            if not chunk:
                raise AssertionError('client closed early')
            data.extend(chunk)
        return bytes(data)

    def handle(self, conn):
        head = self.read(conn, 16)
        size = struct.unpack_from('!I', head)[0]
        if not 32 <= size <= 4096:
            raise AssertionError('bad request size')
        packet = head + self.read(conn, size - 16)
        self.packets.append(packet)
        command = struct.unpack_from('!I', packet, 12)[0]
        if command == target.WIRE_GET:
            if size != 32:
                raise AssertionError('GET1067 must carry no channel tail')
            conn.sendall(struct.pack('!4I', 16 + len(self.state), 0x1234, 1, 0) + self.state)
        elif command == target.WIRE_SET:
            if size != 184 or struct.unpack_from('!I', packet, 4)[0] != 0x63000002:
                raise AssertionError('bad SET1068 framing')
            action = self.script.pop(0) if self.script else {'reply': POSITIVE}
            stored = action.get('store', True)
            if stored is True:
                self.state = packet[32:]
            elif callable(stored):
                self.state = stored(packet[32:])
            if action.get('hold'):
                time.sleep(action['hold'])
            if action.get('reply'):
                conn.sendall(action['reply'])
        else:
            raise AssertionError('fake camera refuses unexpected command')
        conn.shutdown(socket.SHUT_WR)
        conn.settimeout(2)
        try:
            while conn.recv(64):
                pass
        except OSError:
            pass


class LoopbackSession(native.Session):
    """Pre-authorized synthetic session whose wire only reaches the owned listener."""
    def __init__(self, camera, first=1, header=None, refuse_after=None):
        super().__init__(ROW, deadline=time.monotonic() + 60)
        self.session_id = b'\1\2\3\4'
        self.key = b'0123456789abcdef'
        self.seed = 12345678
        self.local_ip = b'\x01\x00\x00\x7f'
        self.first = first
        self.camera = camera
        self.header = header
        self.refuse_after = refuse_after
        self.connections = 0

    def login(self):
        raise AssertionError('already authorized synthetic session')

    def command(self, number, tail=b''):
        if self.header is not None and number == target.WIRE_SET:
            return self.header + tail
        return super().command(number, tail)

    @contextmanager
    def wire(self, idle=8):
        self.connections += 1
        if self.refuse_after is not None and self.connections > self.refuse_after:
            raise native.NativeNetworkError('synthetic connection refused')
        transport = object.__new__(native.Wire)
        transport.deadline = self.deadline
        transport.stop = None
        transport.idle = idle
        transport.last = time.monotonic()
        transport.on_tick = None
        transport.sock = socket.create_connection(('127.0.0.1', self.camera.port), timeout=2)
        transport.sock.settimeout(1)
        try:
            yield transport
        finally:
            transport.close()


class GuardedApplyTests(unittest.TestCase):
    def setUp(self):
        self.loads = []

        def deny(*args, **kwargs):
            self.loads.append(args)
            raise AssertionError('vendor library loading denied in tests')

        def no_wire(*args, **kwargs):
            raise AssertionError('real camera wire denied in tests')
        self.patches = [mock.patch.object(ctypes, 'CDLL', deny), mock.patch.object(ctypes, 'WinDLL', deny, create=True),
                        mock.patch.object(native.Wire, '__init__', no_wire)]
        for item in self.patches:
            item.start()
        self.cameras = []

    def tearDown(self):
        for item in self.patches:
            item.stop()
        for camera in self.cameras:
            camera.close()
            self.assertEqual(camera.errors, [])
        self.assertEqual(self.loads, [])

    def camera(self, state=None, script=()):
        camera = FakeCamera(wire_state() if state is None else state, script)
        self.cameras.append(camera)
        return camera

    @staticmethod
    def call(device, blob, changes, channel=1):
        return target.apply(device, channel, blob, hashlib.sha256(blob).hexdigest(), changes, _allow_write=True)

    def test_success_writes_once_and_verifies(self):
        camera = self.camera()
        blob = camera.state
        out = self.call(LoopbackSession(camera), blob, {4: 77, 32: 20000, 72: 2})
        self.assertEqual(out['status'], 'applied_verified')
        self.assertEqual(out['ack']['class'], 'positive')
        self.assertEqual((len(camera.gets), len(camera.sets), out['set_transmissions']), (2, 1, 1))
        view = reader.sdk_view(camera.state)
        self.assertEqual((view[4], struct.unpack_from('<I', view, 32)[0], view[72]), (77, 20000, 2))
        self.assertEqual(out['revision'], hashlib.sha256(camera.state).hexdigest())
        self.assertEqual(out['_blob'], camera.state)
        self.assertEqual(struct.unpack_from('!H', camera.sets[0], 30)[0], 1)
        self.assertFalse(out['physical_effect_verified'])

    def test_payload_ACK_form_is_positive(self):
        camera = self.camera(script=[{'reply': POSITIVE_7F}])
        self.assertEqual(self.call(LoopbackSession(camera), camera.state, {5: 9})['status'], 'applied_verified')

    def test_requests_match_original_SDK_fixture_bytes(self):
        for case in CASES:
            if case['request'] is None:
                continue
            with self.subTest(case=case['name']):
                header = bytes.fromhex(case['request']['header_hex'])
                tail = bytes.fromhex(case['request']['tail_hex'])
                original = bytearray(wire_state(case))
                original[4] ^= 0xff
                camera = self.camera(bytes(original))
                first = case['channel'] if case['channel'] in (1, 64) else 1
                device = LoopbackSession(camera, first=first, header=header)
                out = self.call(device, bytes(original), {4: bytes.fromhex(case['input_hex'])[4]}, channel=first)
                self.assertEqual(out['status'], 'applied_verified')
                sent = camera.sets[0]
                self.assertEqual(sent[32:], tail)
                if case['channel'] == first:
                    self.assertEqual(sent[:32], header)
                else:
                    self.assertEqual(sent[:30], header[:30])
                    self.assertEqual(sent[30:32], b'\0\1')

    def test_fixture_completions_never_promote_unmeasured_or_EOF_to_success(self):
        for case in CASES:
            if case['request'] is None:
                continue
            with self.subTest(case=case['name']):
                reply = bytes.fromhex(case['received_synthetic_fixture_hex'])
                hold = 2.0 if case['completion'] == 'eof_after_peer_hold2s' else 0
                camera = self.camera(script=[{'reply': reply, 'hold': hold}])
                device = LoopbackSession(camera)
                if case['SDK_bool']:
                    self.assertEqual(self.call(device, camera.state, {6: 3})['status'], 'applied_verified')
                    continue
                with self.assertRaises(target.WriteOutcomeError) as caught:
                    self.call(device, camera.state, {6: 3})
                out = caught.exception.outcome
                expected = 'write_rejected' if case['completion'] == 'frame' else 'write_uncertain'
                self.assertEqual(out['status'], expected)
                self.assertIn('rileggere', str(caught.exception).lower())
                self.assertEqual((len(camera.sets), len(camera.gets), out['set_transmissions']), (1, 1, 1))
                self.assertIsNone(out['restore'])

    def test_revision_changed_sends_nothing(self):
        camera = self.camera()
        stale = bytearray(camera.state)
        stale[7] ^= 1
        with self.assertRaises(target.WriteRefused) as caught:
            self.call(LoopbackSession(camera), bytes(stale), {4: 1})
        self.assertEqual(caught.exception.outcome['status'], 'not_sent_revision_changed')
        self.assertEqual((len(camera.gets), len(camera.sets)), (1, 0))

    def test_unknown_ACK_forms_are_uncertain_without_retry(self):
        for reply in (struct.pack('!4I', 16, 0, 3, 0), struct.pack('!4I', 17, 0, 1, 99) + b'\x80',
                      struct.pack('!4I', 16, 0, 1, 0) + b'extra', struct.pack('!4I', 9999, 0, 1, 0)):
            with self.subTest(reply=reply.hex()):
                camera = self.camera(script=[{'reply': reply}])
                with self.assertRaises(target.WriteOutcomeError) as caught:
                    self.call(LoopbackSession(camera), camera.state, {8: 4})
                out = caught.exception.outcome
                self.assertEqual((out['status'], out['ack']['class']), ('write_uncertain', 'uncertain'))
                self.assertEqual((len(camera.sets), len(camera.gets)), (1, 1))
                self.assertFalse(out['retry_safe'])

    def test_connection_closed_after_send_is_uncertain(self):
        camera = self.camera(script=[{'reply': b''}])
        with self.assertRaises(target.WriteOutcomeError) as caught:
            self.call(LoopbackSession(camera), camera.state, {9: 1})
        self.assertEqual(caught.exception.outcome['status'], 'write_uncertain')
        self.assertEqual((len(camera.sets), len(camera.gets)), (1, 1))

    def test_connection_refused_before_send_reports_not_sent(self):
        camera = self.camera()
        with self.assertRaises(target.WriteRefused) as caught:
            self.call(LoopbackSession(camera, refuse_after=1), camera.state, {9: 1})
        self.assertEqual(caught.exception.outcome['status'], 'not_sent_connection_failed')
        self.assertEqual(len(camera.sets), 0)

    def test_readback_mismatch_restores_original_once(self):
        def clamp(payload):
            changed = bytearray(payload)
            changed[4] = 50
            return bytes(changed)
        camera = self.camera(script=[{'store': clamp, 'reply': POSITIVE}, {'reply': POSITIVE}])
        blob = camera.state
        with self.assertRaises(target.WriteOutcomeError) as caught:
            self.call(LoopbackSession(camera), blob, {4: 200})
        out = caught.exception.outcome
        self.assertEqual(out['status'], 'readback_mismatch_restored')
        self.assertEqual(out['mismatched_offsets'], [4])
        self.assertTrue(out['restore']['verified'])
        self.assertTrue(out['restore']['wire_identical'])
        self.assertEqual((len(camera.sets), len(camera.gets), out['set_transmissions']), (2, 3, 2))
        self.assertEqual(camera.sets[1][32:], target.encode_payload(reader.sdk_view(blob)))
        self.assertEqual(camera.state, blob)

    def test_failed_restore_is_reported_and_not_repeated(self):
        for restore in ({'store': False, 'reply': b''}, {'store': False, 'reply': struct.pack('!4I', 16, 0, 2, 0)},
                        {'store': False, 'reply': POSITIVE}):
            with self.subTest(restore=restore['reply'].hex()):
                camera = self.camera(script=[{'store': False, 'reply': POSITIVE}, restore])
                with self.assertRaises(target.WriteOutcomeError) as caught:
                    self.call(LoopbackSession(camera), camera.state, {4: 200})
                out = caught.exception.outcome
                # The fake ignores both SETs: only an ACKed restore with a matching reread verifies.
                self.assertEqual(out['mismatched_offsets'], [4])
                self.assertEqual(len(camera.sets), 2)
                self.assertEqual(out['set_transmissions'], 2)
                self.assertTrue(out['restore']['attempted'])
                if restore['reply'] == POSITIVE:
                    self.assertEqual(out['status'], 'readback_mismatch_restored')
                else:
                    self.assertEqual(out['status'], 'readback_mismatch_restore_failed')
                    self.assertFalse(out['restore']['verified'])

    def test_restore_reread_differs_is_failed(self):
        def drift(payload):
            changed = bytearray(payload)
            changed[5] = (changed[5] + 1) % 256
            return bytes(changed)
        camera = self.camera(script=[{'store': False, 'reply': POSITIVE}, {'store': drift, 'reply': POSITIVE}])
        with self.assertRaises(target.WriteOutcomeError) as caught:
            self.call(LoopbackSession(camera), camera.state, {4: 200})
        out = caught.exception.outcome
        self.assertEqual(out['status'], 'readback_mismatch_restore_failed')
        self.assertEqual((len(camera.sets), len(camera.gets)), (2, 3))

    def test_reserved_fields_second_lens_and_bad_inputs_send_nothing(self):
        camera = self.camera()
        blob = camera.state
        device = LoopbackSession(camera)
        bad = [dict(changes={14: 1}), dict(changes={40: 1}), dict(changes={0: 152}), dict(changes={146: 1}),
               dict(changes={4: 256}), dict(changes={16: -1}), dict(changes={4: True}), dict(changes={}),
               dict(changes={4: blob[4]}), dict(channel=2), dict(channel=0), dict(channel=-1), dict(channel=True),
               dict(revision='0' * 64), dict(blob=blob[:-1]), dict(blob=b'\0' * 152)]
        for item in bad:
            with self.subTest(item=repr(item)[:60]), self.assertRaises(target.InputPolicyError):
                target.apply(device, item.get('channel', 1), item.get('blob', blob),
                             item.get('revision', hashlib.sha256(item.get('blob', blob)).hexdigest()),
                             item.get('changes', {4: 1}), _allow_write=True)
        with self.assertRaises(target.InputPolicyError):  # lens outside the session (first 2, one lens)
            target.apply(LoopbackSession(camera, first=2), 3, blob, hashlib.sha256(blob).hexdigest(), {4: 1}, _allow_write=True)
        with self.assertRaises(target.InputPolicyError):
            target.apply(device, 1, blob, hashlib.sha256(blob).hexdigest(), {4: 1}, _allow_write=True, retry=True)
        self.assertEqual(camera.packets, [])

    def test_gate_requires_identity_true_before_any_access(self):
        class Trap:
            def __getattribute__(self, name):
                raise AssertionError('Input access forbidden')
        for flag in (False, 1, 'true', None):
            with self.assertRaises(target.PhysicalWriteBlocked):
                target.apply(Trap(), Trap(), Trap(), Trap(), Trap(), _allow_write=flag)
        with self.assertRaises(target.PhysicalWriteBlocked):
            target.apply(Trap(), allow_physical=True)

    def test_errors_are_recording_errors_for_existing_handlers(self):
        self.assertTrue(issubclass(target.WriteOutcomeError, RecordingError))
        self.assertTrue(issubclass(target.WriteRefused, RecordingError))

    def test_no_HTTP_or_worker_module_reaches_the_write(self):
        for name in ('sd_recordings.py', 'camera_routes.py', 'recording_routes.py', 'access_routes.py',
                     'video_server.py', 'video_engine.py'):
            text = runtime_source(name).read_text(encoding='utf-8', errors='replace')
            self.assertNotIn('_allow_write', text, name)
            self.assertNotIn('camera_native_ccdparamcfg_set', text, name)
            self.assertNotIn('_native_settings', text, name)


if __name__ == '__main__':
    unittest.main()
