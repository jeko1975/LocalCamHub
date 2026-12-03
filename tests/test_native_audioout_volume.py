# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Fake-peer tests only; no camera, SDK, audio, or write initialization."""
from contextlib import contextmanager
import struct
import unittest

from localcamhub_app.cameras.hikvision import camera_native_settings as existing
from localcamhub_app.cameras.sd_recordings import RecordingError
from localcamhub_app.cameras.hikvision import camera_native_audioout_volume as candidate

def fixture(volume=50):
    raw=bytearray(range(68))
    struct.pack_into('!H',raw,0,68)
    raw[4]=volume
    return bytes(raw)

class Device:
    def __init__(self,raw=None,status=1,returned=0):
        self.raw=fixture() if raw is None else raw
        self.status=status;self.returned=returned;self.sent=[]
    def command(self,command,tail=b''):
        if command!=candidate.WIRE_GET:raise AssertionError('Only GET volume allowed')
        return struct.pack('!4I',32+len(tail),0x63000000,0,command)+bytes(16)+tail
    @contextmanager
    def wire(self):
        outer=self
        class Peer:
            def send(self,packet):outer.sent.append(packet)
            def frame(self):return sum(outer.raw)+1,outer.status,outer.returned,outer.raw
        yield Peer()

class FullRead(unittest.TestCase):
    def test_normalizes_reserved_and_reuses_existing_volume(self):
        raw=fixture(75);before=bytes(raw);abi=candidate.sdk_view(raw)
        self.assertEqual(abi[:5],struct.pack('<I',68)+b'K')
        self.assertEqual(abi[5:],bytes(63));self.assertEqual(raw,before)
        self.assertEqual(abi[:5],existing.view('speaker',raw)[:5])
        self.assertEqual(existing.view('speaker',raw)[5:],raw[5:])
    def test_validity_does_not_clamp_unknown_codes(self):
        for volume in (0,50,100,101,255):
            with self.subTest(volume=volume):
                out=candidate.decode(fixture(volume))
                self.assertEqual(out['volume_code'],volume)
                self.assertEqual(out['documented_range_valid'],volume<=100)
                self.assertEqual(out['configured_volume_percent'],volume if volume<=100 else None)
    def test_profile_checks_WORD_and_ignores_opaque_header_bytes(self):
        for suffix in (b'\0\0',b'\0\1',b'\1\0',b'\xff\xff'):
            raw=bytearray(fixture());raw[2:4]=suffix
            self.assertEqual(candidate.sdk_view(raw)[:4],struct.pack('<I',68))
        for version in (0,1,64,69,65535):
            raw=bytearray(fixture());struct.pack_into('!H',raw,0,version)
            with self.subTest(version=version),self.assertRaises(candidate.AudioOutVolumeError):candidate.sdk_view(raw)
    def test_bad_type_or_length_rejected(self):
        for raw in (None,'x',memoryview(fixture()),b'',fixture()[:-1],fixture()+b'\0'):
            with self.subTest(kind=type(raw).__name__),self.assertRaises(candidate.AudioOutVolumeError):candidate.sdk_view(raw)
    def test_no_metadata_overstates_physical_support(self):
        result=candidate.decode(fixture())
        self.assertFalse(result['hardware_availability_verified'])
        self.assertFalse(result['sound_emission_verified'])
        self.assertNotIn('raw',result);self.assertNotIn('reserved',result)
    def test_exact_one_GET_with_channel_tail(self):
        for channel in (1,2,64):
            device=Device();result=candidate.AudioOutVolumeReader(device).read(channel)
            self.assertEqual(result['volume_code'],50);self.assertEqual(len(device.sent),1)
            packet=device.sent[0]
            self.assertEqual(struct.unpack('!4I',packet[:16]),(36,0x63000002,0,0x113026))
            self.assertEqual(packet[32:],struct.pack('!I',channel))
    def test_invalid_channel_sends_nothing(self):
        for channel in (0,65,-1,True,1.0,'1',None):
            device=Device()
            with self.subTest(channel=channel),self.assertRaises(ValueError):candidate.AudioOutVolumeReader(device).read(channel)
            self.assertEqual(device.sent,[])
    def test_transport_errors_remain_fail_closed(self):
        for status,returned in ((0,0),(2,0),(1,3)):
            device=Device(status=status,returned=returned)
            with self.subTest(status=status,returned=returned),self.assertRaises(RecordingError):candidate.AudioOutVolumeReader(device).read(1)
            self.assertEqual(len(device.sent),1)
    def test_malformed_payload_not_returned(self):
        for raw in (b'',fixture()[:-1],bytes(68)):
            device=Device(raw)
            with self.subTest(length=len(raw)),self.assertRaises(candidate.AudioOutVolumeError):candidate.AudioOutVolumeReader(device).read(1)
    def test_read_only_surface(self):
        reader=candidate.AudioOutVolumeReader(Device())
        for name in ('write','write_blob','payload','save','set_volume'):
            self.assertFalse(hasattr(reader,name))

if __name__=='__main__':unittest.main()
