# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""PTZ GetSTDConfig identifiers: ISAPI requests vs the original SDK, loopback transport.

Fixture: ``std`` rows of test_ptz_sdk_extended_fixtures.json (original HCNetSDK V6.1.9.4,
loopback fake device, synthetic inputs). Never loads the SDK, never contacts a camera.
"""
import json
from pathlib import Path
import struct
import unittest
from localcamhub_app.cameras.hikvision import camera_native_ptz_config as config
from localcamhub_app.cameras.hikvision import camera_native_ptz_std as std
from localcamhub_app.cameras.hikvision import camera_native_stdxml as stdxml
import native_control_test_support as support
import native_ptz_test_support as fake

DATA = json.loads((Path(__file__).resolve().parent / 'fixtures' / 'test_ptz_sdk_extended_fixtures.json').read_text(encoding='utf-8'))


class Header:
    def command(self, number, tail=b''):
        return struct.pack('!4I', 32 + len(tail), 0x63000000, 0, number) + bytes(16) + tail


class Requests(unittest.TestCase):
    def test_get_requests_equal_the_sdk(self):
        compared = 0
        for row in DATA['std']:
            if row['in_size'] is not None:
                continue
            self.assertIn(row['name'], std.REQUESTS)
            self.assertEqual(len(row['requests']), 1, row['name'])
            self.assertEqual(fake.fields(std.packet(Header(), row['name'], row['channel'])), row['requests'][0], row['name'])
            compared += 1
        self.assertEqual(compared, 2 * len(std.REQUESTS))

    def test_sets_are_not_offered(self):
        sets = {row['name'] for row in DATA['std'] if row['in_size'] is not None}
        self.assertEqual(sets, {'NET_DVR_SET_POSITION', 'NET_DVR_SET_PTZABSOLUTEEX', 'NET_DVR_SET_PTZ_NOTIFICATION'})
        for name in sets | {'NET_DVR_GET_PRESET_NAME', 'NOPE'}:
            with self.assertRaises(config.WireNotMeasured):
                std.tail(name, 1)


class Loopback(unittest.TestCase):
    def test_read_returns_the_isapi_payload_without_structure_conversion(self):
        xml = b'<PTZAbsoluteEx version="2.0"><elevation>1.000</elevation></PTZAbsoluteEx>'
        reply = support.frame(7, 1, struct.pack('<3I', 12 + len(xml), 0, 1) + xml)
        with fake.session(reads={}) as (camera, device):
            camera.reads[std.GET] = b''
            camera.reply[std.GET] = reply
            got = std.read_xml(device, 'NET_DVR_GET_PTZABSOLUTEEX', 2)
            self.assertEqual((got['payload'], got['sdk_structure']), (xml, None))
            self.assertEqual(fake.fields(camera.sent()[-1]), fake.fields(std.packet(Header(), 'NET_DVR_GET_PTZABSOLUTEEX', 2)))
            camera.reply[std.GET] = support.frame(1, 13)
            with self.assertRaises(stdxml.TunnelError) as caught:
                std.read_xml(device, 'NET_DVR_GET_PTZABSOLUTEEX', 1)
            self.assertEqual(caught.exception.code, 23)
            self.assertEqual(len(camera.sent(std.GET)), 2)


if __name__ == '__main__':
    unittest.main()
