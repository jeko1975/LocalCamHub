"""Offline tests only, using frozen synthetic SDK evidence and fake transports."""
from contextlib import contextmanager
from pathlib import Path
import hashlib,json,random,struct,sys,unittest
from unittest.mock import patch
from localcamhub_app.cameras.hikvision import camera_native_ccdparamcfg as candidate
from localcamhub_app.cameras.hikvision import camera_native_settings as existing
from localcamhub_app.cameras import sd_recordings as sd
from localcamhub_app.cameras import sd_recordings_sdk  # the DLL loader lives here; sd_recordings only re-exports it

ROOT=Path(__file__).resolve().parents[1]
def fixture():
    raw=bytearray(range(152));struct.pack_into('!I',raw,0,152)
    return raw

class FakeDevice:
    def __init__(self,reply=None,error=None):
        self.reply=reply if reply is not None else (123456,1,0,fixture())
        self.error=error;self.sent=[];self.opens=0;self.closed=0;self.commands=[]
    def command(self,command,tail):
        self.commands.append((command,tail))
        return struct.pack('!4I',32+len(tail),0x63000000,0,command)+bytes(16)+tail
    @contextmanager
    def wire(self):
        self.opens+=1
        try:yield self
        finally:self.closed+=1
    def send(self,packet):self.sent.append(packet)
    def frame(self):
        if self.error:raise self.error
        return self.reply

class CCDTests(unittest.TestCase):



    def test_additional_DWORDs_and_original_UI_exposure_are_little_endian(self):
        raw=fixture()
        for offset in (16,32,36,40,88,92,96,100,136,140):
            struct.pack_into('!I',raw,offset,0x12345678+offset)
        result=candidate.sdk_view(raw)
        for offset in (16,32,36,40,88,92,96,100,136,140):
            self.assertEqual(0x12345678+offset,struct.unpack_from('<I',result,offset)[0])

    def test_only_observed_reserved_bytes_are_zeroed_and_raw_is_unchanged(self):
        raw=fixture();before=bytes(raw);out=candidate.sdk_view(raw)
        for start,end in ((14,16),(30,32),(86,88),(104,108)):self.assertEqual(bytes(end-start),out[start:end])
        for start,end in ((23,28),(46,52),(56,72),(114,116),(144,148)):
            self.assertEqual(raw[start:end],out[start:end])
        self.assertEqual(before,bytes(raw))
        self.assertEqual(10,sum(b-a for a,b in candidate.SDK_ZERO_RANGES))

    def test_integrated_numeric_view_is_reused_not_modified(self):
        raw=fixture();before=existing.view('image',raw)
        with patch.object(existing,'view',wraps=existing.view) as view:
            candidate.sdk_view(raw);view.assert_called_once_with('image',raw)
        self.assertEqual(before,existing.view('image',raw))

    def test_strict_type_size_version_rejects_unknown_profiles(self):
        for bad in (None,'x',memoryview(fixture()),bytes(151),bytes(153)):
            with self.assertRaises(candidate.CCDParamError):candidate.sdk_view(bad)
        for version in (0,151,156,0xffffffff):
            raw=fixture();struct.pack_into('!I',raw,0,version)
            with self.assertRaises(candidate.CCDParamError):candidate.sdk_view(raw)

    def test_unexposed_documented_fields_and_reserved_DWORD_are_separate(self):
        raw=fixture()
        for offset,value in ((16,13),(32,50000),(36,31),(40,0xDEADBEEF),(88,101),(92,102),(96,103),(100,104),(136,105),(140,106)):
            struct.pack_into('!I',raw,offset,value)
        value=candidate.decode(raw)
        self.assertEqual(13,value['gain']['maximum_db_code'])
        self.assertEqual(50000,value['exposure']['video_exposure_microseconds'])
        self.assertEqual(31,value['exposure']['user_set_exposure_code'])
        self.assertEqual(104,value['backlight']['position_y2_code'])
        self.assertEqual(106,value['cmos_capture']['shutter_speed_2_code'])
        self.assertNotIn('3735928559',json.dumps(value))

    def test_unknown_enums_and_boolean_codes_do_not_become_known_capabilities(self):
        raw=fixture();raw[20]=255;raw[72]=255;raw[44]=7;raw[73]=8
        value=candidate.decode(raw)
        self.assertEqual(255,value['white_balance']['mode_code']);self.assertIsNone(value['white_balance']['mode'])
        self.assertIsNone(value['day_night']['mode']);self.assertIsNone(value['day_night']['switch_schedule_enabled'])
        self.assertIsNone(value['gamma']['enabled'])
        self.assertFalse(value['hardware_availability_verified']);self.assertFalse(value['physical_image_light_lens_operation_verified'])

    def test_day_night_clock_values_are_preserved_without_false_normalization(self):
        raw=fixture();raw[74]=23;raw[79]=58;raw[80]=59;raw[75]=6;raw[81]=0;raw[82]=1
        self.assertTrue(candidate.decode(raw)['day_night']['clock_values_valid'])
        raw[74]=24;value=candidate.decode(raw)['day_night']
        self.assertFalse(value['clock_values_valid']);self.assertEqual(24,value['begin_hour'])

    def test_reserved_identity_marker_and_raw_data_are_not_in_decoded_result(self):
        raw=fixture();raw[23:28]=b'FAKE!'
        encoded=json.dumps(candidate.decode(raw))
        self.assertNotIn('FAKE!',encoded);self.assertNotIn('raw_hex',encoded)

    def test_single_GET_reuses_transport_and_accepts_dynamic_response_word(self):
        device=FakeDevice()
        with patch.object(sd_recordings_sdk,'library',side_effect=AssertionError('SDK must not load')):
            value=candidate.CCDParamReader(device).read()
        self.assertEqual([(0x111096,b'')],device.commands)
        self.assertEqual(1,device.opens);self.assertEqual(1,device.closed)
        self.assertEqual((32,0x63000002,0,0x111096),struct.unpack_from('!4I',device.sent[0]))
        self.assertTrue(value['channel_not_serialized'])

    def test_channel_selector_is_not_an_unsupported_per_lens_claim(self):
        device=FakeDevice()
        with self.assertRaises(TypeError):candidate.CCDParamReader(device).read(2)
        self.assertFalse(device.commands);self.assertEqual(0,device.opens)

    def test_rejection_and_returned_field_fail_without_retry_or_cached_revision(self):
        for reply in ((999,13,0,b''),(999,1,1,fixture())):
            device=FakeDevice(reply)
            with self.assertRaises(sd.RecordingError):candidate.CCDParamReader(device).read()
            self.assertEqual(1,device.opens);self.assertEqual(1,device.closed)
            self.assertEqual(1,len(device.commands))

    def test_network_and_cancel_exceptions_propagate_and_close(self):
        for error in (TimeoutError('synthetic timeout'),RuntimeError('synthetic cancellation')):
            device=FakeDevice(error=error)
            with self.assertRaises(type(error)):candidate.CCDParamReader(device).read()
            self.assertEqual(1,device.closed)

    def test_malformed_reply_is_rejected_after_connection_close(self):
        device=FakeDevice((123,1,0,bytes(100)))
        with self.assertRaises(candidate.CCDParamError):candidate.CCDParamReader(device).read()
        self.assertEqual(1,device.closed)

    def test_extension_has_no_write_or_SDK_loader_entrypoint(self):
        self.assertFalse(hasattr(candidate.CCDParamReader,'write'))
        self.assertFalse(hasattr(candidate.CCDParamReader,'write_blob'))
        self.assertIsNone(sd._sdk)

if __name__=='__main__':unittest.main()
