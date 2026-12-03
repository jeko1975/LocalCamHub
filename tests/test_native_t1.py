# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""T1 test session against the SDK capture (section 't1_test').

test_rest_functions_sdk_fixtures.json was recorded by tools/rest_functions_sdk_capture.py
from HCNetSDK V6.1.9.4 on a loopback fake device with synthetic data. These tests never
load the DLL: they replay the device side of every scenario on a socket pair and compare
the native session's request, status, send and stop with what the SDK did.
"""
from contextlib import contextmanager
import json
from pathlib import Path
import socket
import struct
import sys
import threading
import time
import unittest

from localcamhub_app.cameras.hikvision import camera_native as native
from localcamhub_app.cameras.hikvision import camera_native_t1 as t1

ROOT = Path(__file__).resolve().parents[1]
FIXTURE_DIR = Path(__file__).resolve().parent / 'fixtures'
sys.path.insert(0, str(ROOT / 'tools'))
import rest_functions_sdk_capture as capture  # noqa: E402

SECTION = json.loads((FIXTURE_DIR / 'test_rest_functions_sdk_fixtures.json').read_text(encoding='utf-8'))['sections']['t1_test']
FAMILY = 0x63000000


class LoopWire(native.Wire):
    def __init__(self, sock):
        self.deadline = time.monotonic() + 30; self.stop = None; self.idle = 30; self.last = time.monotonic()
        self.sock = sock; self.on_tick = None; sock.settimeout(1)


class Device:
    def __init__(self):
        self.sent = []; self.peer = None; self.ready = threading.Event()

    def command(self, number, tail=b''):
        return struct.pack('!4I', 32 + len(tail), FAMILY, 0, number) + bytes(16) + tail

    @contextmanager
    def wire(self, idle=8):
        mine, peer = socket.socketpair(); self.peer = peer
        transport = LoopWire(mine); original = transport.send

        def send(packet):
            self.sent.append(packet); original(packet)
        transport.send = send; self.ready.set()
        try:
            yield transport
        finally:
            transport.close()


def scenario(reply, pushes):
    device = Device(); seen = {}

    def serve():
        device.ready.wait(5); peer = device.peer
        size = struct.unpack('!I', peer.recv(4))[0]; data = b''
        while len(data) < size - 4:
            data += peer.recv(size - 4 - len(data))
        if reply is None:
            peer.close(); return
        peer.sendall(reply)
        time.sleep(.2)
        if pushes == 'close':
            peer.close(); return
        for item in pushes:
            peer.sendall(item); time.sleep(.05)
        peer.settimeout(3)
        try:
            seen['after'] = peer.recv(64)  # b'' when the session stops
        except OSError:
            seen['after'] = None
    thread = threading.Thread(target=serve, daemon=True); thread.start()
    return device, thread, seen


class T1Session(unittest.TestCase):
    def test_status_send_and_stop_follow_the_sdk(self):
        for label, row in SECTION['pushes'].items():
            pushes = capture.T1_PUSHES[label]
            with self.subTest(scenario=label):
                self.assertEqual(row['start']['err'], 0); self.assertGreaterEqual(row['start']['ret'], 0)
                device, thread, seen = scenario(struct.pack('!4I', 16, 1, 1, 0), pushes)
                session = t1.T1Test(device, _allow_control=True)
                sdk = row['requests'][0]; packet = device.sent[0]
                self.assertEqual(struct.unpack_from('!I', packet, 12)[0], sdk['command']); self.assertEqual(sdk['command'], t1.T1_START)
                self.assertEqual((len(packet), packet[30:32].hex(), packet[32:].hex()), (sdk['size'], sdk['bytes30_32'], sdk['tail_hex']))
                self.assertEqual(int.from_bytes(bytes.fromhex(row['status_at_start'][2][:8]), 'little'), t1.STATUS_RUNNING)
                time.sleep(.6)
                expected = int.from_bytes(bytes.fromhex(row['status_after_push'][2][:8]), 'little')
                self.assertEqual(session.status(), expected)
                self.assertEqual((row['send_16']['ret'], row['send_len0']['err']), (1, 17))
                self.assertIs(session.send(bytes(range(16))), True)
                with self.assertRaises(t1.T1Error) as caught:
                    session.send(b'')
                self.assertEqual(caught.exception.sdk_error, 17)
                self.assertEqual(row['stop']['ret'], 1); self.assertIs(session.stop(), True)
                self.assertEqual(row['stop_again']['err'], 12)
                for call in (session.stop, session.status, lambda: session.send(b'x')):
                    with self.assertRaises(t1.T1Error) as caught:
                        call()
                    self.assertEqual(caught.exception.sdk_error, 12)
                thread.join(5)
                self.assertEqual(len(device.sent), 1)  # SendT1TestData sent nothing, as on the bench
                self.assertFalse(any(entry.startswith('sdk_sent') for entry in row['t1_connection']))

    def test_open_replies_like_the_sdk(self):
        replies = {'ack_closed': struct.pack('!4I', 16, 1, 1, 0), 'body8': struct.pack('!4I', 24, 1, 1, 0) + bytes(8),
                   's0': struct.pack('!4I', 16, 1, 0, 0), 's2': struct.pack('!4I', 16, 1, 2, 0), 's13': struct.pack('!4I', 16, 1, 13, 0),
                   'close': None}
        for label, reply in replies.items():
            sdk = SECTION['open_replies'][label]
            with self.subTest(reply=label):
                device, thread, _seen = scenario(reply, 'close')
                if sdk['ret'] >= 0:
                    session = t1.T1Test(device, _allow_control=True); time.sleep(.4)
                    self.assertEqual(session.status(), int.from_bytes(bytes.fromhex(sdk['status_after'][2][:8]), 'little'))
                    session.stop()
                else:
                    with self.assertRaises(t1.T1Error) as caught:
                        t1.T1Test(device, _allow_control=True)
                    self.assertEqual(caught.exception.sdk_error, sdk['err'])
                thread.join(5)

    def test_opt_in_first(self):
        with self.assertRaises(t1.T1Blocked):
            t1.T1Test(object())
        self.assertEqual(SECTION['unknown_handle'], {'send': {'err': 12, 'ret': 0}, 'status': [0, 12, 'eeeeeeeeeeeeeeee'], 'stop': {'err': 12, 'ret': 0}})


if __name__ == '__main__':
    unittest.main()
