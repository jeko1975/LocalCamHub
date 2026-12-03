# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Native transparent serial channel on loopback fake peers, and the SDK fixtures comparison.

test_serial_sdk_fixtures.json was captured by tools/serial_sdk_capture.py from the original
SDK against a loopback fake device; no SDK is loaded here and no camera is contacted.
"""
import json
from pathlib import Path
import queue
import socket
import struct
import threading
import unittest
from localcamhub_app.cameras.hikvision import camera_native_serial as serial
from test_native_alarm import DOC_HOST, Device, wait

FIXTURE = Path(__file__).resolve().parent / 'fixtures' / 'test_serial_sdk_fixtures.json'


class Peer:
    def __init__(self, status=1):
        self.status = status; self.requests = []; self.raw = bytearray(); self.conns = queue.Queue(); self.closed = threading.Event()
        self.server = socket.socket(); self.server.bind(('127.0.0.1', 0)); self.server.listen(4); self.port = self.server.getsockname()[1]
        threading.Thread(target=self._accept, daemon=True).start()

    def connect(self, host, timeout):
        if host != DOC_HOST:
            raise AssertionError('non-synthetic destination')
        return socket.create_connection(('127.0.0.1', self.port), timeout=timeout)

    def _accept(self):
        while True:
            try:
                conn, _ = self.server.accept()
            except OSError:
                return
            threading.Thread(target=self._serve, args=(conn,), daemon=True).start()

    def _serve(self, conn):
        try:
            head = conn.recv(16, socket.MSG_WAITALL); size, _, _, command = struct.unpack('!4I', head)
            packet = head + (conn.recv(size - 16, socket.MSG_WAITALL) if size > 16 else b''); self.requests.append(packet)
            conn.sendall(struct.pack('!4I', 16, 1, self.status, 0))
            if command != serial.START_COMMAND or self.status != 1:
                return
            self.conns.put(conn)
            while True:
                chunk = conn.recv(65536)
                if not chunk:
                    break
                self.raw += chunk
        except OSError:
            pass
        finally:
            self.closed.set()

    def close(self):
        self.server.close()


class Serializers(unittest.TestCase):
    def test_structures_and_frames(self):
        raw = serial.serialstart_v40_abi(2, 1)
        self.assertEqual((len(raw), raw[:9]), (264, struct.pack('<IIB', 264, 2, 1)))
        self.assertEqual(serial.serialstart_v40_from_abi(raw), (2, 1))
        frames = serial.send_frames(3, bytes(1017))
        self.assertEqual((frames[:8], frames[1024:1032], len(frames)), (struct.pack('!II', 1024, 3), struct.pack('!II', 9, 3), 1033))
        self.assertEqual(serial.direct_tail(1, 0, b'ab'), bytes.fromhex('00000001000000006162'))
        with self.assertRaises(serial.SerialError) as error:
            serial.direct_tail(1, 0, bytes(1017))
        self.assertEqual(error.exception.sdk_error, 17)
        for bad in ((3, 0), (1, 256), (True, 0)):
            with self.assertRaises(ValueError):
                serial.serialstart_v40_abi(*bad)


class Loopback(unittest.TestCase):
    def setUp(self):
        self.peer = Peer(); self.addCleanup(self.peer.close)

    def test_everything_needs_the_explicit_flag(self):
        with self.assertRaises(serial.SerialError):
            serial.SerialChannel(Device(), 1, _connect=self.peer.connect)
        with self.assertRaises(serial.SerialError):
            serial.send_to_serial_port(Device(), 1, 1, b'x', _connect=self.peer.connect)
        with self.assertRaises(serial.SerialError):
            serial.send_to_232_port(Device(), b'x', _connect=self.peer.connect)
        self.assertEqual(self.peer.requests, [])

    def test_start_send_stop(self):
        channel = serial.SerialChannel(Device(), 2, _allow_serial=True, _connect=self.peer.connect).start()
        self.assertEqual(self.peer.requests[0][12:16] + self.peer.requests[0][32:], struct.pack('!II', 0x30600, 2))
        channel.send(3, b'\x10\x20hello'); channel.send(0, b'Q')
        self.assertTrue(wait(lambda: len(self.peer.raw) == 24))
        self.assertEqual(bytes(self.peer.raw), bytes.fromhex('0000000f00000003102068656c6c6f') + bytes.fromhex('000000090000000051'))
        channel.stop(); self.assertTrue(self.peer.closed.wait(2))
        self.assertEqual(len(self.peer.raw), 24)  # stop writes nothing
        with self.assertRaises(serial.SerialError) as error:
            channel.stop()
        self.assertEqual(error.exception.sdk_error, 12)

    def test_received_frames_use_the_measured_type_20_form(self):
        got = []
        channel = serial.SerialChannel(Device(), 2, callback=lambda *a: got.append(a), user='u', _allow_serial=True, _connect=self.peer.connect).start()
        conn = self.peer.conns.get(timeout=2)
        # send-form mirror (type 1) and heartbeat (type 2) are dropped, like the SDK does
        conn.sendall(struct.pack('!Ii', 11, 1) + b'abc' + struct.pack('!II', 8, 2) + struct.pack('!II', 11, 20) + b'xyz' + struct.pack('!II', 8, 20))
        self.assertTrue(wait(lambda: len(got) == 2)); self.assertEqual(channel.stats['ignored_bytes'], 19)
        self.assertEqual(got, [(0, 2, b'xyz', 3, 'u'), (0, 2, b'', 0, 'u')]); channel.stop()
        v1 = []
        channel = serial.SerialChannel(Device(), 1, callback=lambda *a: v1.append(a), user=0x55, v1_callback=True, _allow_serial=True,
                                       _connect=self.peer.connect).start()
        conn = self.peer.conns.get(timeout=2); conn.sendall(struct.pack('!II', 12, 20) + b'data')
        self.assertTrue(wait(lambda: v1 == [(0, b'data', 4, 0x55)])); channel.stop()

    def test_direct_send_and_refusals(self):
        self.assertEqual(serial.send_to_232_port(Device(), b'\x7f\x00XYZ', _allow_serial=True, _connect=self.peer.connect)['delivery_to_serial_device_verified'], False)
        self.assertEqual(self.peer.requests[-1][32:].hex(), '00000001000000007f0058595a')
        serial.send_to_serial_port(Device(), 2, 2, b'\x02rs', _allow_serial=True, _connect=self.peer.connect)
        self.assertEqual(self.peer.requests[-1][32:].hex(), '0000000200000002027273')
        self.peer.status = 13
        with self.assertRaises(serial.SerialError) as error:
            serial.SerialChannel(Device(), 1, _allow_serial=True, _connect=self.peer.connect).start()
        self.assertEqual(error.exception.sdk_error, 23)
        with self.assertRaises(serial.SerialError) as error:
            serial.send_to_232_port(Device(), b'x', _allow_serial=True, _connect=self.peer.connect)
        self.assertEqual((error.exception.outcome, error.exception.sdk_error), ('refused', 23))


class SdkContract(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if not FIXTURE.is_file():
            raise unittest.SkipTest('SDK serial fixtures not captured.')
        cls.f = json.loads(FIXTURE.read_text(encoding='utf-8'))

    def test_sessions(self):
        for session in self.f['sessions']:
            with self.subTest(session['name']):
                [request] = session['start_requests']
                self.assertEqual((request['command'], request['tail']), (serial.START_COMMAND, serial.start_tail(session['serial_type']).hex()))
                expected = b''.join(serial.send_frames(s['channel'], bytes.fromhex(s['data'])) for s in session['sends'])
                got = b''.join(struct.pack('!Ii', f['size'], f['channel']) + bytes.fromhex(f['data']) for f in session['frames'])
                self.assertEqual(got.hex(), expected.hex())
                self.assertEqual(session['leftover'], 0)
                self.assertEqual(session['after_stop'], ['reset'])
                self.assertEqual(session['stop_again'][1], serial.SDK_ERROR_ORDER)
                self.assertEqual(session['callbacks'], [])  # no tried push reached the SDK callback

    def test_direct_sends(self):
        for case in self.f['direct']:
            with self.subTest(case['name']):
                args = [bytes.fromhex(a) if isinstance(a, str) else a for a in case['args']]
                kind, index, data = (1, 0, args[0]) if case['name'].startswith('to232') else args
                if not case['ok']:
                    with self.assertRaises(serial.SerialError) as error:
                        serial.direct_tail(kind, index, data)
                    self.assertEqual((error.exception.sdk_error, case['requests']), (case['error'], []))
                    continue
                [request] = case['requests']
                self.assertEqual((request['command'], request['tail']), (serial.SEND_DIRECT_COMMAND, serial.direct_tail(kind, index, data).hex()))

    def test_reply_status_errors(self):
        for status, entry in self.f['status'].items():
            self.assertEqual(entry['serial_start'], [False, serial.START_REPLY_ERRORS[int(status)]])
            self.assertEqual(entry['send_to_232'], [0, serial.START_REPLY_ERRORS[int(status)]])


if __name__ == '__main__':
    unittest.main()
