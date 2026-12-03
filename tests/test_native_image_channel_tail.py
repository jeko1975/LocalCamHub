# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Image group requests under both login forms against the SDK (no DLL, no network).

test_image_channel_tail_fixtures.json was written by tools/server_login_gates_capture.py
--image-form: GET1067 and SET1068 on channels 1, 2, 3, 4, 13 and 33 with six synthetic reply
bodies, with bit 3 of login reply byte 65 clear (plain) and set (channel_tail).
"""
import json
from pathlib import Path
import struct
import unittest

from localcamhub_app.cameras.hikvision import camera_native_ccdparamcfg as reader
from localcamhub_app.cameras.hikvision import camera_native_ccdparamcfg_set as writer

DATA = json.loads((Path(__file__).resolve().parent / 'fixtures' / 'test_image_channel_tail_fixtures.json').read_text(encoding='utf-8'))


def device(channel_tail):
    login = bytearray(252)
    if channel_tail:
        login[65] |= 0x08

    class Device:
        login_info = bytes(login); first = 1

        def command(self, number, tail=b''):
            return struct.pack('!4I', 32 + len(tail), 0x63000000, 0, number) + bytes(16) + tail
    return Device()


def fields(packet):
    return [struct.unpack_from('!I', packet, 12)[0], struct.unpack_from('!I', packet, 4)[0], len(packet),
            struct.unpack_from('!H', packet, 30)[0], packet[32:].hex()]


class ImageChannelTail(unittest.TestCase):
    def test_the_gate_is_the_measured_bit(self):
        self.assertEqual(list(reader.IMAGE_LOGIN_GATE), DATA['login_gate'])
        self.assertFalse(reader.channel_tail_form(device(False)))
        self.assertTrue(reader.channel_tail_form(device(True)))

    def test_requests_and_views_equal_the_sdk(self):
        compared = 0
        for label, cases in DATA['rows'].items():
            dev = device(label == 'channel_tail')
            for case in cases:
                with self.subTest(form=label, structure=case['structure'], channel=case['channel']):
                    self.assertTrue(case['get_ok'] and case['set_ok'])
                    channel = case['channel']; structure = bytes.fromhex(case['sdk_structure'])
                    self.assertEqual([fields(reader.request_packet(dev, channel))], case['get'])
                    self.assertEqual(reader.sdk_view(bytes.fromhex(case['reply'])), structure)
                    packet = writer.encode_request(dev.command(writer.WIRE_SET)[:32], channel, structure, writer.SIZE,
                                                   channel_tail=reader.channel_tail_form(dev))
                    self.assertEqual([fields(packet)], case['set'])
                compared += 1
        self.assertEqual(compared, 72)


if __name__ == '__main__':
    unittest.main()
