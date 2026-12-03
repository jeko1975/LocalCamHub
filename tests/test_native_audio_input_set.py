import unittest
from localcamhub_app.cameras.hikvision import camera_native_audio_input_set as target

# Synthetic SDK oracle bytes only: no private header or camera configuration.
HEADER = bytes.fromhex('0000002c6300000268ddb2e6001132020100007f0102030400505631964e0001')

class AudioInputSetTests(unittest.TestCase):
    def test_fixed_sdk_packet_fixtures(self):
        profiles = [(1,'0032010000000000','000000010032010000000000'),
            (1,'0000000000000000','000000010000000000000000'),
            (64,'0164010000000000','000000400164010000000000'),
            (2,'ffffffffffffffff','00000002ffffff0000000000'),
            (1,'003201ffffffffff','000000010032010000000000')]
        for channel, raw, expected in profiles:
            with self.subTest(channel=channel, raw=raw):
                packet=target.encode_request(HEADER,channel,bytes.fromhex(raw))
                expected_header=HEADER[:30]+channel.to_bytes(2,'big')
                self.assertEqual(packet,expected_header+bytes.fromhex(expected))
    def test_input_immutable_and_reserved_zeroed(self):
        raw=bytearray.fromhex('003201ffffffffff');before=raw[:]
        self.assertEqual(target.encode_payload(raw),bytes.fromhex('0032010000000000'))
        self.assertEqual(raw,before)
    def test_unknown_codes_are_preserved_not_clamped(self):
        self.assertEqual(target.encode_payload(bytes([255]*8)),b'\xff'*3+b'\0'*5)
    def test_strict_input_size_and_type(self):
        for raw in (b'',bytes(7),bytes(9),None,[0]*8,memoryview(bytes(8))):
            with self.subTest(raw=type(raw).__name__),self.assertRaises(target.AudioInputSetError):target.encode_payload(raw)
    def test_strict_channel_before_encoding(self):
        for channel in (0,-1,65,True,1.0,'1',None):
            with self.subTest(channel=channel),self.assertRaises(target.AudioInputSetError):target.encode_request(HEADER,channel,bytes(8))
    def test_strict_header(self):
        for header in (b'',bytes(31),bytes(33),bytearray(32),None):
            with self.subTest(header=type(header).__name__),self.assertRaises(target.AudioInputSetError):target.encode_request(header,1,bytes(8))
    def test_preserves_unmodeled_synthetic_header(self):
        header=bytes(range(32));packet=target.encode_request(header,1,bytes(8))
        self.assertEqual(packet[8:12],header[8:12]);self.assertEqual(packet[16:30],header[16:30])
        self.assertEqual(header,bytes(range(32)))
    def test_physical_dispatch_always_blocked_before_sender(self):
        class Sender:
            def send(self,*args):raise AssertionError('Must never dispatch')
        with self.assertRaises(target.PhysicalWriteBlocked):target.apply(Sender(),1,bytes(8),allow_physical=True)

if __name__=='__main__':unittest.main()
