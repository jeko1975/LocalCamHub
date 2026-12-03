# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""SET1005 apply against an owned fake camera on TCP loopback.

The fake listens on 127.0.0.1 with an ephemeral port; every other connection
attempt fails the test. The vendor SDK loaders are trapped. Values are synthetic.
"""
from contextlib import contextmanager
import ctypes
import hashlib
from pathlib import Path
import socket
import struct
import threading
import time
import unittest
from unittest import mock
from xml.etree import ElementTree as ET
from localcamhub_app.cameras.hikvision import camera_native as native
from localcamhub_app.cameras.hikvision import camera_native_settings as existing
from localcamhub_app.cameras.hikvision import camera_native_recordcfg_set as target
from localcamhub_app.cameras.hikvision import camera_native_recordcfg_v30 as reader
from localcamhub_app.cameras import sd_recordings
from test_native_recordcfg_contract import wire
from runtime_test_support import RUNTIME_SOURCES

ACK = struct.pack('!4I', 16, 0x5a5a, 1, 0)
ACK_7F = struct.pack('!4I', 17, 0, 1, 99) + b'\x7f'
NEGATIVE = struct.pack('!4I', 16, 0, 0, 0)
UNKNOWN = struct.pack('!4I', 16, 0, 3, 0)
TRUNCATED = struct.pack('!4I', 24, 0, 1, 0) + bytes(4)


class FakeCamera:
    """Sequential loopback peer answering GET1004/SET1005 from in-memory state."""
    def __init__(self, state, sets=(), gets=()):
        self.state = bytes(state);self.sets = list(sets);self.gets = list(gets)
        self.requests = [];self.connections = 0
        self.listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.listener.bind(('127.0.0.1', 0));self.listener.listen(4)
        self.port = self.listener.getsockname()[1]
        self.thread = threading.Thread(target=self._serve, daemon=True);self.thread.start()

    def close(self):
        self.listener.close();self.thread.join(5)

    @staticmethod
    def _exact(conn, count):
        data = bytearray()
        while len(data) < count:
            chunk = conn.recv(count - len(data))
            if not chunk:return None
            data.extend(chunk)
        return bytes(data)

    def _serve(self):
        while True:
            try:conn, _ = self.listener.accept()
            except OSError:return
            self.connections += 1
            with conn:
                try:self._handle(conn)
                except OSError:pass

    def _handle(self, conn):
        conn.settimeout(5)
        head = self._exact(conn, 16)
        if head is None:return
        rest = self._exact(conn, struct.unpack_from('!I', head)[0] - 16)
        packet = head + (rest or b'');command = struct.unpack_from('!I', packet, 12)[0]
        self.requests.append((command, packet))
        if command == target.WIRE_GET:
            action = self.gets.pop(0) if self.gets else 'ok'
            if callable(action):action(self);action = 'ok'
            if action == 'close':return
            conn.sendall(struct.pack('!4I', 16 + len(self.state), 0x77, 1, 0) + self.state)
        elif command == target.WIRE_SET:
            action = self.sets.pop(0) if self.sets else {'store': True, 'reply': ACK}
            if action.get('store'):self.state = action.get('transform', lambda body: body)(packet[36:])
            if action.get('hold'):time.sleep(action['hold'])
            if action.get('reply') is None:return
            conn.sendall(action['reply'])
        else:return
        while conn.recv(4096):pass

    def commands(self):return [command for command, _ in self.requests]

    def set_packets(self):return [packet for command, packet in self.requests if command == target.WIRE_SET]


class LoopbackWire(native.Wire):
    def __init__(self, port, deadline, stop=None, idle=8):
        self.deadline = deadline;self.stop = stop;self.idle = idle;self.last = time.monotonic();self.sock = None;self.on_tick = None
        self.check()
        try:self.sock = socket.create_connection(('127.0.0.1', port), timeout=2);self.sock.settimeout(1)
        except OSError:raise native.NativeNetworkError('Collegamento non disponibile.') from None


class LoopbackSession(native.Session):
    """Pre-authorized synthetic session; TEST-NET host is never dialed."""
    def __init__(self, port, refuse_after=None):
        super().__init__({'host': '192.0.2.55', 'username': 'synthetic', 'password': 'synthetic-only'}, deadline=time.monotonic() + 60)
        self.session_id = b'\1\2\3\4';self.key = b'0123456789abcdef';self.seed = 12345678;self.local_ip = b'\4\3\2\1'
        self.port = port;self.opens = 0;self.refuse_after = refuse_after

    def login(self):raise AssertionError('Synthetic session is already authorized.')

    @contextmanager
    def wire(self, idle=8):
        self.opens += 1
        if self.refuse_after is not None and self.opens > self.refuse_after:
            raise native.NativeNetworkError('Collegamento non disponibile.')
        transport = LoopbackWire(self.port, self.deadline, self.stop, idle)
        try:yield transport
        finally:transport.close()


def original_wire():return wire(7, alias=True, reserved=True)


class ApplyLoopbackTests(unittest.TestCase):
    def setUp(self):
        self.loads = []
        def trap(*args, **kwargs):
            self.loads.append(args);raise AssertionError('Vendor SDK load attempted.')
        real = socket.create_connection
        def guarded(address, *args, **kwargs):
            if address[0] != '127.0.0.1' or not hasattr(self, 'camera') or address[1] != self.camera.port:
                raise AssertionError('Non-loopback destination refused: %r' % (address,))
            return real(address, *args, **kwargs)
        patches = [mock.patch.object(socket, 'create_connection', guarded), mock.patch.object(ctypes, 'CDLL', trap),
                   mock.patch.object(sd_recordings, 'library', trap)]
        if hasattr(ctypes, 'WinDLL'):patches.append(mock.patch.object(ctypes, 'WinDLL', trap))
        for patch in patches:
            patch.start();self.addCleanup(patch.stop)
        self.original = original_wire();self.revision = hashlib.sha256(self.original).hexdigest()

    def start(self, sets=(), gets=(), state=None, **session):
        self.camera = FakeCamera(self.original if state is None else state, sets, gets);self.addCleanup(self.camera.close)
        self.session = LoopbackSession(self.camera.port, **session)
        return self.session

    def run_apply(self, changes, **kwargs):
        return target.apply(self.session, 1, self.original, self.revision, changes, _allow_write=True, **kwargs)

    def assertNoSDK(self):
        self.assertEqual(self.loads, [])

    def test_success_sends_one_exact_SET_and_verifies(self):
        self.start()
        schedule = target.schedule_text(target.wire_to_abi(self.original));schedule[2][1] = '03:30-05:00/1'
        data = reader.decode(self.original);day3 = data['days'][3]
        changes = {'enabled': 1 - data['record_enabled_code'], 'audio': 1 - data['audio_record_code'],
                   'stream': (data['stream_type_code'] + 1) % 4, 'post': 6 if data['post_record_code'] != 6 else 5,
                   'pre': (data['pre_record_code'] + 1) % 8, 'all_day_3': 1 - day3['all_day_code'], 'type_3': 13, 'schedule': schedule}
        outcome = self.run_apply(changes)
        self.assertTrue(outcome['verified']);self.assertIsNone(outcome['restore'])
        self.assertEqual(self.camera.commands(), [target.WIRE_GET, target.WIRE_SET, target.WIRE_GET])
        packet = self.camera.set_packets()[0]
        abi, body, changed = target.prepare(self.original, changes)
        self.assertEqual(packet, target.encode_request(self.session.command(target.WIRE_SET)[:32], 1, abi))
        self.assertEqual(packet[8:12], self.session.command(target.WIRE_SET)[8:12])
        self.assertEqual(struct.unpack_from('!H', packet, 30)[0], 1);self.assertEqual(packet[36:], body)
        self.assertEqual(sorted(changed), sorted(changes))
        # Unchanged reserved bytes and the wire alias 9 reach the camera untouched.
        self.assertEqual((body[10], body[11], body[40], body[41:44], body[507]), (9, 155, 9, b'XYZ', 200))
        self.assertEqual(struct.unpack_from('!I', body, 484)[0], changes['post']);self.assertEqual(body[36 + (2 * 8 + 1) * 8:][:5], bytes((3, 30, 5, 0, 1)))
        self.assertEqual(outcome['revision_after'], hashlib.sha256(self.camera.state).hexdigest())
        self.assertTrue(outcome['reread_identical_to_sent']);self.assertEqual(outcome['_wire'], self.camera.state)
        self.assertEqual(self.session.opens, 3);self.assertNoSDK()

    def test_payload_ACK_form_and_semantic_alias_are_accepted(self):
        # Camera stores intelligent as wire alias 9 although 6 was sent.
        def alias(body):
            out = bytearray(body);out[10 + 4 * 4] = 9 if out[10 + 4 * 4] == 6 else out[10 + 4 * 4];return bytes(out)
        self.start(sets=[{'store': True, 'transform': alias, 'reply': ACK_7F}])
        outcome = self.run_apply({'type_4': 6})
        self.assertTrue(outcome['verified']);self.assertFalse(outcome['reread_identical_to_sent'])
        self.assertEqual(outcome['ack']['origin'], 'positive_payload_ACK_form_measured_on_other_SETs');self.assertNoSDK()

    def test_changed_revision_is_refused_before_any_SET(self):
        other = bytearray(self.original);other[497] ^= 1
        self.start(state=bytes(other))
        with self.assertRaises(target.RevisionChanged) as caught:self.run_apply({'enabled': 0})
        self.assertFalse(caught.exception.outcome['sent'])
        self.assertEqual(self.camera.commands(), [target.WIRE_GET]);self.assertNoSDK()

    def test_failed_pre_read_sends_nothing(self):
        self.start(gets=['close'])
        with self.assertRaises(target.WriteNotSent) as caught:self.run_apply({'enabled': 0})
        self.assertNotIsInstance(caught.exception, target.RevisionChanged)
        self.assertEqual(self.camera.commands(), [target.WIRE_GET]);self.assertFalse(caught.exception.outcome['sent'])

    def test_connection_unavailable_for_SET_reports_not_sent(self):
        self.start(refuse_after=1)
        with self.assertRaises(target.WriteNotSent) as caught:self.run_apply({'enabled': 0})
        self.assertEqual(caught.exception.outcome['ack']['result'], 'not_sent')
        self.assertEqual(self.camera.commands(), [target.WIRE_GET])

    def test_unknown_ACK_is_uncertain_without_retry_reread_or_restore(self):
        for reply in (UNKNOWN, struct.pack('!4I', 17, 0, 1, 99) + b'\x80', struct.pack('!4I', 20, 0, 1, 0) + bytes(4)):
            with self.subTest(reply=reply.hex()):
                self.start(sets=[{'store': True, 'reply': reply}])
                with self.assertRaises(target.WriteUncertain) as caught:self.run_apply({'enabled': 0})
                self.assertIn('rileggere', str(caught.exception))
                self.assertEqual(self.camera.commands(), [target.WIRE_GET, target.WIRE_SET])
                self.assertTrue(caught.exception.outcome['sent']);self.assertIsNone(caught.exception.outcome['restore'])
        self.assertNoSDK()

    def test_connection_closed_after_send_is_uncertain(self):
        for action in ({'store': True, 'reply': None}, {'store': False, 'reply': None, 'hold': .2}, {'store': True, 'reply': TRUNCATED}):
            with self.subTest(action=action):
                self.start(sets=[action])
                with self.assertRaises(target.WriteUncertain) as caught:self.run_apply({'audio': 1})
                self.assertEqual(caught.exception.outcome['ack']['result'], 'uncertain')
                self.assertEqual(len(self.camera.set_packets()), 1)
                self.assertEqual(self.camera.commands(), [target.WIRE_GET, target.WIRE_SET])
        self.assertNoSDK()

    def test_complete_negative_ACK_is_rejection_without_retry(self):
        self.start(sets=[{'store': False, 'reply': NEGATIVE}])
        with self.assertRaises(target.WriteRejected) as caught:self.run_apply({'post': 0})
        self.assertEqual(caught.exception.outcome['ack']['origin'], 'status0_negative_ACK_by_analogy')
        self.assertEqual(self.camera.commands(), [target.WIRE_GET, target.WIRE_SET])

    def test_reread_difference_restores_original_bytes_once(self):
        def ignore_audio(body):
            out = bytearray(body);out[497] = self.original[497];out[492:496] = b'\0\0\0\1';return bytes(out)
        self.start(sets=[{'store': True, 'transform': ignore_audio, 'reply': ACK}])
        with self.assertRaises(target.WriteNotVerified) as caught:self.run_apply({'audio': 1 - self.original[497], 'post': 5})
        outcome = caught.exception.outcome
        self.assertIn('audio_record_code', outcome['mismatched_fields']);self.assertIn('device_auto_delete_days_code', outcome['mismatched_fields'])
        self.assertEqual(outcome['restore']['reread'], 'identical');self.assertTrue(outcome['restore']['restored'])
        self.assertIn('ripristinati', str(caught.exception))
        self.assertEqual(self.camera.commands(), [target.WIRE_GET, target.WIRE_SET, target.WIRE_GET, target.WIRE_SET, target.WIRE_GET])
        self.assertEqual(self.camera.set_packets()[1][36:], self.original);self.assertEqual(self.camera.state, self.original)
        self.assertEqual(outcome['revision_after'], self.revision);self.assertNoSDK()

    def test_failed_restore_is_reported_and_never_repeated(self):
        def drop(body):
            out = bytearray(body);out[498] = 3;return bytes(out)
        for restore in ({'store': False, 'reply': NEGATIVE}, {'store': False, 'reply': None}, {'store': True, 'transform': drop, 'reply': ACK},
                        {'store': True, 'reply': UNKNOWN}):
            with self.subTest(restore=restore):
                self.start(sets=[{'store': True, 'transform': drop, 'reply': ACK}, restore])
                with self.assertRaises(target.WriteNotVerified) as caught:self.run_apply({'stream': 1})
                report = caught.exception.outcome['restore']
                self.assertTrue(report['attempted']);self.assertFalse(report['restored'])
                self.assertIn('ripristino non e', str(caught.exception))
                self.assertEqual(len(self.camera.set_packets()), 2)
                self.assertEqual(self.camera.set_packets()[1][36:], self.original)
        self.assertNoSDK()

    def test_restore_reread_failure_is_not_claimed_restored(self):
        def drop(body):
            out = bytearray(body);out[4:8] = self.original[4:8];out[498] = 3;return bytes(out)
        self.start(sets=[{'store': True, 'transform': drop, 'reply': ACK}], gets=['ok', 'ok', 'close'])
        with self.assertRaises(target.WriteNotVerified) as caught:self.run_apply({'stream': 1})
        self.assertEqual(caught.exception.outcome['restore']['reread'], 'failed')
        self.assertFalse(caught.exception.outcome['restore']['restored'])

    def test_camera_ignoring_the_write_needs_no_restore(self):
        self.start(sets=[{'store': False, 'reply': ACK}])
        with self.assertRaises(target.WriteNotVerified) as caught:self.run_apply({'enabled': 0 if self.original[7] else 1})
        self.assertEqual(caught.exception.outcome['restore'], {'attempted': False, 'reason': 'camera_unchanged', 'restored': True})
        self.assertEqual(len(self.camera.set_packets()), 1)

    def test_failed_reread_after_positive_ACK_is_uncertain_without_restore(self):
        self.start(gets=['ok', 'close'])
        with self.assertRaises(target.WriteUncertain) as caught:self.run_apply({'enabled': 0 if self.original[7] else 1})
        self.assertIsNone(caught.exception.outcome['restore'])
        self.assertEqual(self.camera.commands(), [target.WIRE_GET, target.WIRE_SET, target.WIRE_GET])

    def test_other_channel_is_serialized_in_header_and_tail(self):
        self.start()
        target.apply(self.session, 2, self.original, self.revision, {'pre': 0}, _allow_write=True)
        get, packet = self.camera.requests[0][1], self.camera.set_packets()[0]
        self.assertEqual(get[32:], struct.pack('!I', 2))
        self.assertEqual((struct.unpack_from('!H', packet, 30)[0], packet[32:36]), (2, struct.pack('!I', 2)))


class GuardTests(unittest.TestCase):
    class Trap:
        def __getattribute__(self, name):raise AssertionError('Argument access forbidden')

    def test_write_requires_exact_private_opt_in_before_argument_access(self):
        for flag in (False, 1, 'true', None):
            with self.subTest(flag=flag), self.assertRaises(target.PhysicalWriteBlocked):
                target.apply(self.Trap(), self.Trap(), self.Trap(), self.Trap(), self.Trap(), _allow_write=flag)
        with self.assertRaises(target.PhysicalWriteBlocked):target.apply(self.Trap(), 1, b'', '', {})
        with self.assertRaises(TypeError):target.apply(self.Trap(), 1, b'', '', {}, True)

    def test_invalid_input_never_opens_a_connection(self):
        raw = original_wire();revision = hashlib.sha256(raw).hexdigest()
        class Device:
            opens = 0
            def wire(self):Device.opens += 1;raise AssertionError('No I/O expected')
            def command(self, number, tail=b''):return bytes(32) + tail
        cases = [(1, raw, 'bad', {'enabled': 0}, target.RecordingError), (0, raw, revision, {'enabled': 0}, ValueError),
                 (1, bytearray(raw), revision, {'enabled': 0}, target.RecordingError),
                 (1, raw, revision, {}, target.ChangeError), (1, raw, revision, {'unknown': 1}, target.ChangeError),
                 (1, raw, revision, {'enabled': True}, target.ChangeError), (1, raw, revision, {'post': 7}, target.ChangeError),
                 (1, raw, revision, {'type_0': 5}, target.ChangeError), (1, raw, revision, {'stream': 4}, target.ChangeError),
                 (1, raw, revision, {'schedule': [['00:00-24:00/0'] * 8] * 6}, target.ChangeError)]
        for channel, blob, rev, changes, error in cases:
            with self.subTest(changes=changes, channel=channel), self.assertRaises(error):
                target.apply(Device(), channel, blob, rev, changes, _allow_write=True)
        self.assertEqual(Device.opens, 0)

    def test_unchanged_values_send_nothing(self):
        raw = original_wire();revision = hashlib.sha256(raw).hexdigest();abi = target.wire_to_abi(raw)
        class Device:
            def wire(self):raise AssertionError('No I/O expected')
            def command(self, *args):raise AssertionError('No I/O expected')
        changes = {'stream': raw[498], 'schedule': target.schedule_text(abi), 'type_0': raw[10]}
        outcome = target.apply(Device(), 1, raw, revision, changes, _allow_write=True)
        self.assertEqual((outcome['sent'], outcome['verified'], outcome['changed_keys']), (False, True, []))

    def test_reachable_only_through_the_native_settings_gate(self):
        # Agganciato: l'unico modulo applicativo che la nomina e' camera_native_settings
        # (Settings._write_recording), raggiungibile solo da camera_control.run(...,
        # _native_settings=True). Rotte, worker e default: test_native_write_gate.
        naming = {path.name for path in RUNTIME_SOURCES if not path.name.startswith('test_')
                  and path.name != 'camera_native_recordcfg_set.py' and 'camera_native_recordcfg_set' in path.read_text(encoding='utf-8-sig')}
        self.assertEqual(naming, {'camera_native_settings.py'})
        from localcamhub_app.cameras.hikvision import camera_native_settings
        self.assertEqual(camera_native_settings.WRITERS['recording'], '_write_recording')


class SchemaParityTests(unittest.TestCase):
    """The writer covers exactly the fields camera_control.schema exposes."""
    def setUp(self):
        from localcamhub_app.cameras import camera_control
        self.control = camera_control;self.raw = original_wire();self.view = existing.view('recording', self.raw)
        self.fields, _ = camera_control.schema('recording', self.view, ET.Element('native'))

    def test_offsets_formats_and_options_match_schema(self):
        keys = {field['key'] for field in self.fields}
        self.assertEqual(keys, set(target.FIELDS) | {'schedule'})
        for field in self.fields:
            if field['key'] == 'schedule':
                self.assertEqual((field['_offset'], field['_stride']), (target.SCHEDULE, target.STRIDE));continue
            offset, fmt, allowed = target.FIELDS[field['key']]
            self.assertEqual((field['_offset'], field['_format']), (offset, fmt))
            self.assertEqual({option['value'] for option in field['options']}, set(allowed))
        schedule = next(field for field in self.fields if field['key'] == 'schedule')
        self.assertEqual(schedule['value'], target.schedule_text(self.view))

    def test_same_wire_as_existing_preserved_wire_update_for_every_field(self):
        values = {'enabled': 0 if self.view[4] else 1, 'audio': 0 if self.view[497] else 1, 'stream': 3,
                  'post': (self.view[484] + 1) % 7, 'pre': (self.view[488] + 1) % 8}
        for day in range(7):
            values['all_day_%d' % day] = 0 if self.view[8 + day * 4] else 1;values['type_%d' % day] = (0, 1, 2, 3, 4, 6, 13)[day]
        schedule = target.schedule_text(self.view);schedule[6][7] = '22:00-24:00/2';schedule[0] = ['00:00-00:00/0'] * 8
        values['schedule'] = schedule
        fields = {field['key']: field for field in self.fields}
        for key, value in values.items():
            with self.subTest(key=key):
                after = bytearray(self.view);self.control.encode(after, fields[key], value)
                expected = existing.update('recording', self.raw, self.view, bytes(after), self.fields)
                changes = target.changes_from_view(self.raw, self.view, bytes(after))
                self.assertEqual(list(changes), [key])
                self.assertEqual(target.prepare(self.raw, changes)[1], expected)
        after = bytearray(self.view)
        for key, value in values.items():self.control.encode(after, fields[key], value)
        changes = target.changes_from_view(self.raw, self.view, bytes(after))
        self.assertEqual(target.prepare(self.raw, changes)[1], existing.update('recording', self.raw, self.view, bytes(after), self.fields))

    def test_schedule_validation_matches_control_encode(self):
        field = next(field for field in self.fields if field['key'] == 'schedule')
        for day0 in (['08:00-12:00/1', '11:00-13:00/0'] + ['00:00-00:00/0'] * 6, ['24:01-24:00/0'] + ['00:00-00:00/0'] * 7,
                     ['10:00-09:00/0'] + ['00:00-00:00/0'] * 7, ['05:00-05:00/0'] + ['00:00-00:00/0'] * 7,
                     ['5:00-06:00/0'] + ['00:00-00:00/0'] * 7, ['05:00-06:00/7'] + ['00:00-00:00/0'] * 7):
            schedule = target.schedule_text(self.view);schedule[1] = day0
            with self.subTest(day0=day0):
                with self.assertRaises(ValueError):self.control.encode(bytearray(self.view), field, schedule)
                with self.assertRaises(target.ChangeError):target.prepare(self.raw, {'schedule': schedule})

    def test_wire_alias_kept_only_where_present(self):
        schedule = target.schedule_text(self.view)
        self.assertTrue(schedule[0][0].endswith('/9'))
        schedule[3][3] = '10:00-11:00/1'
        _, body, _ = target.prepare(self.raw, {'schedule': schedule})
        self.assertEqual(body[40], 9)
        schedule[3][4] = '12:00-13:00/9'
        with self.assertRaises(target.ChangeError):target.prepare(self.raw, {'schedule': schedule})

    def test_out_of_field_view_changes_are_refused(self):
        for offset in (0, 11, 41, 492, 496, 500, 507):
            after = bytearray(self.view);after[offset] ^= 1
            with self.subTest(offset=offset), self.assertRaises(target.RecordingError):
                target.changes_from_view(self.raw, self.view, bytes(after))
        with self.assertRaises(target.RecordingError):target.changes_from_view(self.raw, bytes(508), self.view)

    def test_mismatch_comparison_is_semantic(self):
        alias = bytearray(self.raw);alias[10] = 6
        self.assertEqual(target.mismatches(self.raw, bytes(alias)), [])
        other = bytearray(self.raw);other[497] ^= 1
        self.assertEqual(target.mismatches(self.raw, bytes(other)), ['audio_record_code', 'audio_record_enabled'])
        self.assertEqual(target.mismatches(self.raw, bytes(507)), ['structure'])


if __name__ == '__main__':
    unittest.main()
