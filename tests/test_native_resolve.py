# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Resolve-server queries against the SDK capture (section 'resolve_server').

test_rest_functions_sdk_fixtures.json was recorded by tools/rest_functions_sdk_capture.py
from HCNetSDK V6.1.9.4 against a loopback resolve server with synthetic data. These tests
never load the DLL and never contact a real server: they rebuild the requests, decode the
replies the SDK decoded and run the native exchange against a loopback server.
"""
import json
from pathlib import Path
import socket
import struct
import sys
import threading
import unittest

from localcamhub_app.cameras.hikvision import camera_native_resolve as resolve

ROOT = Path(__file__).resolve().parents[1]
FIXTURE_DIR = Path(__file__).resolve().parent / 'fixtures'
sys.path.insert(0, str(ROOT / 'tools'))
import rest_functions_sdk_capture as capture  # noqa: E402

SECTION = json.loads((FIXTURE_DIR / 'test_rest_functions_sdk_fixtures.json').read_text(encoding='utf-8'))['sections']['resolve_server']
NAMES = {'name5_serial16': (b'MYDVR', b'SERIAL0123456789'), 'name1_serial1': (b'a', b'b'), 'name0_serial9': (b'', b'DS2CD2042'),
         'name32_serial48': (b'n' * 32, b's' * 48), 'name64': (b'x' * 64, b'y')}


def text_of(hex_text):
    data = bytes.fromhex(hex_text)
    return data[:data.index(b'\0')].decode('ascii') if b'\0' in data else data.decode('ascii')


class Requests(unittest.TestCase):
    def test_ip_by_name_requests_match_the_sdk(self):
        for label, (name, serial) in NAMES.items():
            row = SECTION['by_ip_requests'][label]
            with self.subTest(case=label):
                self.assertEqual(row['ex']['requests_hex'][0], row['plain']['requests_hex'][0])  # _EX and plain send the same
                self.assertEqual(resolve.ip_by_name_request(name, serial).hex(), row['ex']['requests_hex'][0])
                self.assertEqual(row['ex']['datagrams'], 0)
        # wDVRNameLen / wDVRSerialLen shorter than the text: only that many bytes are sent
        self.assertEqual(resolve.ip_by_name_request(b'MYDVR', b'SERIAL').hex(), SECTION['by_ip_requests']['name_len_shorter']['requests_hex'][0])
        self.assertEqual(resolve.ip_by_name_request(b'MYDVR', b'').hex(), SECTION['by_ip_requests']['serial_len_zero']['requests_hex'][0])
        with self.assertRaises(resolve.ResolveError):
            resolve.ip_by_name_request(b'n', b's' * (resolve.SERIAL_MAX + 1))

    def test_name_by_ip_requests_match_the_sdk(self):
        for address, row in SECTION['by_name_requests'].items():
            with self.subTest(address=address):
                self.assertEqual(resolve.name_by_ip_request('' if address == 'empty' else ('camera.local' if address == 'not_an_ip' else address)).hex(),
                                 row['requests_hex'][0])


class Replies(unittest.TestCase):
    def test_ip_replies_decode_like_the_sdk(self):
        for n, row in SECTION['by_ip_reply_lengths'].items():
            reply = capture.resolve_reply(1, bytes(range(0x41, 0x41 + int(n))))
            with self.subTest(length=n):
                self.assertEqual((row['ret'], row['err']), (1, 0))
                ip, port = resolve.parse_ip_by_name_reply(reply)
                self.assertEqual(ip, text_of(row['ip_out'])); self.assertEqual(struct.pack('<I', port).hex(), row['port_out_hex'][:8])
        for status, (ret, err, connections) in SECTION['by_ip_reply_status'].items():
            reply = capture.resolve_reply(int(status), bytes(range(0x41, 0x41 + 12)))
            with self.subTest(status=status):
                if ret:
                    self.assertEqual(int(status), resolve.STATUS_IP_OK); resolve.parse_ip_by_name_reply(reply)
                else:
                    with self.assertRaises(resolve.ResolveError) as caught:
                        resolve.parse_ip_by_name_reply(reply)
                    self.assertEqual(caught.exception.sdk_error, err)
        for label, middle in (('zero', bytes(8)), ('ones', b'\xff' * 8), ('pattern', bytes(range(1, 9)))):
            self.assertEqual(SECTION['by_ip_reply_middle'][label]['ret'], 1)
            resolve.parse_ip_by_name_reply(capture.resolve_reply(1, bytes(range(0x41, 0x4d)), middle))
        for label, reply in (('by_ip_reply_size_big_endian', struct.pack('>I', 25) + bytes(8) + b'\x01' + bytes(range(0x41, 0x4d))),
                             ('by_ip_reply_size_too_large', struct.pack('<I', 200) + bytes(8) + b'\x01' + bytes(range(0x41, 0x4d)))):
            self.assertEqual((SECTION[label]['ret'], SECTION[label]['err']), (0, 9))
            with self.assertRaises(resolve.ResolveError) as caught:
                resolve.parse_ip_by_name_reply(reply)
            self.assertEqual(caught.exception.sdk_error, 9)

    def test_name_replies_decode_like_the_sdk(self):
        for n, row in SECTION['by_name_reply_lengths'].items():
            body = bytes((k % 90) + 0x21 for k in range(int(n)))
            with self.subTest(length=n):
                self.assertEqual((row['ret'], row['err']), (1, 0))
                sdk = bytes.fromhex(row['name_out_hex'])
                native = resolve.parse_name_by_ip_reply(capture.resolve_reply(3, body))
                if len(native) == resolve.NAME_MAX:
                    self.assertEqual(sdk[:resolve.NAME_MAX], native)  # the SDK ran past the 32 bytes into adjacent memory
                else:
                    self.assertEqual(sdk, native + b'\0')
        for label, body in (('le32_len_name', struct.pack('<I', 5) + b'MYDVR'), ('four_then_le32_len', bytes(4) + struct.pack('<I', 5) + b'MYDVR'),
                            ('nul_terminated', b'MYDVR\0'), ('four_then_name', bytes(4) + b'MYDVR\0')):
            self.assertEqual(bytes.fromhex(SECTION['by_name_reply_len_prefixed'][label]['name_out_hex']),
                             resolve.parse_name_by_ip_reply(capture.resolve_reply(3, body)) + b'\0')
        for status, (ret, err) in SECTION['by_name_status'].items():
            reply = capture.resolve_reply(int(status), b'ABCDEFGH')
            if ret:
                self.assertEqual(int(status), resolve.STATUS_NAME_OK)
            else:
                with self.assertRaises(resolve.ResolveError) as caught:
                    resolve.parse_name_by_ip_reply(reply)
                self.assertEqual(caught.exception.sdk_error, err)


class LoopbackExchange(unittest.TestCase):
    def serve(self, reply):
        server = socket.socket(); server.bind(('127.0.0.1', 0)); server.listen(1); got = []

        def run():
            conn, _ = server.accept()
            with conn:
                got.append(conn.recv(4096))
                if reply is not None:
                    conn.sendall(reply)
            server.close()
        threading.Thread(target=run, daemon=True).start()
        return server.getsockname()[1], got

    def test_ip_and_name_queries_on_a_loopback_server(self):
        port, got = self.serve(capture.resolve_reply(1, bytes(4) + bytes((10, 1, 2, 3)) + struct.pack('<H', 8000)))
        self.assertEqual(resolve.get_dvr_ip_by_resolve_server('127.0.0.1', port, b'MYDVR', b'SERIAL'), ('10.1.2.3', 8000))
        self.assertEqual(got[0], resolve.ip_by_name_request(b'MYDVR', b'SERIAL'))
        port, got = self.serve(capture.resolve_reply(3, bytes(4) + b'CAM-1\0'))
        self.assertEqual(resolve.get_dvr_name_by_resolve_server('127.0.0.1', port, '10.1.2.3'), b'CAM-1')
        port, got = self.serve(None)
        with self.assertRaises(resolve.ResolveError) as caught:
            resolve.get_dvr_ip_by_resolve_server('127.0.0.1', port, b'MYDVR', b'SERIAL')
        self.assertEqual(caught.exception.sdk_error, 9)


if __name__ == '__main__':
    unittest.main()
