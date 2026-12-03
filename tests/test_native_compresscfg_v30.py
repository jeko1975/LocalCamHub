"""Offline fake-device tests. No SDK import, live device or real encoding values."""
from contextlib import contextmanager
from pathlib import Path
import struct,unittest
from localcamhub_app.cameras.hikvision import camera_native_settings as existing
from localcamhub_app.cameras.hikvision import camera_native_compresscfg_v30 as candidate

def fixture():
    raw=bytearray(116);struct.pack_into('!I',raw,0,116)
    for index,base in enumerate(candidate.BASES):
        raw[base]=[2,254,129,1][index]
        raw[base+1:base+4]=bytes([255,1,5])
        struct.pack_into('!I',raw,base+4,0x80000400+index)
        struct.pack_into('!I',raw,base+8,10+index)
        struct.pack_into('!H',raw,base+12,0x1234+index)
        raw[base+14:base+26]=bytes([2,0xa5,10,12,2,1,4,5,40,3,3,0])
        struct.pack_into('!H',raw,base+26,0x8123+index)
    return raw

class FakeDevice:
    def __init__(self,response=None,error=None):
        self.response=(987654,1,0,fixture()) if response is None else response
        self.error=error;self.sent=[];self.opened=0;self.closed=0
    def command(self,number,tail):
        return struct.pack('!4I',32+len(tail),0x63000000,0,number)+bytes(16)+tail
    @contextmanager
    def wire(self):
        self.opened+=1
        try:yield self
        finally:self.closed+=1
    def send(self,packet):self.sent.append(packet)
    def frame(self):
        if self.error:raise self.error
        return self.response

class CompressionTests(unittest.TestCase):
    def test_existing_numeric_codec_is_reused_and_original_unmodified(self):
        raw=fixture();before=bytes(raw);abi=candidate.sdk_view(raw)
        for index,base in enumerate(candidate.BASES):
            self.assertEqual(struct.unpack_from('<I',abi,base+4)[0],0x80000400+index)
            self.assertEqual(struct.unpack_from('<I',abi,base+8)[0],10+index)
            self.assertEqual(struct.unpack_from('<H',abi,base+12)[0],0x1234+index)
            self.assertEqual(abi[base+15],0xa5)  # SDK preserves this reserved byte.
        self.assertEqual(bytes(raw),before)

    def test_all_four_average_bitrate_words_are_network_to_abi_little_endian(self):
        abi=candidate.sdk_view(fixture())
        for index,base in enumerate(candidate.BASES):
            self.assertEqual(struct.unpack_from('<H',abi,base+26)[0],0x8123+index)


    def test_event_enable_and_auto_differ_from_other_roles(self):
        expected={1:(0,0),2:(1,1),126:(1,126),128:(1,129),129:(1,128),254:(254,254)}
        for code,(normal,event) in expected.items():
            self.assertEqual(candidate.stream_type_sdk(code),normal)
            self.assertEqual(candidate.stream_type_sdk(code,event=True),event)

    def test_reserved_record_is_explicit_and_never_hardware_presence(self):
        result=candidate.decode(fixture())
        self.assertEqual(len(result['records']),4)
        self.assertTrue(result['records'][1]['reserved_record'])
        self.assertTrue(all(not x['physical_stream_presence_verified'] for x in result['records']))
        self.assertFalse(result['hardware_availability_verified'])

    def test_nominal_fps_and_encoding_codes_are_not_source_continuity_proof(self):
        result=candidate.decode(fixture());record=result['records'][0]
        self.assertEqual(record['nominal_video_fps'],10)
        self.assertEqual(record['video_encoding'],'h265')
        self.assertEqual(record['audio_encoding'],'aac_lc')
        self.assertFalse(result['source_frame_count_or_continuity_verified'])

    def test_unknown_codes_and_full_auto_rates_remain_distinct(self):
        raw=fixture();base=4
        struct.pack_into('!I',raw,base+8,0xfffffffe)
        struct.pack_into('!I',raw,base+4,0xfffffffe)
        raw[base+16]=200;raw[base+17]=201
        record=candidate.decode(raw)['records'][0]
        self.assertIsNone(record['nominal_video_fps'])
        self.assertTrue(record['frame_rate_auto_code']);self.assertFalse(record['frame_rate_full_code'])
        self.assertTrue(record['video_bitrate_auto'])
        self.assertEqual(record['video_encoding_code'],200);self.assertIsNone(record['video_encoding'])
        self.assertEqual(record['audio_encoding_code'],201);self.assertIsNone(record['audio_encoding'])

    def test_strict_size_type_and_version(self):
        for raw in (None,'x',bytes(115),bytes(117),bytes(116)):
            with self.assertRaises(candidate.CompressionConfigError):candidate.sdk_view(raw)
        raw=fixture();struct.pack_into('!I',raw,0,120)
        with self.assertRaises(candidate.CompressionConfigError):candidate.sdk_view(raw)
        for code in (True,-1,256,1.0):
            with self.assertRaises(candidate.CompressionConfigError):candidate.stream_type_sdk(code)

    def test_one_get_reuses_transport_and_accepts_dynamic_response_word(self):
        device=FakeDevice();result=candidate.CompressionConfigReader(device).read(1)
        self.assertEqual(len(result['records']),4);self.assertEqual(device.opened,1);self.assertEqual(device.closed,1)
        self.assertEqual(len(device.sent),1)
        size,family,_,command=struct.unpack_from('!4I',device.sent[0])
        self.assertEqual((size,family,command),(36,0x63000002,0x110040))
        self.assertEqual(device.sent[0][32:],struct.pack('!I',1))

    def test_invalid_channel_rejected_before_io(self):
        for channel in (True,0,-1,65,1.0,'1'):
            device=FakeDevice()
            with self.assertRaises(ValueError):candidate.CompressionConfigReader(device).read(channel)
            self.assertEqual(device.opened,0)

    def test_rejection_and_unexpected_returned_field_close_and_never_retry(self):
        for response in ((5,13,0,b''),(5,1,99,fixture())):
            device=FakeDevice(response=response)
            with self.assertRaises(existing.RecordingError):candidate.CompressionConfigReader(device).read(1)
            self.assertEqual((device.opened,device.closed,len(device.sent)),(1,1,1))

    def test_malformed_size_rejected_after_closed_read(self):
        device=FakeDevice(response=(3,1,0,bytes(117)))
        with self.assertRaises(candidate.CompressionConfigError):candidate.CompressionConfigReader(device).read(1)
        self.assertEqual(device.closed,1)

    def test_network_and_cancellation_propagate_and_close(self):
        for error in (OSError('synthetic network'),KeyboardInterrupt('synthetic cancel')):
            device=FakeDevice(error=error)
            with self.assertRaises(type(error)):candidate.CompressionConfigReader(device).read(1)
            self.assertEqual(device.closed,1)


    def test_module_has_no_sdk_loader_write_or_set_entrypoint(self):
        source=Path(candidate.__file__).read_text()
        self.assertNotIn('ctypes',source);self.assertNotIn('sd.library',source)
        self.assertFalse(any(name.startswith(('save','set_','write')) for name in vars(candidate)))

if __name__=='__main__':unittest.main()
