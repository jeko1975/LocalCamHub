# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Native alarm family on loopback TCP fake peers. No camera, no SDK, synthetic data only."""
import json
from pathlib import Path
import queue
import socket
import struct
import threading
import time
import unittest
from localcamhub_app.cameras.hikvision import camera_native_alarm as alarm

DOC_HOST = '192.0.2.10'


class Device:
    """Logged-in session stand-in: ``host``, ``command`` and the second login reply body
    (``login_info``, all zero: every arming login gate clear) are used by the module."""
    host = DOC_HOST; session_id = b'\1\2\3\4'; local_ip = bytes((1, 0, 0, 127)); serial = b'SYNTH-1'
    login_info = bytes(252)

    def command(self, number, tail=b''):
        body = self.local_ip + self.session_id + bytes(8) + tail
        return struct.pack('!4I', 16 + len(body), 0x63000000, 0, number) + body


class Peer:
    """Loopback fake device. ``replies`` maps command -> bytes, 'close' or 'silent'."""
    def __init__(self, replies=None):
        self.replies = dict(replies or {}); self.requests = []; self.connections = queue.Queue(); self.lock = threading.Lock()
        self.server = socket.socket(); self.server.bind(('127.0.0.1', 0)); self.server.listen(8); self.port = self.server.getsockname()[1]
        self.after = {}; threading.Thread(target=self._accept, daemon=True).start()

    def connect(self, host, timeout):
        if host != DOC_HOST:
            raise AssertionError('non-synthetic destination')
        return socket.create_connection(('127.0.0.1', self.port), timeout=timeout)

    def close(self):
        self.server.close()

    def _accept(self):
        while True:
            try:
                conn, _ = self.server.accept()
            except OSError:
                return
            threading.Thread(target=self._serve, args=(conn,), daemon=True).start()

    def _serve(self, conn):
        try:
            head = _exact(conn, 16)
            if head is None:
                return
            size, _, _, command = struct.unpack('!4I', head)
            packet = head + (_exact(conn, size - 16) or b'')
            with self.lock:
                self.requests.append(packet)
            reply = self.replies.get(command, struct.pack('!4I', 16, 1, 1, 0))
            if reply == 'close':
                conn.close(); return
            if reply == 'silent':
                time.sleep(2); conn.close(); return
            conn.sendall(reply); self.connections.put(conn)
        except OSError:
            pass


def _exact(sock, count):
    data = bytearray()
    while len(data) < count:
        chunk = sock.recv(count - len(data))
        if not chunk:
            return None
        data.extend(chunk)
    return bytes(data)


def wait(predicate, timeout=3):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if predicate():
            return True
        time.sleep(.01)
    return False


class Serializers(unittest.TestCase):
    def test_setup_param_layouts_and_validation(self):
        raw = alarm.setup_param_abi(alarm.SetupAlarmParam(level=1, ret_alarm_type_v40=1, task_no=0x1234, deploy_type=1))
        self.assertEqual(raw.hex(), '14000000' '0100010000000000' '3412' '01' '000000' '0000')
        v50 = alarm.setup_param_abi(alarm.SetupAlarmParam(level=2), v50=True)
        self.assertEqual((len(v50), v50[:4], v50[20:]), (148, struct.pack('<I', 148), bytes(128)))
        self.assertEqual(alarm.setup_param_from_abi(raw).task_no, 0x1234)
        for bad in ({'level': 3}, {'support': 4}, {'task_no': 1 << 16}, {'deploy_type': True}):
            with self.assertRaises(ValueError):
                alarm.setup_param_abi(alarm.SetupAlarmParam(**bad))
        with self.assertRaises(ValueError):
            alarm.setup_param_from_abi(raw[:19])

    def test_arm_request_is_header_only(self):
        packet = alarm.arm_request(Device())
        self.assertEqual((len(packet), struct.unpack_from('!I', packet, 12)[0], packet[32:]), (32, 0x111020, b''))

    def test_alarmer_layout(self):
        raw = alarm.Alarmer(user_id=3, serial=b'SER', device_ip='192.0.2.10', link_port=8000).abi()
        self.assertEqual(len(raw), 372)
        self.assertEqual(raw[:8], bytes((1, 1, 0, 0, 0, 1, 1, 0)))
        self.assertEqual((struct.unpack_from('<i', raw, 8)[0], raw[12:15], struct.unpack_from('<H', raw, 102)[0]), (3, b'SER', 8000))
        self.assertEqual(raw[104:114], b'192.0.2.10')


class Decoding(unittest.TestCase):
    def test_v30_bitmaps_are_lsb_first_bytes_and_input_is_lowest_bit(self):
        payload = bytearray(100); struct.pack_into('!I', payload, 0, 3)
        payload[5] = 0x82; payload[36] = 0x01; payload[68] = 0x05; payload[88] = 0x03
        message = alarm.decode_alarm(104, payload)
        self.assertEqual(message.command, alarm.COMM_ALARM_V30)
        self.assertEqual(message.decoded['alarm_input'], 9)
        self.assertEqual(message.decoded['channels'], [1, 3])
        self.assertEqual(message.decoded['disks'], [33])  # disk 34 is beyond MAX_DISKNUM_V30
        self.assertEqual(message.decoded['alarm_type_name'], 'motion')
        self.assertEqual(len(message.buffer), 268)

    def test_v1_words_are_big_endian(self):
        payload = struct.pack('!6I', 2, 1 << 4, 0b1001, 1 << 15, 1 << 2, 0)
        message = alarm.decode_alarm(20, payload)
        self.assertEqual((message.decoded['alarm_input'], message.decoded['alarm_outputs'], message.decoded['record_channels'],
                          message.decoded['channels']), (4, [1, 4], [16], [3]))
        self.assertEqual(struct.unpack_from('<6I', message.buffer)[:2], (2, 4))

    def test_v40_lists_and_picture(self):
        head = bytearray(396); struct.pack_into('!IH6B', head, 0, 3, 2026, 11, 27, 1, 2, 3, 0); struct.pack_into('!2I', head, 12, 2, 3)
        message = alarm.decode_alarm(147, bytes(head) + struct.pack('!2I', 7, 9) + b'JPG')
        self.assertEqual((message.decoded['channels'], message.decoded['picture']), ([7, 9], b'JPG'))
        self.assertEqual(message.alarm_data, struct.pack('<2I', 7, 9) + b'JPG')
        self.assertEqual(message.buffer[152:160], bytes(8))  # pointers are not imitated
        with self.assertRaises(alarm.AlarmFrameError) as error:
            alarm.decode_alarm(147, bytes(head) + struct.pack('!I', 7))
        self.assertEqual(error.exception.kind, 'short')

    def test_unsupported_unknown_and_heartbeat(self):
        head = bytearray(396); struct.pack_into('!I', head, 0, 32)
        cases = ((147, bytes(head), 'unsupported'), (5, b'x', 'unknown_type'), (2, b'', 'heartbeat'), (104, bytes(99), 'short'))
        for kind, payload, expected in cases:
            with self.assertRaises(alarm.AlarmFrameError) as error:
                alarm.decode_alarm(kind, payload)
            self.assertEqual(error.exception.kind, expected)

    def test_alarm_out_replies(self):
        self.assertEqual(alarm.decode_alarm_out_v30(b'\x05'), bytes((1, 0, 1)) + bytes(93))
        self.assertEqual(alarm.decode_alarm_out_v1(b'\0\0\0\x0a'), bytes((0, 1, 0, 1)))
        for decoder, body in ((alarm.decode_alarm_out_v30, bytes(17)), (alarm.decode_alarm_out_v1, bytes(5))):
            with self.assertRaises(alarm.AlarmError) as error:
                decoder(body)
            self.assertEqual(error.exception.sdk_error, 43)


class Callbacks(unittest.TestCase):
    def test_v50_slots_replace_the_global_callback(self):
        registry = alarm.MessageCallbacks(); seen = []
        registry.set_v31(lambda *a: seen.append(('global', a[0], a[4])))
        message = alarm.decode_alarm(104, bytes(100))
        registry.dispatch(message, alarm.Alarmer()); self.assertEqual(seen, [('global', 0x4000, None)])
        registry.set_v50(3, lambda *a: seen.append(('v50_3', a[3]))); registry.set_v50(0, lambda *a: seen.append(('v50_0', a[3])))
        seen.clear(); registry.dispatch(message, alarm.Alarmer())
        self.assertEqual(seen, [('v50_0', 268), ('v50_3', 268)])
        for index in (-1, 16, True):
            with self.assertRaises(alarm.AlarmError) as error:
                registry.set_v50(index, print)
            self.assertEqual(error.exception.sdk_error, 17)

    def test_callback_exception_is_contained(self):
        registry = alarm.MessageCallbacks(); registry.set_v30(lambda *a: 1 / 0)
        self.assertEqual(registry.dispatch(alarm.decode_alarm(20, bytes(24)), alarm.Alarmer()), 0)
        self.assertEqual(registry.errors, 1)


class Arming(unittest.TestCase):
    def setUp(self):
        self.peer = Peer(); self.addCleanup(self.peer.close)

    def channel(self, registry=None, **options):
        return alarm.AlarmChannel(Device(), registry or alarm.MessageCallbacks(), _allow_arming=True, _connect=self.peer.connect, **options)

    def test_arming_needs_explicit_flag_before_anything(self):
        with self.assertRaises(alarm.AlarmError):
            alarm.AlarmChannel(Device(), alarm.MessageCallbacks(), _connect=self.peer.connect)
        self.assertEqual(self.peer.requests, [])

    def test_alarms_heartbeats_and_close_without_wire_command(self):
        registry = alarm.MessageCallbacks(); got = []
        registry.set_v31(lambda command, alarmer, buffer, length, user: got.append((command, alarmer.abi()[12:19], length)))
        channel = self.channel(registry, param=alarm.SetupAlarmParam(level=1)).open()
        conn = self.peer.connections.get(timeout=2)
        self.assertEqual(self.peer.requests[0][12:16], struct.pack('!I', 0x111020))
        self.assertEqual(len(self.peer.requests[0]), 32)
        conn.sendall(alarm.push_frame(2, b'') + alarm.push_frame(5, b'abc') + alarm.push_frame(104, bytes(100)) + alarm.push_frame(104, bytes(50)))
        self.assertTrue(wait(lambda: channel.stats['frames'] == 4))
        self.assertEqual(got, [(0x4000, b'SYNTH-1', 268)])
        self.assertEqual((channel.stats['heartbeats'], channel.stats['unknown_type'], channel.stats['short']), (1, 1, 1))
        conn.settimeout(2); channel.close()
        self.assertEqual(conn.recv(10), b'')  # nothing was written after the arming request
        self.assertEqual(channel.closed_reason, 'closed')
        with self.assertRaises(alarm.AlarmError):
            channel.close()

    def test_reply_statuses_follow_measured_sdk_errors(self):
        for status, expected in ((0, 9), (2, 2), (13, 23), (7, None)):
            self.peer.replies[0x111020] = struct.pack('!4I', 16, 1, status, 0)
            with self.assertRaises(alarm.AlarmError) as error:
                self.channel().open()
            self.assertEqual(error.exception.sdk_error, expected)
        self.peer.replies[0x111020] = 'close'
        with self.assertRaises(alarm.AlarmError) as error:
            self.channel().open()
        self.assertEqual(error.exception.sdk_error, 10)
        self.peer.replies[0x111020] = 'silent'
        with self.assertRaises(alarm.AlarmError) as error:
            self.channel(reply_timeout=.3).open()
        self.assertEqual(error.exception.sdk_error, 10)
        self.peer.replies[0x111020] = struct.pack('!4I', 40, 1, 1, 0) + bytes(24)
        with self.assertRaises(alarm.AlarmError) as error:
            self.channel().open()
        self.assertEqual(error.exception.outcome, 'unmeasured_reply')
        self.assertEqual(len(self.peer.requests), 7)  # one request per attempt, never retried

    def test_idle_and_oversized_frames_end_the_channel(self):
        channel = self.channel(idle_seconds=.4).open(); self.peer.connections.get(timeout=2)
        self.assertTrue(wait(lambda: channel.closed_reason == 'idle_timeout'))
        channel = self.channel(max_frame=64).open(); conn = self.peer.connections.get(timeout=2)
        conn.sendall(struct.pack('!2I', 65, 104))
        self.assertTrue(wait(lambda: channel.closed_reason == 'invalid_frame'))
        channel = self.channel().open(); conn = self.peer.connections.get(timeout=2); conn.close()
        self.assertTrue(wait(lambda: channel.closed_reason == 'connection_closed'))


class AlarmOutputs(unittest.TestCase):
    def setUp(self):
        self.peer = Peer(); self.addCleanup(self.peer.close)

    def test_get_and_guarded_set(self):
        self.peer.replies[0x111010] = struct.pack('!4I', 17, 0x77, 1, 0) + b'\x03'
        self.assertEqual(alarm.get_alarm_out_v30(Device(), _connect=self.peer.connect)[:3], bytes((1, 1, 0)))
        self.peer.replies[0x30402] = struct.pack('!4I', 20, 0x77, 1, 0) + b'\0\0\0\x01'
        self.assertEqual(alarm.get_alarm_out(Device(), _connect=self.peer.connect), bytes((1, 0, 0, 0)))
        with self.assertRaises(alarm.AlarmError):
            alarm.set_alarm_out(Device(), 0, 1, _connect=self.peer.connect)
        self.assertEqual(len(self.peer.requests), 2)
        for port, state in ((96, 1), (0, 2), (True, 1)):
            with self.assertRaises(ValueError):
                alarm.set_alarm_out(Device(), port, state, _allow_write=True, _connect=self.peer.connect)
        self.assertEqual(alarm.set_alarm_out(Device(), 0xff, 1, _allow_write=True, _connect=self.peer.connect)['physical_output_verified'], False)
        self.assertEqual(self.peer.requests[-1][12:16] + self.peer.requests[-1][32:], struct.pack('!I', 0x30401) + struct.pack('!2I', 0xff, 1))
        self.peer.replies[0x30401] = struct.pack('!4I', 16, 1, 2, 0)
        with self.assertRaises(alarm.AlarmError) as error:
            alarm.set_alarm_out(Device(), 0, 0, _allow_write=True, _connect=self.peer.connect)
        self.assertEqual(error.exception.sdk_error, 2)


class Listening(unittest.TestCase):
    def test_explicit_address_sources_and_measured_handle_codes(self):
        with self.assertRaises(ValueError):
            alarm.AlarmListener('0.0.0.0', 0, alarm.MessageCallbacks(), allowed_sources=['127.0.0.1'])
        with self.assertRaises(ValueError):
            alarm.AlarmListener('127.0.0.1', 0, alarm.MessageCallbacks(), allowed_sources=[])
        registry = alarm.ListenRegistry(); callbacks = alarm.MessageCallbacks()
        handle = registry.start('127.0.0.1', 0, callbacks, allowed_sources=['127.0.0.1'])
        port = registry.listeners[handle].port
        with self.assertRaises(alarm.AlarmError) as error:
            registry.start('127.0.0.1', port, callbacks, allowed_sources=['127.0.0.1'])
        self.assertEqual(error.exception.sdk_error, 17)
        with self.assertRaises(alarm.AlarmError) as error:
            registry.stop(handle + 55)
        self.assertEqual(error.exception.sdk_error, 17)
        self.assertTrue(registry.stop(handle))
        with self.assertRaises(alarm.AlarmError) as error:
            registry.stop(handle)
        self.assertEqual(error.exception.sdk_error, 12)

    def test_unmeasured_push_form_is_refused_unless_explicit(self):
        got = []; callbacks = alarm.MessageCallbacks(); callbacks.set_v30(lambda *a: got.append(a[0]))
        closed = alarm.AlarmListener('127.0.0.1', 0, callbacks, allowed_sources=['127.0.0.1']).start()
        conn = socket.create_connection(('127.0.0.1', closed.port), timeout=2); conn.sendall(alarm.push_frame(104, bytes(100)))
        self.assertTrue(wait(lambda: closed.stats['dropped'] == 1)); conn.close(); closed.stop_listen()
        listener = alarm.AlarmListener('127.0.0.1', 0, callbacks, allowed_sources=['127.0.0.1'], _allow_unmeasured_push_form=True).start()
        conn = socket.create_connection(('127.0.0.1', listener.port), timeout=2); conn.sendall(alarm.push_frame(104, bytes(100)))
        self.assertTrue(wait(lambda: got == [0x4000])); conn.close(); listener.stop_listen()

    def test_unauthorised_source_is_closed(self):
        callbacks = alarm.MessageCallbacks()
        listener = alarm.AlarmListener('127.0.0.1', 0, callbacks, allowed_sources=['192.0.2.99'], _allow_unmeasured_push_form=True).start()
        conn = socket.create_connection(('127.0.0.1', listener.port), timeout=2)
        self.assertTrue(wait(lambda: listener.stats['refused_source'] == 1)); conn.close(); listener.stop_listen()


class Session(unittest.TestCase):
    def test_alarm_session_keeps_login_serial(self):
        import native_control_test_support as support
        cls = alarm.session_class()
        with support.FakeCamera():
            session = cls(dict(support.ROW)).login()
            try:
                self.assertEqual(session.serial, b'')  # the fake login info carries no serial
                self.assertIsNotNone(session.session_id)
            finally:
                session.close()



GATES_FIXTURE = Path(__file__).resolve().parent / 'fixtures' / 'test_alarm_login_gates_fixtures.json'


class LoginGates(unittest.TestCase):
    """Arming form chosen by the login reply (tools/alarm_login_gates_capture.py fixture)."""
    @classmethod
    def setUpClass(cls):
        cls.data = json.loads(GATES_FIXTURE.read_text(encoding='utf-8'))

    def login(self, byte=None, bit=None):
        device = Device(); body = bytearray(self.data['login_body_size'])
        if byte is not None:
            body[byte] |= 1 << bit
        device.login_info = bytes(body)
        return device

    def test_gates_are_the_measured_bits(self):
        rows = self.data['rows']
        arming = set(); request = set()
        reference = rows['reference']
        for key in self.data['changed_bits']:
            row = rows['%d.%d' % tuple(key)]
            if any(row[name]['packets'] != reference[name]['packets'] for name in reference if name != 'AlarmSetupRequest'):
                arming.add(tuple(key))
            if row['AlarmSetupRequest']['packets'] != reference['AlarmSetupRequest']['packets']:
                request.add(tuple(key))
        self.assertEqual(arming, set(alarm.ARM_LOGIN_GATES))
        self.assertEqual(request, set(alarm.SETUP_REQUEST_LOGIN_GATES))

    def test_native_request_equals_the_sdk_when_every_gate_is_clear(self):
        packet = alarm.arm_request(self.login())
        for name, row in self.data['rows']['reference'].items():
            if name == 'AlarmSetupRequest':
                continue
            with self.subTest(api=name):
                self.assertEqual([(p['command'], p['size'], p['tail']) for p in row['packets']],
                                 [(int.from_bytes(packet[12:16], 'big'), len(packet), packet[32:].hex())])

    def test_gated_logins_are_refused_before_any_io(self):
        def connect(*_args):
            raise AssertionError('connection opened')
        from localcamhub_app.cameras.hikvision import camera_native_alarm_listen as listen
        for byte, bit in alarm.ARM_LOGIN_GATES:
            with self.assertRaises(alarm.ArmingNotMeasured):
                alarm.AlarmChannel(self.login(byte, bit), alarm.MessageCallbacks(), _allow_arming=True, _connect=connect).open()
        for byte, bit in alarm.SETUP_REQUEST_LOGIN_GATES:
            with self.assertRaises(alarm.ArmingNotMeasured):
                listen.alarm_setup_request(self.login(byte, bit), b'param', _allow_arming=True, _connect=connect)
        with self.assertRaises(alarm.ArmingNotMeasured):
            device = Device(); device.login_info = b''
            alarm.arm_request(device)
        # the other bits of the same bytes do not matter
        self.assertEqual(alarm.arm_request(self.login(100, 4))[12:16], alarm.ARM_COMMAND.to_bytes(4, 'big'))


if __name__ == '__main__':
    unittest.main()
