"""Portable fake-only tests; no SDK load, credentials or network connections."""
import hashlib
import random
import struct
import unittest
from localcamhub_app.cameras.hikvision import camera_native_audioinput as candidate

class FakeWire:
    def __init__(self, reply): self.reply=reply; self.sent=[]
    def __enter__(self): return self
    def __exit__(self,*args): pass
    def send(self,packet): self.sent.append(packet)
    def frame(self): return self.reply

class FakeDevice:
    def __init__(self,reply=(999,1,0,bytes([0,50,1,0,0,0,0,0]))):
        self.transport=FakeWire(reply); self.calls=[]
    def command(self, command, tail):
        self.calls.append((command,tail))
        return struct.pack('!4I',36,1,0,command)+bytes(16)+tail
    def wire(self): return self.transport

class AudioInputTests(unittest.TestCase):
    def test_known_codes(self):
        decoded=candidate.decode(bytes([0,100,1,0,0,0,0,0]))
        self.assertEqual((decoded['input_type'],decoded['configured_volume_percent'],decoded['noise_filter_enabled']),('microphone',100,True))
        self.assertEqual(candidate.decode(bytes([1,0,0,0,0,0,0,0]))['input_type'],'line')
    def test_unknown_codes_never_clamped(self):
        decoded=candidate.decode(bytes([255,255,255,0,0,0,0,0]))
        self.assertEqual([decoded[k] for k in ('input_type_code','volume_code','noise_filter_code')],[255]*3)
        self.assertIsNone(decoded['input_type']); self.assertIsNone(decoded['configured_volume_percent']); self.assertIsNone(decoded['noise_filter_enabled'])
    def test_reserved_bytes_zeroed_without_mutation(self):
        raw=bytearray([1,101,2,3,4,5,6,7]); before=raw[:]
        self.assertEqual(candidate.sdk_view(raw),bytes([1,101,2,0,0,0,0,0])); self.assertEqual(raw,before)
    def test_strict_length(self):
        for raw in (b'',bytes(3),bytes(7),bytes(9),None,'12345678'):
            with self.subTest(raw=raw),self.assertRaises(candidate.AudioInputError):candidate.decode(raw)
    def test_channel_bounds_before_connection(self):
        for channel in (0,-1,65,True,'1',None):
            device=FakeDevice()
            with self.subTest(channel=channel),self.assertRaises(candidate.AudioInputError):candidate.AudioInputReader(device).read(channel)
            self.assertEqual(device.calls,[]);self.assertEqual(device.transport.sent,[])
    def test_exact_get_and_no_write_surface(self):
        for channel in (1,2,64):
            device=FakeDevice(); candidate.AudioInputReader(device).read(channel)
            self.assertEqual(device.calls,[(0x113201,struct.pack('!I',channel))])
            packet=device.transport.sent[0]
            self.assertEqual(struct.unpack('!4I',packet[:16]),(36,0x63000002,0,0x113201))
            self.assertEqual(packet[32:],struct.pack('!I',channel))
        self.assertFalse(hasattr(candidate.AudioInputReader,'write'))
    def test_fail_closed_status_and_returned(self):
        for status,ret in ((0,0),(2,0),(1,3)):
            device=FakeDevice((123,status,ret,bytes(8)))
            with self.subTest(status=status,returned=ret),self.assertRaises(candidate.AudioInputError):candidate.AudioInputReader(device).read(1)
    def test_payload_word_varies(self):
        for family in (0,1,123,0xffffffff):
            self.assertEqual(candidate.AudioInputReader(FakeDevice((family,1,0,bytes(8)))).read(1)['volume_code'],0)
    def test_length_after_confirmed_status(self):
        with self.assertRaises(candidate.AudioInputError):candidate.AudioInputReader(FakeDevice((1,1,0,bytes(7)))).read(1)
    def test_sdk_differential_hashes(self):
        # Deterministic synthetic inputs from the separately executed pinned DLL.
        # Embedded digests keep this test portable without staging evidence files.
        hashes=(
            'ed6bccb6f589cbd91807c5a09e4b838ad86b8b4dc3894d0c9dce0414b7b6b841',
            '78995573ac022ab283e649807f23cae736b73c2e3858f21a6d647d0a0d252d44',
            'cb10734f37414aaad406a3c90006259443ff0b66df273321f51e05d2eaafbcb1',
            'e5ecb413981391b90f6978f073a922918bcad86370f94038215adaa9fb24656a',
            'e860342195ca8ea538804d7e3ba84f14f851c4b019eed53df9a47829d9602061',
            '80dfdfd63d35a5f263f1e0e4e05584b3d376ab1775b88edd8c33ce472830d399',
            '394643833ebaef0f2675ae5a2e5014d0ee910a9b7827ad53a1bd9f6b5c7399cc',
            'c6e885677c5fef499fcbe4077dbc74551f7155fe24b882ddf019f971b54551e8')
        seed=random.Random(202610253201)
        for digest in hashes:
            expected=candidate.sdk_view(seed.randbytes(8))
            self.assertEqual(hashlib.sha256(expected).hexdigest(),digest)

if __name__=='__main__':unittest.main()
