# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""camera_native_ezviz_isapi: closed endpoint table, tunnel tail identical to
camera_native_stdxml, outcome classes without values, guarded servicesSwitch PUT.
Loopback fake camera only; never a real camera, the EZVIZ cloud or the vendor DLL."""
import json
import struct
import unittest
from unittest.mock import patch
from localcamhub_app.cameras.hikvision import camera_native as native
from localcamhub_app.cameras.hikvision import camera_native_ezviz_isapi as ez
from localcamhub_app.cameras.hikvision import camera_native_stdxml as stdxml
from native_control_test_support import frame
from test_native_config import ConfigCamera, session

SECRET = 'SYNTHETIC-VALUE-must-not-leak'


def descriptor(payload):
    return struct.pack('<3I', 12 + len(payload), 0, 1) + payload


def reply(payload):
    return frame(7, 1, descriptor(payload))


def line_of(body):
    tail = body[16:]
    return tail[8 + 12:].decode('ascii')


class Table(unittest.TestCase):
    def test_every_endpoint_is_evidenced_and_get_only(self):
        self.assertEqual(ez.ENDPOINTS[0].name, 'services_switch')
        self.assertEqual(ez.ENDPOINTS[0].evidence, ez.VERIFIED)
        for item in ez.ENDPOINTS:
            with self.subTest(name=item.name):
                self.assertIn(item.evidence, ez.EVIDENCE); self.assertIn(item.gap, ez.GAPS); self.assertTrue(item.source)
                self.assertTrue(item.path.startswith('/ISAPI/')); self.assertNotIn('..', item.path)
                self.assertTrue(ez.request_line(item.name).startswith(b'GET '))
                self.assertNotRegex(item.path, r'(?i)security|user|password|reboot|factory|upgrade|wireless$')

    def test_tail_is_the_stdxml_wire_form(self):
        self.assertEqual(ez.request_tail('services_switch'), stdxml.request_tail('services'))
        for item in ez.ENDPOINTS:
            base, _, query = item.path.partition('?')
            if any(rule.fullmatch(base) for rule in stdxml.READ_ALLOWLIST):
                with self.subTest(path=item.path):
                    self.assertEqual(ez.request_tail(item.name), stdxml.isapi_tail('GET', item.path))
        self.assertEqual(len(ez.known_tails()), len(ez.ENDPOINTS))

    def test_arbitrary_names_and_paths_are_refused_before_any_socket(self):
        with patch.object(ez, 'Wire', side_effect=AssertionError('socket opened')):
            for name in ('/ISAPI/System/deviceInfo', 'Services_switch', None, 3, 'security_users'):
                with self.subTest(name=name), self.assertRaises(native.NativeError):
                    ez.fetch(object(), name)
                with self.assertRaises(native.NativeError):
                    ez.probe(object(), name)
            with self.assertRaises(native.NativeError):
                ez.probe(object(), 'services_switch', timeout_seconds=0)


class Classification(unittest.TestCase):
    def test_json_answer_reports_key_names_only(self):
        payload = json.dumps({'servicesSwitch': {'hiksdk': 1}, 'Extra': SECRET}).encode()
        result = ez.classify_payload(payload)
        self.assertEqual(result, {'outcome': 'answered_json', 'size': len(payload), 'keys': ['servicesSwitch', 'Extra']})
        self.assertNotIn(SECRET, json.dumps(result))

    def test_xml_answer_reports_root_and_child_names_only(self):
        payload = ('<?xml version="1.0" encoding="UTF-8"?><SmartCap version="2.0" xmlns="http://www.hikvision.com/ver20/XMLSchema">'
                   '<isSupportLineDetection>true</isSupportLineDetection><Name>%s</Name></SmartCap>' % SECRET).encode()
        result = ez.classify_payload(payload)
        self.assertEqual(result['outcome'], 'answered_xml')
        self.assertEqual(result['root'], ['SmartCap']); self.assertEqual(result['children'], ['isSupportLineDetection', 'Name'])
        self.assertNotIn(SECRET, json.dumps(result))

    def test_isapi_errors_are_not_success(self):
        xml = b'<ResponseStatus version="2.0"><statusCode>4</statusCode><subStatusCode>notSupport</subStatusCode></ResponseStatus>'
        self.assertEqual(ez.classify_payload(xml), {'outcome': 'isapi_status', 'size': len(xml), 'status_code': 4, 'sub_status': 'notSupport'})
        js = json.dumps({'statusCode': 4, 'statusString': 'Invalid Operation', 'subStatusCode': 'notSupport'}).encode()
        self.assertEqual(ez.classify_payload(js)['outcome'], 'isapi_status')
        ok_only = json.dumps({'statusCode': 1, 'statusString': 'OK'}).encode()
        self.assertEqual(ez.classify_payload(ok_only)['outcome'], 'isapi_status')
        weird = json.dumps({'statusCode': 4, 'subStatusCode': SECRET + ' <x>'}).encode()
        self.assertIsNone(ez.classify_payload(weird)['sub_status'])

    def test_empty_unparsed_and_errors(self):
        self.assertEqual(ez.classify_payload(b'')['outcome'], 'empty')
        for bad in (b'{"a":1,"a":2}', b'<a>&x;</a>', b'<!DOCTYPE a><a/>', b'\xff\xfe'):
            self.assertEqual(ez.classify_payload(bad)['outcome'], 'unparsed')
        self.assertEqual(ez.classify_error(stdxml.TunnelError(23)), {'outcome': 'wire_refused', 'sdk_error': 23})
        self.assertEqual(ez.classify_error(stdxml.TunnelError(49))['outcome'], 'wire_error')
        self.assertEqual(ez.classify_error(native.NativeNetworkError('x'))['outcome'], 'no_reply')
        self.assertEqual(ez.classify_error(native.NativeError('x'))['outcome'], 'unrecognised_reply')

    def test_names_are_bounded_and_sanitised(self):
        document = {('k%d' % i): i for i in range(200)}; document['bad key<'] = 1
        keys = ez.classify_payload(json.dumps(document).encode())['keys']
        self.assertEqual(len(keys), ez.MAX_NAMES); self.assertNotIn('bad key<', keys)

    def test_connect_mode_projection_is_strict(self):
        self.assertEqual(ez.connect_mode(b'{"ConnectMode":{"mode":1}}'), {'mode': 1})
        for bad in (b'{"ConnectMode":{"mode":"1"}}', b'{"ConnectMode":{"mode":1,"ssid":"x"}}', b'{"statusCode":4}',
                    b'{"ConnectMode":{"mode":99}}', b'[]', b''):
            with self.subTest(bad=bad), self.assertRaises(native.NativeError):
                ez.connect_mode(bad)


class Loopback(unittest.TestCase):
    def routes(self, table):
        def answer(body):
            return table.get(line_of(body).rstrip('\r\n'), frame(0, 13))
        return answer

    def test_probe_on_a_fake_camera(self):
        services = b'{"servicesSwitch":{"hiksdk":1,"web":1,"rtsp":1}}'
        table = {'GET ' + ez.BY_NAME['services_switch'].path: reply(services),
                 'GET /ISAPI/Smart/capabilities': reply(b'<SmartCap><isSupportFieldDetection>true</isSupportFieldDetection></SmartCap>'),
                 'GET /ISAPI/ContentMgmt/record/tracks/101': reply(b'<ResponseStatus><statusCode>4</statusCode><subStatusCode>notSupport</subStatusCode></ResponseStatus>')}
        with ConfigCamera(replies={0x117000: self.routes(table)}) as camera:
            device = session()
            try:
                self.assertEqual(ez.probe(device, 'services_switch')['outcome'], 'answered_json')
                self.assertEqual(ez.fetch(device, 'services_switch'), services)
                smart = ez.probe(device, 'smart_capabilities')
                self.assertEqual((smart['outcome'], smart['children'], smart['gap']), ('answered_xml', ['isSupportFieldDetection'], 'vca'))
                self.assertEqual(ez.probe(device, 'record_track_101')['outcome'], 'isapi_status')
                refused = ez.probe(device, 'image_channel_2')
                self.assertEqual((refused['outcome'], refused['sdk_error']), ('wire_refused', 23))
            finally:
                device.close()
            sent = camera.sent(0x117000)
            self.assertEqual(len(sent), 5)  # one GET per call, no retry
            self.assertEqual(sent[0][32:], ez.request_tail('services_switch'))
            self.assertEqual(camera.sent(0x117001), [])

    def test_closed_connection_is_no_reply(self):
        with ConfigCamera(replies={0x117000: 'close'}) as camera:
            device = session()
            try:
                self.assertEqual(ez.probe(device, 'connect_mode')['outcome'], 'no_reply')
            finally:
                device.close()
            self.assertEqual(len(camera.sent(0x117000)), 1)


class GuardedWrite(unittest.TestCase):
    def test_permission_is_checked_before_arguments(self):
        for flag in (False, 1, 'yes', None):
            with self.assertRaises(PermissionError):
                ez.services_switch_body(object(), _allow_write=flag)
            with patch.object(ez, 'Wire', side_effect=AssertionError('socket opened')), self.assertRaises(PermissionError):
                ez.put_services_switch(object(), object(), _allow_write=flag)

    def test_body_form_and_refusals(self):
        allow = {'_allow_write': True}
        self.assertEqual(ez.services_switch_body({'rtsp': True, 'web': False}, **allow), b'{"servicesSwitch":{"web":0,"rtsp":1}}')
        for bad in ({}, {'hiksdk': False}, {'rtsp': 1}, {'telnet': True}, [('rtsp', True)]):
            with self.subTest(bad=bad), self.assertRaises(native.NativeError):
                ez.services_switch_body(bad, **allow)

    def test_put_on_loopback_requires_status_one(self):
        allow = {'_allow_write': True}
        for payload, ok in ((b'{"statusCode":1,"statusString":"OK","subStatusCode":"ok"}', True),
                            (b'{"statusCode":4,"subStatusCode":"notSupport"}', False), (b'', False)):
            with self.subTest(payload=payload), ConfigCamera(replies={0x117001: reply(payload) if payload else frame(7, 1)}) as camera:
                device = session()
                try:
                    if ok:
                        self.assertTrue(ez.put_services_switch(device, {'rtsp': True}, **allow)['acknowledged'])
                    else:
                        with self.assertRaises(native.NativeError):
                            ez.put_services_switch(device, {'rtsp': True}, **allow)
                finally:
                    device.close()
                packets = camera.sent(0x117001)
                self.assertEqual(len(packets), 1)
                self.assertEqual(packets[0][32:], stdxml.isapi_tail('PUT', ez.SERVICES_PATH, b'{"servicesSwitch":{"rtsp":1}}', **allow))


if __name__ == '__main__':
    unittest.main()
