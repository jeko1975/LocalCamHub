# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""camera_native_alt_reads: alternative config GETs, reply-shape classes and the lens
selector verdict. Loopback fake camera only; never a real camera or the vendor DLL."""
import struct
import unittest
from localcamhub_app.cameras.hikvision import camera_native_alt_reads as alt
from localcamhub_app.cameras.hikvision import camera_native_config as cfg
from native_control_test_support import frame
from test_native_config import ConfigCamera, session


def sized(size, word='be32', fill=3):
    data = bytearray((i * 5 + fill) & 0xFF for i in range(size))
    if word == 'be32':
        struct.pack_into('!I', data, 0, size)
    return bytes(data)


class Table(unittest.TestCase):
    def test_rows_are_sdk_measured_gets_never_sets_or_secrets(self):
        set_wires = {e.wire for (kind, _), e in cfg.COMMANDS.items() if kind == 'SET'}
        for item in alt.ALTERNATIVES:
            entry = cfg.lookup(item.sdk, 'GET')
            with self.subTest(key=item.key):
                self.assertIn(cfg.SDK_CAPTURE, entry.evidence)
                self.assertFalse(entry.sensitive); self.assertNotIn(entry.wire, set_wires)
        self.assertNotIn(0x110020, alt.wires())  # V30/V40 record word refused by the C90: not an alternative
        self.assertIn(0x20220, alt.wires())

    def test_unknown_or_other_commands_are_refused(self):
        for command in (1004, 1068, 307, 'x'):
            with self.assertRaises(cfg.ConfigError):
                alt.request(object(), command, 1)

    def test_lens_maps_to_the_login_layout(self):
        layout = type('S', (), {'first': 1, 'count': 2})()
        self.assertEqual((alt.channel_of(layout, 1), alt.channel_of(layout, 2), alt.channel_of(layout, None)), (1, 2, None))
        layout.first = 64; layout.count = 1
        self.assertEqual(alt.channel_of(layout, 1), 64)
        with self.assertRaises(cfg.InputPolicyError):
            alt.channel_of(layout, 2)


class Shapes(unittest.TestCase):
    def test_reply_classes_on_a_fake_camera(self):
        replies = {0x20220: frame(7, 1, sized(268)), 0x111096: frame(0, 13), 0x11301d: 'close', 0x113413: frame(7, 2)}
        with ConfigCamera(replies=replies) as camera:
            device = session()
            try:
                legacy = alt.shape_read(device, 108, 2)
                self.assertEqual((legacy.outcome, legacy.size, legacy.size_measured, legacy.size_word_ok), ('answered', 268, True, True))
                self.assertNotIn('payload', repr(legacy)); self.assertNotIn('payload', legacy.public())
                self.assertEqual(alt.shape_read(device, 3368, 2).outcome, 'refused_status13')
                self.assertEqual(alt.shape_read(device, 3226, 1).outcome, 'no_reply_closed')
                self.assertEqual(alt.shape_read(device, 3383, 1).outcome, 'refused_status')
            finally:
                device.close()
            packet = camera.sent(0x20220)[0]
            self.assertEqual(packet[32:], struct.pack('!i', 2))           # channel tail
            self.assertEqual(struct.unpack_from('!H', packet, 30)[0], 2)  # header channel
            ex = camera.sent(0x111096)[0]
            self.assertEqual(struct.unpack_from('!I', ex, 4)[0], 0x63000102)
            self.assertEqual((struct.unpack_from('!H', ex, 30)[0], ex[32:]), (2, b''))

    def test_unmeasured_size_is_reported_not_interpreted(self):
        with ConfigCamera(replies={0x111096: frame(7, 1, bytes(200))}) as _camera:
            device = session()
            try:
                shape = alt.shape_read(device, 3255, 1)
            finally:
                device.close()
        self.assertEqual((shape.outcome, shape.size, shape.size_measured, shape.size_word_ok), ('answered', 200, False, None))


class LensVerdict(unittest.TestCase):
    def shape(self, payload, outcome='answered'):
        return alt.Shape(1067, 1, outcome, 1, len(payload), True, True, payload)

    def test_verdicts(self):
        a, b = self.shape(b'A' * 8), self.shape(b'B' * 8)
        self.assertEqual(alt.compare_channels(a, b, a), 'differs')
        self.assertEqual(alt.compare_channels(a, a, a), 'same')
        self.assertEqual(alt.compare_channels(a, b, b), 'volatile')
        self.assertEqual(alt.compare_channels(a, self.shape(b'', 'refused_status13'), a), 'refused_status13')
        self.assertIsNone(self.shape(b'', 'refused_status13').digest)

    def test_lens_two_differs_on_loopback(self):
        def answer(body):
            channel = struct.unpack_from('!H', body, 14)[0]  # header bytes 30:32
            return frame(7, 1, sized(152, fill=channel))
        with ConfigCamera(replies={0x111096: answer}) as _camera:
            device = session()
            try:
                shapes = [alt.shape_read(device, 1067, channel) for channel in (1, 2, 1)]
            finally:
                device.close()
        self.assertEqual(alt.compare_channels(*shapes), 'differs')


if __name__ == '__main__':
    unittest.main()
