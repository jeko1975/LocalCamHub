"""Portable tests: no DLL, private JSON, network, credentials or real device."""
import ctypes as C
import hashlib
import random
import struct
import unittest
from localcamhub_app.cameras.hikvision import camera_native_video_input_effect as candidate


def fixture(mode=255, values=(11, 22, 33, 44, 55, 66)):
    raw = bytearray(248)
    struct.pack_into('!IH', raw, 0, 248, mode)
    struct.pack_into('!6I', raw, 152, *values)
    return bytes(raw)


class FakeWire:
    def __init__(self, reply): self.reply = reply; self.sent = []
    def __enter__(self): return self
    def __exit__(self, *args): pass
    def send(self, packet): self.sent.append(packet)
    def frame(self): return self.reply


class FakeDevice:
    def __init__(self, reply=None):
        self.transport = FakeWire(reply if reply is not None else (99, 1, 0, fixture()))
        self.calls = []
    def command(self, command, tail):
        self.calls.append((command, tail))
        return struct.pack('!4I', 36, 0x63000000, 0xabcdef01, command) + bytes(range(16)) + tail
    def wire(self): return self.transport


class VideoInputEffectTests(unittest.TestCase):
    def test_independent_documented_abi_offsets(self):
        class Effect(C.LittleEndianStructure):
            _fields_ = [('values', C.c_uint32 * 6), ('reserved', C.c_uint8 * 12)]
        class Layout(C.LittleEndianStructure):
            _fields_ = [('size', C.c_uint32), ('mode', C.c_uint16), ('r1', C.c_uint8 * 146),
                        ('effect', Effect), ('r2', C.c_uint8 * 60)]
        self.assertEqual((C.sizeof(Effect), C.sizeof(Layout), Layout.effect.offset, Layout.r2.offset), (36, 248, 152, 188))
        layout = Layout.from_buffer_copy(candidate.sdk_view(fixture()))
        self.assertEqual((layout.size, layout.mode, list(layout.effect.values)), (248, 255, [11, 22, 33, 44, 55, 66]))

    def test_modes_and_values_without_clamping(self):
        for mode, name in ((0, 'standard'), (1, 'indoor'), (2, 'dim_light'), (3, 'outdoor'), (255, 'custom')):
            result = candidate.decode(fixture(mode))
            self.assertEqual(result['mode'], name)
        result = candidate.decode(fixture(65535, (0, 255, 256, 0x12345678, 0xffffffff, 1)))
        self.assertIsNone(result['mode']); self.assertFalse(result['mode_known'])
        self.assertEqual(list(result['effect_values'].values()), [0, 255, 256, 0x12345678, 0xffffffff, 1])
        self.assertEqual(list(result['documented_range_valid'].values()), [True, True, False, False, False, True])
        self.assertFalse(result['effective_picture_values_verified'])

    def test_reserve_zeroing_no_input_mutation(self):
        raw = bytearray(fixture()); raw[6:152] = b'X' * 146; raw[176:] = b'Y' * 72
        before = raw[:]; abi = candidate.sdk_view(raw)
        self.assertEqual(abi[6:152], bytes(146)); self.assertEqual(abi[176:], bytes(72)); self.assertEqual(raw, before)

    def test_fail_closed_size_and_type(self):
        for raw in (None, 'x' * 248, bytes(247), bytes(249), bytes(248), struct.pack('!I', 249) + bytes(244)):
            with self.subTest(raw_type=type(raw)), self.assertRaises(candidate.VideoInputEffectError): candidate.decode(raw)

    def test_request_matches_observed_command_channel_and_header(self):
        for channel in (1, 2, 64):
            device = FakeDevice(); candidate.VideoInputEffectReader(device).read(channel)
            self.assertEqual(device.calls, [(0x111166, struct.pack('!I', channel))])
            self.assertEqual(len(device.transport.sent), 1)
            packet = device.transport.sent[0]
            self.assertEqual(struct.unpack('!4I', packet[:16]), (36, 0x63000002, 0xabcdef01, 0x111166))
            self.assertEqual(packet[16:30], bytes(range(14)))
            self.assertEqual(packet[30:], struct.pack('!HI', channel, channel))
        self.assertFalse(hasattr(candidate.VideoInputEffectReader, 'write'))

    def test_channel_policy_precedes_all_io(self):
        for channel in (0, -1, 65, True, '1', None):
            device = FakeDevice()
            with self.subTest(channel=channel), self.assertRaises(candidate.VideoInputEffectError): candidate.VideoInputEffectReader(device).read(channel)
            self.assertEqual(device.calls, []); self.assertEqual(device.transport.sent, [])

    def test_bad_request_packet_precedes_wire(self):
        for packet in (None, bytes(35), bytes(36), struct.pack('!4I', 36, 1, 0, 0x111167) + bytes(20)):
            device = FakeDevice(); device.command = lambda *_: packet
            with self.assertRaises(candidate.VideoInputEffectError): candidate.VideoInputEffectReader(device).read(1)
            self.assertEqual(device.transport.sent, [])

    def test_status_returnword_and_lengths(self):
        for reply in ((1, 0, 0, fixture()), (1, 2, 0, fixture()), (1, 1, 3, fixture()), (1, 1, 0, bytes(247))):
            with self.subTest(reply=reply[:3]), self.assertRaises(candidate.VideoInputEffectError): candidate.VideoInputEffectReader(FakeDevice(reply)).read(1)

    def test_payload_dependent_reply_word(self):
        for word in (0, 1, 123, 0xffffffff):
            result = candidate.VideoInputEffectReader(FakeDevice((word, 1, 0, fixture()))).read(1)
            self.assertEqual(result['mode_code'], 255)

    def test_independent_pinned_sdk_full_abi_hashes(self):
        # Digests observed from separately executed pinned DLL, not candidate.
        hashes = (
            '2bd18df8bf4311ff75778986cbd4439c9a5757fd3c123b0aacbffe5f2d0eb8d5',
            '3e0f6eeadca42dd91641dd034988c51afdd677d7e1bb6e4ccc5cfcef7458558c',
            'fd0cedddc1b1f7777ceac743fbd012a011950282831d6cb31654a13dc7f33de8',
            'd111e925ce33d81f891ad31909d8fffef5a540e61e2c23d09916f04ad6fae6a1',
            'c40d1e8ecd0ac5ee4814a747470f02005de0cc8da2491884a826d1b894b9ae76',
            '54aecdd117ef2ac244e8739af216c90a177a514be3d8b0b46db99d10c5e58af5',
            '4a47221a6b8f0e7cf7d8b5ca58d6f6c0c2ec3200c0328b57efa75a1a6b3db29e',
            '668c59ac51190fcaf2a5f8e0361f4fd420dcd378b65df74078681bc57f03a812')
        seed = random.Random(202610251286)
        for digest in hashes:
            raw = bytearray(seed.randbytes(248)); struct.pack_into('!I', raw, 0, 248)
            self.assertEqual(hashlib.sha256(candidate.sdk_view(raw)).hexdigest(), digest)


if __name__ == '__main__': unittest.main()
