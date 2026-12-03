# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""camera_native_ability_types against the original-SDK capture; loopback fake only."""
import json
from pathlib import Path
import struct
import unittest
from unittest.mock import patch
from localcamhub_app.cameras.hikvision import camera_native as native
from localcamhub_app.cameras.hikvision import camera_native_ability_types as types
from test_native_session_api import FakeCamera, TEST_HOST, frame, ready_api

FIXTURE = json.loads((Path(__file__).resolve().parent / 'fixtures' / 'test_ability_sdk_fixtures.json').read_text(encoding='utf-8'))
INPUT = FIXTURE['input_xml'].encode()


class SerializerVersusSdk(unittest.TestCase):
    def test_every_swept_type_tail_is_byte_identical(self):
        compared = 0
        for code, variants in FIXTURE['type_sweep'].items():
            code = int(code, 16)
            for label, measured in variants.items():
                packet = measured['packets'][0]
                with self.subTest(code=hex(code), label=label):
                    if packet['command'] != hex(types.COMMAND):
                        self.assertIn(code, types.BINARY_TYPES)
                        with self.assertRaises(types.UnmeasuredReply):
                            types.request_tail(code, INPUT)
                        continue
                    self.assertIn(code, types.MEASURED_TYPES)
                    tail = types.request_tail(code, INPUT if label == 'xml' else None)
                    self.assertEqual(tail.hex(), packet['tail_hex']); compared += 1
        self.assertGreater(compared, 120)
        self.assertEqual(set(types.MEASURED_TYPES) | set(types.BINARY_TYPES), {int(c, 16) for c in FIXTURE['type_sweep']})

    def test_unmeasured_and_invalid_input_fail_before_network(self):
        for code in (0x406, 0x2000, -1, '9'):
            with self.assertRaises((types.UnmeasuredReply, ValueError)):
                types.request_tail(code)
        for data in ('<a/>', b'<a>', b'<!DOCTYPE a []><a/>', b'x' * (types.MAX_INPUT + 1)):
            with self.assertRaises(ValueError):
                types.request_tail(9, data)


class ReplyVersusSdk(unittest.TestCase):
    SHAPES = {'xml': (1, 0, b'<R version="2.0"><a>1</a></R>'), 'xml_nul_padded': (1, 0, b'<R version="2.0"><a>1</a></R>' + b'\0' * 7),
              'binary_prefix_xml': (1, 0, b'\x00\x00\x00\x2a<R version="2.0"/>'), 'binary': (1, 0, bytes(range(1, 41))),
              'empty': (1, 0, b''), 'status13': (13, 0, b''), 'status23': (23, 0, b''), 'status1000': (1000, 0, b''),
              'status2': (2, 0, b''), 'returned_nonzero': (1, 5, b'<R/>')}

    def test_output_buffer_and_errors_match_capture(self):
        for key, measured in FIXTURE['reply_shapes'].items():
            name, size = key.split('/out')
            status, returned, body = self.SHAPES[name]
            with self.subTest(key=key):
                if measured['result']:
                    out = types.output(status, returned, body, int(size))
                    self.assertEqual(len(out), measured['written_upto'])
                    self.assertEqual(out.rstrip(b'\0').hex(), measured['data_hex'])
                else:
                    with self.assertRaises(types.AbilityError) as caught:
                        types.output(status, returned, body, int(size))
                    self.assertEqual(caught.exception.code, measured['error'])
        # 17 is now measured (status sweep: SDK error 14); 26 never was.
        with self.assertRaises(types.AbilityError) as caught:
            types.output(17, 0, b'', 10)
        self.assertEqual((caught.exception.code, caught.exception.device_status), (14, 17))
        with self.assertRaises(types.UnmeasuredReply):
            types.output(26, 0, b'', 10)

    def test_bounded_xml_projection(self):
        self.assertEqual(types.xml(b'\0\0<R><a>1</a></R>\0junk').find('a').text, '1')
        for bad in (b'', b'no xml', b'<!DOCTYPE R []><R/>', b'<R>'):
            self.assertIsNone(types.xml(bad))


class TransportOnLoopback(unittest.TestCase):
    def test_one_get_with_tail_and_no_retry(self):
        reply = frame(0x4d2, 1, b'<R version="2.0"/>' + b'\0' * 3)
        with FakeCamera(replies={types.COMMAND: reply}) as camera:
            sessions = ready_api(); uid = sessions.login_v40(TEST_HOST, 'synthetic', 'synthetic-only')
            out = types.get_device_ability(sessions.session(uid), 0x11, INPUT, 64)
            self.assertEqual(out, (b'<R version="2.0"/>' + b'\0' * 3).ljust(64, b'\0'))
            packet = camera.packets(types.COMMAND)[0]
            self.assertEqual(packet[32:], struct.pack('!I', 0x11) + INPUT)
            self.assertEqual(struct.unpack_from('!I', packet, 4)[0], types.FAMILY)
            sessions.logout(uid)
        with FakeCamera(replies={types.COMMAND: 'close'}) as camera:
            sessions = ready_api(); uid = sessions.login_v40(TEST_HOST, 'synthetic', 'synthetic-only')
            with self.assertRaises(native.NativeError):
                types.get_device_ability(sessions.session(uid), 9, INPUT)
            self.assertEqual(len(camera.packets(types.COMMAND)), 1)
            sessions.logout(uid)

    def test_invalid_input_opens_no_socket(self):
        class Device:
            def wire(self):
                raise AssertionError('socket opened')
        with self.assertRaises(ValueError):
            types.get_device_ability(Device(), 9, b'<broken')


if __name__ == '__main__':
    unittest.main()
