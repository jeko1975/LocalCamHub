# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Gated native SET1003 write against an owned TCP loopback peer.

Only synthetic bytes are used. The peer listens on 127.0.0.1 inside this test;
camera hosts, the vendor SDK and any other destination are blocked.
"""
from contextlib import contextmanager
import ctypes
import hashlib
import json
from pathlib import Path
import random
import socket
import struct
import threading
import time
import unittest
from unittest.mock import patch
from xml.etree import ElementTree as ET
from localcamhub_app.cameras.hikvision import camera_native as native
from localcamhub_app.cameras.hikvision import camera_native_piccfg_set as target
from localcamhub_app.cameras.hikvision import camera_native_piccfg_v30 as reader
from localcamhub_app.cameras.hikvision import camera_native_settings as existing
from localcamhub_app.cameras import sd_recordings
from runtime_test_support import runtime_source

FIXTURE_DIR = Path(__file__).resolve().parent / 'fixtures'
DATA = (FIXTURE_DIR/'test_piccfg_sdk_contract_fixtures.json').read_bytes()
if hashlib.sha256(DATA).hexdigest() != 'e608bef3d30639086c73a73c7a1610197c99fef65d6d999adf375a9ce22234fa':
    raise ValueError('Synthetic fixture mismatch.')
CASES = json.loads(DATA)['cases']
HEADER = bytes(range(32))
ACK = struct.pack('!4I', 16, 0, 1, 0)
REAL_CONNECT = socket.create_connection


def synthetic_wire(seed=7):
    """A GET1002 blob shaped like a real reply: every mapped region populated."""
    rng = random.Random(seed)
    w = bytearray(rng.randbytes(target.WIRE_SIZE))
    struct.pack_into('!I', w, 0, target.WIRE_SIZE)
    w[4:36] = b'SYNTHETIC-CAM'.ljust(32, b'\0')
    w[112:116] = b'\0\0\0\1'
    w[360:608] = bytes(248)
    for start, end in target.ZERO_WIRE_RANGES:
        w[start:end] = bytes(end - start)
    struct.pack_into('!I', w, 104, 1)
    struct.pack_into('!HH', w, 108, rng.randint(0, 704), rng.randint(0, 576))
    struct.pack_into('!I', w, 1932, 1)
    struct.pack_into('!HH', w, 1936, rng.randint(0, 704), rng.randint(0, 576))
    w[1940:1944] = bytes((0, 1, 2, 0))
    w[1376:1379] = bytes((3, 1, 0))
    day = bytes((0, 0, 24, 0)) + bytes(28)
    w[1400:1624] = day*7
    w[136:360] = day*7
    w[1672:1896] = bytes(224)
    return bytes(w)


def views(wire):
    return existing.view('osd', wire), reader.sdk_view(wire)


class FakeCamera:
    """Owned loopback peer implementing only GET1002/SET1003 framing."""
    def __init__(self, wire, script=(), *, get_status=1):
        self.state = bytes(wire);self.script = list(script);self.get_status = get_status
        self.requests = [];self.connections = 0;self.errors = []
        self.server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.server.bind(('127.0.0.1', 0));self.server.listen(8);self.server.settimeout(.2)
        self.port = self.server.getsockname()[1];self.running = True
        self.thread = threading.Thread(target=self.serve, daemon=True);self.thread.start()

    def sets(self):return [p for c, p in self.requests if c == target.WIRE_SET]
    def gets(self):return [p for c, p in self.requests if c == 0x110010]

    def serve(self):
        while self.running:
            try:conn, _ = self.server.accept()
            except socket.timeout:continue
            except OSError:return
            self.connections += 1
            try:self.handle(conn)
            except Exception as error:self.errors.append(repr(error))
            finally:conn.close()

    @staticmethod
    def exact(conn, count):
        data = bytearray()
        while len(data) < count:
            chunk = conn.recv(count - len(data))
            if not chunk:raise ConnectionError('client closed')
            data.extend(chunk)
        return bytes(data)

    def handle(self, conn):
        conn.settimeout(5)
        head = self.exact(conn, 16);size, _, _, command = struct.unpack('!4I', head)
        packet = head + self.exact(conn, size - 16)
        self.requests.append((command, packet))
        if command == 0x110010:
            body = self.state if self.get_status == 1 else b''
            conn.sendall(struct.pack('!4I', 16+len(body), 0x5eed, self.get_status, 0) + body)
            return
        if command != target.WIRE_SET:raise AssertionError('unexpected command')
        step = self.script.pop(0) if self.script else {}
        reply, store = step.get('reply', 'ack'), step.get('store', 'body')
        body = packet[36:]
        if store == 'body':self.state = body
        elif callable(store):self.state = store(self.state, body)
        if reply == 'ack':conn.sendall(ACK)
        elif reply == 'ack7f':conn.sendall(struct.pack('!4I', 17, 0, 1, 99) + b'\x7f')
        elif reply == 'status0':conn.sendall(struct.pack('!4I', 16, 0, 0, 0))
        elif reply == 'status2':conn.sendall(struct.pack('!4I', 16, 0, 2, 0))
        elif reply == 'status3':conn.sendall(struct.pack('!4I', 16, 0, 3, 0))
        elif reply == 'truncated':conn.sendall(struct.pack('!4I', 24, 0, 1, 0) + bytes(4))
        elif reply == 'silent':
            while conn.recv(1):pass
        elif reply != 'close':raise AssertionError('unknown script')

    def close(self):
        self.running = False;self.server.close();self.thread.join(2)


class LoopbackSession(native.Session):
    """Already-authorized synthetic session; wire() opens the owned peer only."""
    def __init__(self, port, seconds=20):
        super().__init__({'host':'192.0.2.10','username':'synthetic','password':'synthetic-only'},
                         deadline=time.monotonic()+seconds)
        self.port = port;self.session_id = b'\1\2\3\4';self.key = b'0123456789abcdef'
        self.seed = 12345678;self.local_ip = b'\4\3\2\1'
    def login(self):raise AssertionError('No login in tests')
    @contextmanager
    def wire(self, idle=8):
        wire = object.__new__(native.Wire)
        wire.deadline = self.deadline;wire.stop = None;wire.idle = idle;wire.last = time.monotonic()
        wire.on_tick = None;wire.sock = None
        try:wire.sock = socket.create_connection(('127.0.0.1', self.port), timeout=2)
        except OSError:raise native.NativeNetworkError('closed') from None
        wire.sock.settimeout(1)
        try:yield wire
        finally:wire.close()


class Guarded(unittest.TestCase):
    """No vendor library, no camera Wire, no non-loopback connection."""
    def setUp(self):
        def forbidden(*args, **kwargs):raise AssertionError('Vendor/library load or camera access attempted')
        def connect(address, *args, **kwargs):
            if address[0] != '127.0.0.1':raise AssertionError('Non-loopback destination')
            return REAL_CONNECT(address, *args, **kwargs)
        for item in (patch.object(ctypes.CDLL, '__init__', forbidden),
                     patch.object(sd_recordings, 'session', forbidden),
                     patch.object(native.Wire, '__init__', forbidden),
                     patch.object(native.Session, 'login', forbidden),
                     patch.object(socket, 'create_connection', connect)):
            item.start();self.addCleanup(item.stop)

    def camera(self, wire, script=(), **options):
        camera = FakeCamera(wire, script, **options);self.addCleanup(camera.close);return camera

    def run_apply(self, camera, wire, edit, *, group='osd', channel=1, seconds=20, revision=None):
        before = existing.view('osd', wire);after = bytearray(before);edit(after)
        device = LoopbackSession(camera.port, seconds)
        return target.apply(device, channel, group, wire, revision or hashlib.sha256(wire).hexdigest(),
                            before, bytes(after), _allow_write=True)


def set_date(after, x=100, y=200):struct.pack_into('<HH', after, 7680, x, y)


class ExtendedSerializerTests(unittest.TestCase):
    def test_identical_to_SDK_on_every_measured_fixture(self):
        for case in CASES:
            raw = bytes.fromhex(case['input_hex'])
            with self.subTest(case=case['name']):
                if case['request'] is None:
                    with self.assertRaises(target.ObservedInputSizeRejected) as caught:
                        target.encode_settings_request(HEADER, case['channel'], raw)
                    self.assertEqual(caught.exception.observed_SDK_error, case['SDK_error_if_false'])
                    continue
                result = target.encode_settings_request(HEADER, case['channel'], raw)
                self.assertEqual(result[32:].hex(), case['request']['tail_hex'])
                self.assertEqual(result, target.encode_request(HEADER, case['channel'], raw, case['capacity']))

    def test_inverse_of_verified_GET_view_for_full_blobs(self):
        for seed in range(40):
            wire = synthetic_wire(seed)
            with self.subTest(seed=seed):
                self.assertEqual(target.encode_settings_payload(reader.sdk_view(wire)), wire)

    def test_GET_ignored_bytes_are_sent_as_zero(self):
        wire = bytearray(synthetic_wire())
        for start, end in target.ZERO_WIRE_RANGES:wire[start:end] = b'\x5c'*(end-start)
        wire[112:115] = b'\1\2\3'
        out = target.encode_settings_payload(reader.sdk_view(bytes(wire)))
        for start, end in target.ZERO_WIRE_RANGES+((112,115),):
            self.assertEqual(out[start:end], bytes(end-start))
        self.assertEqual(out[115], 1)

    def test_fail_closed_on_unmeasured_state(self):
        base = synthetic_wire()
        for change in (lambda w: w.__setitem__(363, 1),
                       lambda w: struct.pack_into('!HH', w, 1936, 705, 0),
                       lambda w: struct.pack_into('!HH', w, 108, 0, 577),
                       lambda w: w.__setitem__(115, 2)):
            wire = bytearray(base);change(wire)
            with self.subTest(),self.assertRaises(target.InputPolicyError):
                target.encode_settings_payload(reader.sdk_view(bytes(wire)))
        for bad in (bytearray(reader.sdk_view(base)), reader.sdk_view(base)[:-1]):
            with self.assertRaises(target.InputPolicyError):target.encode_settings_payload(bad)

    def test_fields_cover_every_exposed_panel_field(self):
        from localcamhub_app.cameras import camera_control as control
        caps = ET.fromstring('<VideoPicAbility><OSD/><MotionDetection><sensitivityLevel><Min>0</Min><Max>5</Max>'
                             '</sensitivityLevel></MotionDetection></VideoPicAbility>')
        sizes = {'text':32, 'I':4, 'H':2, 'B':1, 'grid':6144, 'schedule':224}
        wire = synthetic_wire()
        for group in ('osd', 'motion'):
            fields, _ = control.schema(group, existing.view('osd', wire), caps)
            self.assertEqual({f['key']:(f['_offset'], sizes[f['_format']]) for f in fields}, target.FIELDS[group])
        for seed in range(5):
            old, full = views(synthetic_wire(seed))
            for group in target.FIELDS.values():
                for start, size in group.values():self.assertEqual(old[start:start+size], full[start:start+size])


class GateTests(Guarded):
    def test_blocked_without_exact_private_argument(self):
        camera = self.camera(synthetic_wire())
        wire = synthetic_wire();old, _ = views(wire)
        for flag in ({}, {'_allow_write':1}, {'_allow_write':'yes'}, {'allow_physical':True}):
            with self.subTest(flag=flag),self.assertRaises(target.PhysicalWriteBlocked):
                target.apply(LoopbackSession(camera.port), 1, 'osd', wire, hashlib.sha256(wire).hexdigest(), old, old, **flag)
        self.assertEqual(camera.connections, 0)

    def test_no_route_or_worker_reaches_the_write(self):
        for name in ('camera_routes.py','recording_routes.py','access_routes.py','localcamhub.py',
                     'video_server.py','plate_worker.py','client.py'):
            text = runtime_source(name).read_text(encoding='utf-8')
            self.assertNotIn('piccfg_set', text);self.assertNotIn('_allow_write', text)


class ApplyTests(Guarded):
    def test_success_single_SET_byte_identical_and_verified(self):
        wire = synthetic_wire();camera = self.camera(wire)
        def edit(after):
            set_date(after);after[4:36] = b'NUOVO NOME'.ljust(32, b'\0');struct.pack_into('<I', after, 7676, 0)
        outcome = self.run_apply(camera, wire, edit)
        self.assertTrue(outcome['verified']);self.assertEqual(outcome['set_requests_sent'], 1)
        self.assertEqual(outcome['retries'], 0)
        self.assertEqual(sorted(outcome['changed_fields']), ['date_x','date_y','name','show_date'])
        self.assertEqual(len(camera.gets()), 2);self.assertEqual(len(camera.sets()), 1)
        packet = camera.sets()[0]
        expected = bytearray(reader.sdk_view(wire));edit(expected)
        self.assertEqual(packet[32:], struct.pack('!I', 1) + target.encode_settings_payload(bytes(expected)))
        self.assertEqual(len(packet), 2004);self.assertEqual(struct.unpack_from('!IIIH', packet, 0)[1], 0x63000002)
        self.assertEqual(struct.unpack_from('!H', packet, 30)[0], 1)
        self.assertEqual(packet[16:24], b'\4\3\2\1\1\2\3\4')
        self.assertEqual(struct.unpack_from('!H', camera.state, 1936)[0], 100)
        self.assertEqual(outcome['new_revision'], hashlib.sha256(camera.state).hexdigest())
        self.assertFalse(outcome['physical_application_verified'])
        self.assertNotIn('NUOVO', json.dumps(outcome))
        self.assertEqual(camera.errors, [])

    def test_motion_schedule_grid_on_second_channel_with_7F_ACK(self):
        wire = synthetic_wire(3);camera = self.camera(wire, [{'reply':'ack7f'}])
        def edit(after):
            after[7016:7240] = (bytes((8, 0, 12, 30, 14, 0, 18, 0)) + bytes(24))*7
            after[768:768+96] = bytes(96);after[768+95] = 1;after[6913] = 0
        outcome = self.run_apply(camera, wire, edit, group='motion', channel=2)
        self.assertTrue(outcome['verified']);self.assertEqual(outcome['write_completion'], 'observed_positive_ACK')
        packet = camera.sets()[0]
        self.assertEqual(struct.unpack_from('!H', packet, 30)[0], 2);self.assertEqual(packet[32:36], struct.pack('!I', 2))
        self.assertTrue(all(p[32:36] == struct.pack('!I', 2) for p in camera.gets()))
        self.assertEqual(camera.state[1400:1408], bytes((8, 0, 12, 30, 14, 0, 18, 0)))
        self.assertEqual(sorted(outcome['changed_fields']), ['area','enabled','schedule'])

    def test_revision_changed_on_camera_sends_nothing(self):
        wire = synthetic_wire();changed = bytearray(wire);changed[1376] ^= 1
        camera = self.camera(bytes(changed))
        with self.assertRaises(target.RevisionChanged) as caught:self.run_apply(camera, wire, set_date)
        self.assertEqual(camera.sets(), []);self.assertFalse(caught.exception.outcome['sent'])

    def test_stale_revision_or_view_refused_before_network(self):
        wire = synthetic_wire();camera = self.camera(wire)
        with self.assertRaises(target.RevisionChanged):self.run_apply(camera, wire, set_date, revision='0'*64)
        before = existing.view('osd', wire);stale = bytearray(before);stale[4] ^= 1
        with self.assertRaises(target.WriteRefused):
            target.apply(LoopbackSession(camera.port), 1, 'osd', wire, hashlib.sha256(wire).hexdigest(),
                         bytes(stale), bytes(stale), _allow_write=True)
        self.assertEqual(camera.connections, 0)

    def test_unsupported_changes_refused_before_network(self):
        wire = synthetic_wire();camera = self.camera(wire)
        for group, edit in (('osd', lambda a: a.__setitem__(6913, 0)),
                            ('motion', set_date),
                            ('osd', lambda a: set_date(a, 705, 0)),
                            ('osd', lambda a: set_date(a, 837, 1110)),
                            ('osd', lambda a: a.__setitem__(7686, 9)),
                            ('osd', lambda a: a.__setitem__(4, 7)),
                            ('motion', lambda a: a.__setitem__(7016, 25)),
                            ('motion', lambda a: a.__setitem__(800, 2)),
                            ('osd', lambda a: a.__setitem__(7300, 1)),
                            ('osd', lambda a: None)):
            with self.subTest(group=group),self.assertRaises(target.WriteRefused) as caught:
                self.run_apply(camera, wire, edit, group=group)
            self.assertTrue(caught.exception.outcome['refused_before_send'])
        for channel in (0, 3, True):
            with self.assertRaises(target.WriteRefused):self.run_apply(camera, wire, set_date, channel=channel)
        self.assertEqual(camera.connections, 0)

    def test_failed_preliminary_GET_sends_nothing(self):
        wire = synthetic_wire();camera = self.camera(wire, get_status=0)
        with self.assertRaises(target.WriteRefused):self.run_apply(camera, wire, set_date)
        self.assertEqual(camera.sets(), [])

    def test_unknown_ACK_is_uncertain_without_retry(self):
        wire = synthetic_wire();camera = self.camera(wire, [{'reply':'status3'}])
        with self.assertRaises(target.UncertainOutcome) as caught:self.run_apply(camera, wire, set_date)
        self.assertIn('rileggere', str(caught.exception))
        self.assertEqual(len(camera.sets()), 1);self.assertEqual(len(camera.gets()), 1)
        self.assertEqual(caught.exception.outcome['write_completion'], 'unmeasured_frame')

    def test_connection_closed_after_send_is_uncertain(self):
        wire = synthetic_wire();camera = self.camera(wire, [{'reply':'close'}])
        with self.assertRaises(target.UncertainOutcome) as caught:self.run_apply(camera, wire, set_date)
        self.assertTrue(caught.exception.outcome['sent']);self.assertEqual(len(camera.sets()), 1)
        self.assertEqual(caught.exception.outcome['write_completion'], 'unmeasured_eof')

    def test_truncated_ACK_EOF_is_uncertain_with_observed_code(self):
        wire = synthetic_wire();camera = self.camera(wire, [{'reply':'truncated'}])
        with self.assertRaises(target.UncertainOutcome) as caught:self.run_apply(camera, wire, set_date)
        self.assertEqual(caught.exception.outcome['observed_SDK_error'], 9)
        self.assertEqual(len(camera.sets()), 1)

    def test_silent_camera_times_out_as_uncertain(self):
        wire = synthetic_wire();camera = self.camera(wire, [{'reply':'silent'}])
        with self.assertRaises(target.UncertainOutcome):self.run_apply(camera, wire, set_date, seconds=2)
        self.assertEqual(len(camera.sets()), 1)

    def test_measured_negative_ACKs(self):
        for reply, code in (('status0', 9), ('status2', 2)):
            wire = synthetic_wire();camera = self.camera(wire, [{'reply':reply, 'store':'ignore'}])
            with self.subTest(reply=reply),self.assertRaises(target.CameraRejected) as caught:
                self.run_apply(camera, wire, set_date)
            self.assertEqual(caught.exception.observed_SDK_error, code)
            self.assertEqual(len(camera.sets()), 1);self.assertEqual(len(camera.gets()), 1)

    def test_reread_differs_then_single_verified_restore(self):
        wire = synthetic_wire()
        normalize = lambda state, body: body[:1936] + struct.pack('!H', 96) + body[1938:]
        camera = self.camera(wire, [{'store':normalize}, {}])
        with self.assertRaises(target.VerificationFailed) as caught:self.run_apply(camera, wire, set_date)
        outcome = caught.exception.outcome
        self.assertEqual(outcome['mismatched_fields'], ['date_x'])
        self.assertTrue(outcome['restore']['attempted']);self.assertTrue(outcome['restore']['verified'])
        self.assertTrue(outcome['restore']['wire_identical_to_original'])
        self.assertEqual(outcome['set_requests_sent'], 2);self.assertEqual(len(camera.sets()), 2)
        self.assertEqual(camera.sets()[1][36:], target.encode_settings_payload(reader.sdk_view(wire)))
        self.assertEqual(camera.state, wire);self.assertIn('ripristinati', str(caught.exception))

    def test_ignored_write_needs_no_restore(self):
        wire = synthetic_wire();camera = self.camera(wire, [{'store':'ignore'}])
        with self.assertRaises(target.VerificationFailed) as caught:self.run_apply(camera, wire, set_date)
        self.assertFalse(caught.exception.outcome['restore']['attempted']);self.assertEqual(len(camera.sets()), 1)

    def test_failed_restore_is_reported_once(self):
        wire = synthetic_wire()
        normalize = lambda state, body: body[:1936] + struct.pack('!H', 96) + body[1938:]
        for script in ([{'store':normalize}, {'reply':'status2', 'store':'ignore'}],
                       [{'store':normalize}, {'reply':'close', 'store':'ignore'}],
                       [{'store':normalize}, {'store':'ignore'}]):
            camera = self.camera(wire, script)
            with self.subTest(script=script[1]),self.assertRaises(target.VerificationFailed) as caught:
                self.run_apply(camera, wire, set_date)
            restore = caught.exception.outcome['restore']
            self.assertTrue(restore['attempted']);self.assertFalse(restore['verified'])
            self.assertEqual(len(camera.sets()), 2);self.assertIn('rileggere', str(caught.exception))

    def test_reread_failure_reports_without_restore(self):
        wire = synthetic_wire();camera = self.camera(wire)
        original = camera.handle
        def handle(conn):
            if len(camera.sets()) == 1 and camera.get_status == 1:camera.get_status = 0
            original(conn)
        camera.handle = handle
        with self.assertRaises(target.VerificationFailed) as caught:self.run_apply(camera, wire, set_date)
        self.assertEqual(caught.exception.outcome['reread'], 'failed');self.assertEqual(len(camera.sets()), 1)


if __name__ == '__main__':
    unittest.main()
