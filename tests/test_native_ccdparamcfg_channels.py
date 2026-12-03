# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""GET1067 / SET1068 on every lens against the original-SDK channel capture.

The fixture was recorded by tools/ccdparam_channel_capture.py from HCNetSDK V6.1.9.4 on a
loopback fake peer with synthetic data. These tests never load the DLL and never contact
a camera.
"""
import hashlib
import json
from pathlib import Path
import random
import struct
import unittest
from localcamhub_app.cameras.hikvision import camera_native_ccdparamcfg as reader
from localcamhub_app.cameras.hikvision import camera_native_ccdparamcfg_set as writer
import test_native_ccdparamcfg_apply as apply_support

FIXTURE_DIR = Path(__file__).resolve().parent / 'fixtures'
DATA = json.loads((FIXTURE_DIR / 'test_ccdparamcfg_channel_sdk_fixtures.json').read_text(encoding='utf-8'))


def synthetic_reply(seed):
    body = bytearray(random.Random('ccdchannel:%d' % seed).randbytes(reader.SIZE))
    struct.pack_into('!I', body, 0, reader.SIZE)
    return bytes(body)


def synthetic_structure(seed):
    abi = bytearray(random.Random('ccdchannelset:%d' % seed).randbytes(reader.SIZE))
    struct.pack_into('<I', abi, 0, reader.SIZE)
    return bytes(abi)


class Stub:
    def command(self, number, tail=b''):
        return struct.pack('!4I', 32 + len(tail), 0x63000000, 0, number) + bytes(16) + tail


class ChannelFixture(unittest.TestCase):
    def test_capture_was_synthetic_and_loopback_only(self):
        self.assertTrue(DATA['loopback_peer_only']); self.assertTrue(DATA['synthetic_only']); self.assertTrue(DATA['no_camera_contacted'])
        self.assertEqual(sorted(map(int, DATA['channels'])), [1, 2, 3, 4, 13, 33])

    def test_get_requests_match_the_sdk_for_every_lens(self):
        for channel, row in DATA['channels'].items():
            with self.subTest(channel=channel):
                packet = reader.request_packet(Stub(), int(channel))
                sdk = row['get_requests']
                self.assertEqual(len(sdk), 1)
                self.assertEqual((len(packet), struct.unpack_from('!I', packet, 4)[0], struct.unpack_from('!I', packet, 12)[0],
                                  struct.unpack_from('!H', packet, 30)[0], hashlib.sha256(packet[32:]).hexdigest()),
                                 (sdk[0]['size'], sdk[0]['family'], sdk[0]['command'], sdk[0]['channel_be16'], sdk[0]['tail_sha256']))

    def test_the_sdk_reads_the_same_structure_on_every_lens(self):
        structures = {row['get_structure_sha256'] for row in DATA['channels'].values()}
        self.assertEqual(len(structures), 1)
        view = reader.sdk_view(synthetic_reply(1))
        # The SDK structure equals the native view of the same reply on every lens.
        self.assertEqual(hashlib.sha256(view).hexdigest(), structures.pop())

    def test_set_requests_match_the_sdk_for_every_lens(self):
        abi = synthetic_structure(1)
        for channel, row in DATA['channels'].items():
            with self.subTest(channel=channel):
                packet = writer.encode_request(Stub().command(writer.WIRE_SET)[:32], int(channel), abi)
                sdk = row['set_requests'][0]
                self.assertEqual((len(packet), struct.unpack_from('!I', packet, 4)[0], struct.unpack_from('!I', packet, 12)[0],
                                  struct.unpack_from('!H', packet, 30)[0], hashlib.sha256(packet[32:]).hexdigest()),
                                 (sdk['size'], sdk['family'], sdk['command'], sdk['channel_be16'], sdk['tail_sha256']))

    def test_channels_outside_the_measured_field_are_refused(self):
        for channel in (0, 65, -1, True, '2'):
            with self.subTest(channel=channel), self.assertRaises(reader.CCDParamError):
                reader.request_packet(Stub(), channel)


class SecondLensLoopback(unittest.TestCase):
    def test_second_lens_write_rereads_and_writes_that_lens(self):
        camera = apply_support.FakeCamera(apply_support.wire_state())
        try:
            device = apply_support.LoopbackSession(camera)
            device.count = 2
            blob = camera.state
            outcome = writer.apply(device, 2, blob, hashlib.sha256(blob).hexdigest(), {4: (blob[4] + 1) % 256 or 1}, _allow_write=True)
        finally:
            camera.close()
        self.assertEqual(outcome['status'], 'applied_verified')
        self.assertTrue(camera.gets and camera.sets)
        self.assertEqual({struct.unpack_from('!H', p, 30)[0] for p in camera.gets + camera.sets}, {2})

    def test_settings_read_blob_asks_the_second_lens_and_keeps_the_first_on_its_path(self):
        # camera_native_settings.Settings.read_blob (shared reader of camera_control): a later
        # lens must send its own channel, not reread the first lens.
        from localcamhub_app.cameras.hikvision import camera_native_settings as settings
        for lens, expected in ((2, {2}), (1, None)):
            with self.subTest(lens=lens):
                camera = apply_support.FakeCamera(apply_support.wire_state())
                try:
                    device = apply_support.LoopbackSession(camera); device.count = 2
                    view = settings.Settings(device).read_blob('image', lens)
                finally:
                    camera.close()
                self.assertTrue(view)
                self.assertEqual(len(camera.gets), 1)
                header_channel = struct.unpack_from('!H', camera.gets[0], 30)[0]
                if expected is None:
                    self.assertNotEqual(header_channel, 2)  # first lens: the physically verified request
                else:
                    self.assertEqual({header_channel}, expected)


if __name__ == '__main__':
    unittest.main()
