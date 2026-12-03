# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Long-connection model on loopback fakes: bounded state machine, statuses, write gate.

Synthetic descriptors only; LONG_CONNECTIONS stays empty until a start command and its
block kinds are measured. Never a camera, never the vendor DLL.
"""
import struct
import unittest

from localcamhub_app.cameras.hikvision import camera_native_config as config
from localcamhub_app.cameras.hikvision import camera_native_remote_config as remote
from native_control_test_support import frame
from test_native_config import ConfigCamera, session

START = 0x7f0001  # synthetic wire word, not an SDK command
DESCRIPTOR = remote.LongConnection('synthetic', START, evidence=('synthetic loopback test descriptor',))
WRITER = remote.LongConnection('synthetic-writer', START, send_kind=30, evidence=('synthetic',))
ACK = struct.pack('!4I', 16, 1, 1, 0)


def block(kind, payload=b''):
    return struct.pack('!2I', 8 + len(payload), kind) + payload


class RemoteConfigTests(unittest.TestCase):
    def open(self, reply, descriptor=DESCRIPTOR, **options):
        self.camera = ConfigCamera({START: reply}).__enter__()
        self.addCleanup(self.camera.__exit__, None, None, None)
        self.device = session(); self.addCleanup(self.device.close)
        handle = remote.open_long_connection(self.device, descriptor, b'cond', **options)
        self.addCleanup(lambda: handle in remote._handles and remote.stop_remote_config(handle))
        return handle

    def test_begin_data_end_sequence(self):
        handle = self.open([ACK, block(25), block(27, b'one'), block(27, b'two'), block(26)])
        self.assertEqual(remote.get_remote_config_state(handle), remote.STATE_PROCESSING)
        self.assertEqual(remote.get_next_remote_config(handle, 64), (remote.NEXT_SUCCESS, b'one'))
        self.assertEqual(remote.get_next_remote_config(handle, 64), (remote.NEXT_SUCCESS, b'two'))
        self.assertEqual(remote.get_next_remote_config(handle, 64), (remote.NEXT_FINISH, b''))
        self.assertEqual(remote.get_next_remote_config(handle, 64), (remote.NEXT_FINISH, b''))
        self.assertEqual(remote.get_remote_config_state(handle), remote.STATE_SUCCESS)
        sent = self.camera.sent(START)
        self.assertEqual(len(sent), 1); self.assertEqual(sent[0][32:], b'cond')
        self.assertTrue(remote.stop_remote_config(handle))
        with self.assertRaises(remote.InvalidHandle):
            remote.get_next_remote_config(handle, 64)

    def test_need_wait_then_data_and_bounded_waits(self):
        handle = self.open([ACK, block(25), 1.2, block(27, b'late'), block(26)], poll=.3, max_waits=10)
        statuses = []
        for _ in range(12):
            status, data = remote.get_next_remote_config(handle, 64); statuses.append(status)
            if status == remote.NEXT_SUCCESS:
                self.assertEqual(data, b'late'); break
        self.assertIn(remote.NEXT_NEED_WAIT, statuses); self.assertEqual(statuses[-1], remote.NEXT_SUCCESS)
        silent = self.open([ACK, block(25)], poll=.2, max_waits=2)
        results = [remote.get_next_remote_config(silent, 64)[0] for _ in range(4)]
        self.assertEqual(results[:2], [remote.NEXT_NEED_WAIT] * 2); self.assertEqual(results[2:], [remote.NEXT_FAILED] * 2)
        self.assertEqual(remote.get_remote_config_state(silent), remote.STATE_FAILED)

    def test_buffer_too_small_keeps_the_item(self):
        handle = self.open([ACK, block(25), block(27, b'x' * 40), block(26)])
        with self.assertRaises(remote.BufferTooSmall):
            remote.get_next_remote_config(handle, 8)
        self.assertEqual(remote.get_next_remote_config(handle, 40), (remote.NEXT_SUCCESS, b'x' * 40))

    def test_unmeasured_shapes_fail_the_handle(self):
        cases = {'data_before_begin': [ACK, block(27, b'a')], 'unknown_kind': [ACK, block(25), block(99)],
                 'end_with_payload': [ACK, block(25), block(26, b'z')], 'eof': [ACK, block(25), 'close'],
                 'bad_size': [ACK, struct.pack('!2I', 4, 27)]}
        for label, reply in cases.items():
            with self.subTest(label=label):
                handle = self.open(reply)
                self.assertEqual(remote.get_next_remote_config(handle, 64), (remote.NEXT_FAILED, b''))
                self.assertEqual(remote.get_remote_config_state(handle), remote.STATE_FAILED)
                self.assertEqual(len(self.camera.sent(START)), 1)

    def test_start_without_positive_ACK_is_failed_and_never_restarted(self):
        for label, reply in {'status2': frame(1, 2), 'status3': struct.pack('!4I', 16, 0, 3, 0), 'eof': 'close'}.items():
            with self.subTest(label=label):
                handle = self.open(reply, ack_timeout=1)
                self.assertEqual(remote.get_remote_config_state(handle), remote.STATE_FAILED)
                self.assertEqual(remote.get_next_remote_config(handle, 64), (remote.NEXT_FAILED, b''))
                self.assertEqual(len(self.camera.sent(START)), 1)

    def test_item_bound(self):
        bounded = remote.LongConnection('bounded', START, max_items=2)
        handle = self.open([ACK, block(25)] + [block(27, b'i')] * 3 + [block(26)], descriptor=bounded)
        results = [remote.get_next_remote_config(handle, 8)[0] for _ in range(3)]
        self.assertEqual(results, [remote.NEXT_SUCCESS, remote.NEXT_SUCCESS, remote.NEXT_FAILED])

    def test_write_gates(self):
        with self.assertRaises(config.WriteBlocked):
            remote.open_long_connection(None, WRITER, b'')
        handle = self.open([ACK, block(25)])
        with self.assertRaises(config.WriteBlocked):
            remote.send_remote_config(handle, b'data')
        with self.assertRaises(config.WriteBlocked):
            remote.send_with_recv_remote_config(handle, b'data', 64)
        with self.assertRaises(remote.InvalidState):
            remote.send_remote_config(handle, b'data', _allow_write=True)  # descriptor without sends

    def test_send_and_send_with_recv_on_a_writer_descriptor(self):
        class Sock:
            def __init__(self, data):self.data = bytearray(data)
            def settimeout(self, value):pass
            def recv(self, count):
                chunk = bytes(self.data[:count]); del self.data[:count]; return chunk
        class Wire:
            def __init__(self, data):self.sock = Sock(data); self.sent = []
            def send(self, data):self.sent.append(data)
        item = remote.RemoteConfig(None, WRITER)
        item.state = remote.STARTED; item.begun = True; item._wire = Wire(block(27, b'answer'))
        handle = remote._register(item); self.addCleanup(lambda: handle in remote._handles and remote.stop_remote_config(handle))
        self.assertTrue(remote.send_remote_config(handle, b'abc', _allow_write=True))
        self.assertEqual(item._wire.sent, [block(30, b'abc')])
        self.assertEqual(remote.send_with_recv_remote_config(handle, b'q', 64, _allow_write=True), (remote.NEXT_SUCCESS, b'answer'))
        self.assertEqual(item._wire.sent[-1], block(30, b'q'))
        with self.assertRaises(config.InputPolicyError):
            remote.send_remote_config(handle, b'x' * (WRITER.max_input + 1), _allow_write=True)
        class Broken(Wire):
            def send(self, data):raise OSError('reset')
        item._wire = Broken(b'')
        with self.assertRaises(OSError):
            remote.send_remote_config(handle, b'abc', _allow_write=True)
        self.assertEqual(remote.get_remote_config_state(handle), remote.STATE_FAILED)
        with self.assertRaises(remote.InvalidState):
            remote.send_remote_config(handle, b'abc', _allow_write=True)

    def test_unknown_sdk_commands_and_handles(self):
        self.assertEqual(remote.LONG_CONNECTIONS, {})
        with self.assertRaises(config.UnknownCommand):
            remote.start_remote_config(None, 6161)
        for handle in (0, -1, 'x', None, 10 ** 9):
            with self.subTest(handle=handle), self.assertRaises(remote.InvalidHandle):
                remote.get_remote_config_state(handle)
        with self.assertRaises(remote.InvalidHandle):
            remote.close_long_cfg_handle(-1)

    def test_close_long_cfg_handle_releases(self):
        handle = self.open([ACK, block(25)])
        before = remote.open_handles()
        self.assertTrue(remote.close_long_cfg_handle(handle))
        self.assertEqual(remote.open_handles(), before - 1)

    def test_handle_limit(self):
        handles = [self.open([ACK, block(25)]) for _ in range(remote.MAX_HANDLES - remote.open_handles())]
        self.assertTrue(handles)
        with self.assertRaises(remote.RemoteConfigError):
            remote.open_long_connection(self.device, DESCRIPTOR, b'')

    def test_transitions_are_closed(self):
        self.assertEqual(remote.TRANSITIONS[remote.STOPPED], frozenset())
        for state in (remote.FINISHED, remote.FAILED):
            self.assertEqual(remote.TRANSITIONS[state], {remote.STOPPED})


if __name__ == '__main__':
    unittest.main()
