# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Generic ISAPI tunnel of camera_native_stdxml against the original-SDK capture.

Serializer byte-for-byte versus test_stdxml_sdk_fixtures.json; transport on a
loopback fake camera only. No DLL, no real camera."""
import json
from pathlib import Path
import struct
import unittest
from unittest.mock import patch
from localcamhub_app.cameras.hikvision import camera_native as native
from localcamhub_app.cameras.hikvision import camera_native_stdxml as xml
from test_native_session_api import FakeCamera, TEST_HOST, frame, ready_api

FIXTURE = json.loads((Path(__file__).resolve().parent / 'fixtures' / 'test_stdxml_sdk_fixtures.json').read_text(encoding='utf-8'))


def descriptor(payload):
    return struct.pack('<3I', 12 + len(payload), 0, 1) + payload


class SerializerVersusSdk(unittest.TestCase):
    def test_every_captured_request_is_byte_identical(self):
        compared = 0
        for key, measured in FIXTURE['requests'].items():
            method, _, path = measured['url'].rstrip('\r\n').partition(' ')
            body = measured['body'].encode()
            with self.subTest(key=key):
                if not measured['packets']:
                    self.assertEqual(measured['error'], 17)  # lowercase method refused locally
                    with self.assertRaises((native.NativeError, PermissionError)):
                        xml.isapi_tail(method, path, body, _allow_write=True)
                    continue
                packet = measured['packets'][0]
                allowed = method != 'GET'
                try:
                    tail = xml.isapi_tail(method, path, body, _allow_write=allowed)
                except native.NativeError:
                    # Captured synthetic write paths are outside the GET allowlist by design.
                    self.assertTrue(path.startswith('/ISAPI/Synthetic'))
                    continue
                self.assertEqual(tail.hex(), packet['tail_hex'])
                self.assertEqual(hex(xml.isapi_command(method)), packet['command']); compared += 1
        self.assertGreaterEqual(compared, 20)

    def test_named_reads_keep_their_original_tails(self):
        self.assertEqual(xml.isapi_tail('GET', '/ISAPI/EZVIZ/IPC/System/servicesSwitch?format=json'), xml.request_tail('services'))
        self.assertEqual(xml.isapi_tail('GET', '/ISAPI/System/deviceInfo'), xml.request_tail('device_info'))

    def test_write_permission_checked_before_arguments(self):
        for method in ('PUT', 'POST', 'DELETE'):
            for flag in (False, 1, 'yes', None):
                with self.assertRaises(PermissionError):
                    xml.isapi_tail(method, object(), object(), _allow_write=flag)

    def test_get_allowlist_and_path_validation(self):
        for path in ('/ISAPI/Security/users', '/ISAPI/System/reboot', '/ISAPI/System/deviceInfo?x=1', '/ISAPI/../x',
                     '/ISAPI/System//deviceInfo', '/ISAPI/System/deviceInfo\r\nPUT', 'GET /ISAPI/System/deviceInfo', '/ISAPI/Streaming/channels/1x'):
            with self.subTest(path=path), self.assertRaises(native.NativeError):
                xml.isapi_tail('GET', path)
        with self.assertRaises(native.NativeError):
            xml.isapi_tail('GET', '/ISAPI/System/deviceInfo', b'<x/>')
        with self.assertRaises(native.NativeError):
            xml.isapi_tail('PATCH', '/ISAPI/System/deviceInfo', _allow_write=True)
        for path in ('/ISAPI/Streaming/channels/101', '/ISAPI/Image/channels/1/color', '/ISAPI/ContentMgmt/Storage/hdd/1'):
            xml.isapi_tail('GET', path)


class ReplyVersusSdk(unittest.TestCase):
    def test_measured_reply_outcomes(self):
        replies = FIXTURE['replies']
        payload = FIXTURE['xml_text'].encode()
        good = frame(7, 1, descriptor(payload))
        self.assertEqual(xml.tunnel_payload(good, 4096).hex(), replies['xml_fmt1/out4096']['out_hex'])
        with self.assertRaises(xml.TunnelError) as caught:
            xml.tunnel_payload(good, 16)
        self.assertEqual((caught.exception.code, caught.exception.returned_size),
                         (replies['xml_fmt1/out16']['error'], replies['xml_fmt1/out16']['returned_size']))
        json_payload = FIXTURE['json_text'].encode()
        self.assertEqual(xml.tunnel_payload(frame(7, 1, descriptor(json_payload))).hex(), replies['json_fmt1/out4096']['out_hex'])
        status_payload = FIXTURE['status_xml_text'].encode()
        self.assertEqual(replies['status_xml_fmt1/out4096']['result'], 1)  # SDK: TRUE even for ResponseStatus
        out = xml.tunnel_payload(frame(7, 1, descriptor(status_payload)))
        self.assertEqual(xml.response_status(out), {'statusCode': 4, 'subStatusCode': 'notSupport'})
        self.assertIsNone(xml.response_status(payload))
        self.assertEqual(xml.tunnel_payload(frame(7, 1)), b''); self.assertEqual(replies['empty/out4096']['returned_size'], 0)
        self.assertEqual(xml.tunnel_payload(frame(7, 1, descriptor(b''))), b'')
        for status in (2, 13, 23):
            with self.assertRaises(xml.TunnelError) as caught:
                xml.tunnel_payload(frame(0, status))
            self.assertEqual(caught.exception.code, replies['wire_status%d/out4096' % status]['error'])

    def test_stricter_than_sdk_on_unmeasured_descriptors(self):
        payload = FIXTURE['xml_text'].encode()
        for name, body in (('xml_fmt0', struct.pack('<3I', 12 + len(payload), 0, 0) + payload),
                           ('xml_zero_prefix', bytes(12) + payload), ('xml_no_prefix', payload)):
            self.assertEqual(FIXTURE['replies'][name + '/out4096']['result'], 1)
            with self.subTest(name=name), self.assertRaises(native.NativeError):
                xml.tunnel_payload(frame(7, 1, body))
        with self.assertRaises(native.NativeError):
            xml.tunnel_payload(frame(0, 17))

    def test_bounded_parsers(self):
        self.assertEqual(xml.parse_xml(b'<a><b>1</b></a>').find('b').text, '1')
        for bad in (b'<!DOCTYPE a [<!ENTITY x "y">]><a>&x;</a>', b'<a>&#65;</a>', b'<a>&x;</a>', b'<?pi x?><a/>',
                    '<a>﻿</a>'.encode(), b'<a>' * 40 + b'</a>' * 40, b'\xff', b''):
            with self.subTest(bad=bad[:20]), self.assertRaises(native.NativeError):
                xml.parse_xml(bad)
        self.assertEqual(xml.parse_json(b'{"a":[1,2]}'), {'a': [1, 2]})
        for bad in (b'{"a":1,"a":2}', b'{"a":NaN}', b'[' * 40 + b']' * 40, b'{'):
            with self.assertRaises(native.NativeError):
                xml.parse_json(bad)


class TunnelOnLoopback(unittest.TestCase):
    def test_get_put_and_no_retry(self):
        payload = b'<DeviceInfo version="2.0"><model>SYN</model></DeviceInfo>'
        replies = {0x117000: frame(7, 1, descriptor(payload)), 0x117001: frame(7, 1, descriptor(b'<ResponseStatus><statusCode>1</statusCode></ResponseStatus>'))}
        with FakeCamera(replies=replies) as camera:
            sessions = ready_api(); uid = sessions.login_v40(TEST_HOST, 'synthetic', 'synthetic-only'); session = sessions.session(uid)
            self.assertEqual(xml.isapi_request(session, 'GET', '/ISAPI/System/deviceInfo'), payload)
            self.assertEqual(camera.packets(0x117000)[0][32:], xml.isapi_tail('GET', '/ISAPI/System/deviceInfo'))
            with self.assertRaises(PermissionError):
                xml.isapi_request(session, 'PUT', '/ISAPI/Image/channels/1/color', b'<Color/>')
            self.assertEqual(camera.packets(0x117001), [])
            out = xml.isapi_request(session, 'PUT', '/ISAPI/Image/channels/1/color', b'<Color/>', _allow_write=True)
            self.assertEqual(xml.response_status(out)['statusCode'], 1)
            self.assertEqual(len(camera.packets(0x117001)), 1)
            sessions.logout(uid)
        with FakeCamera(replies={0x117000: 'close'}) as camera:
            sessions = ready_api(); uid = sessions.login_v40(TEST_HOST, 'synthetic', 'synthetic-only')
            with self.assertRaises(native.NativeError):
                xml.isapi_request(sessions.session(uid), 'GET', '/ISAPI/System/capabilities')
            self.assertEqual(len(camera.packets(0x117000)), 1)
            sessions.logout(uid)
        self.assertIs(xml.isapi_request_conv, xml.isapi_request)

    def test_invalid_request_opens_no_socket(self):
        with patch.object(xml, 'Wire', side_effect=AssertionError('socket opened')):
            for args in (('GET', '/ISAPI/Security/users'), ('DELETE', '/ISAPI/x')):
                with self.assertRaises((native.NativeError, PermissionError)):
                    xml.isapi_request(object(), *args)


if __name__ == '__main__':
    unittest.main()
