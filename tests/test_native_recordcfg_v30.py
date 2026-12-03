"""Portable fake-device tests for the private read-only recording subset."""
from contextlib import contextmanager
from pathlib import Path
import struct,unittest
from localcamhub_app.cameras.hikvision import camera_native_settings as existing
from localcamhub_app.cameras.hikvision import camera_native_recordcfg_v30 as candidate

def fixture():
    raw=bytearray(508);struct.pack_into('!I',raw,0,508);struct.pack_into('!I',raw,4,1)
    struct.pack_into('!III',raw,484,3,7,14);struct.pack_into('!H',raw,500,48)
    for day in range(7):
        struct.pack_into('!H',raw,8+day*4,1);raw[10+day*4]=9;raw[11+day*4]=155
        for slot in range(8):
            offset=36+(day*8+slot)*8
            raw[offset:offset+8]=bytes([slot,0,24,0,9,88,89,90])
    raw[496:500]=bytes([1,1,3,1]);raw[502:508]=bytes([1,2,0,1,1,200])
    return raw

class Device:
    def __init__(self,raw=None,status=1,returned=0,error=None):
        self.raw=fixture() if raw is None else raw;self.status=status;self.returned=returned;self.error=error;self.sent=[];self.opens=0;self.closed=0
    def command(self,number,tail):return struct.pack('!4I',32+len(tail),0x63000000,0,number)+bytes(16)+tail
    @contextmanager
    def wire(self):
        self.opens+=1
        try:yield self
        finally:self.closed+=1
    def send(self,packet):self.sent.append(packet)
    def frame(self):
        if self.error:raise self.error
        return (12345,self.status,self.returned,self.raw)

class ReadContractTests(unittest.TestCase):


    def test_read_unexposed_fields_and_no_server_retention_claim(self):
        decoded=candidate.decode(fixture())
        self.assertEqual(decoded['device_auto_delete_days'],14)
        self.assertEqual(decoded['lock_duration_hours'],48)
        self.assertEqual(decoded['post_record_seconds'],60)
        self.assertTrue(decoded['pre_record_as_much_as_possible'])
        self.assertIsNone(decoded['pre_record_seconds'])
        self.assertNotIn('archive_retention_days',decoded)
        self.assertFalse(decoded['media_existence_or_completeness_verified'])
        self.assertFalse(decoded['hardware_availability_verified'])

    def test_alias_keeps_original_wire_codes(self):
        decoded=candidate.decode(fixture())
        for day in decoded['days']:
            self.assertEqual(day['all_day_record_type_code'],6)
            self.assertEqual(day['all_day_record_type_wire_code'],9)
            for slot in day['slots']:
                self.assertEqual(slot['record_type_code'],6);self.assertEqual(slot['record_type_wire_code'],9)

    def test_reserved_zeroing_does_not_mutate_original_or_existing_view(self):
        raw=fixture();before=bytes(raw);old=existing.view('recording',raw);new=candidate.sdk_view(raw)
        self.assertEqual(bytes(raw),before);self.assertEqual(old[11],155);self.assertEqual(new[11],0)
        for slot in range(56):self.assertEqual(new[41+slot*8:44+slot*8],bytes(3))
        self.assertEqual(new[507],0);self.assertEqual(new[506],1)
        self.assertEqual(struct.unpack_from('<I',new,492)[0],14);self.assertNotEqual(old[492:496],new[492:496])

    def test_unavailable_retention_and_permanent_lock_are_distinct(self):
        raw=fixture();struct.pack_into('!I',raw,492,0xffffffff);struct.pack_into('!H',raw,500,0xffff)
        data=candidate.decode(raw)
        self.assertFalse(data['device_auto_delete_setting_supported']);self.assertIsNone(data['device_auto_delete_days'])
        self.assertTrue(data['permanent_lock']);self.assertIsNone(data['lock_duration_hours'])

    def test_unknown_codes_are_not_false_known_booleans(self):
        raw=fixture();struct.pack_into('!I',raw,4,2);struct.pack_into('!II',raw,484,99,99);raw[496]=2;raw[498]=99;raw[504]=2
        data=candidate.decode(raw)
        for key in ('record_enabled','redundancy_record_enabled','stream_type','scheduled_recording_management_enabled','post_record_seconds','pre_record_seconds'):self.assertIsNone(data[key])
        self.assertEqual(data['record_enabled_code'],2);self.assertEqual(data['stream_type_code'],99)

    def test_invalid_clock_remains_invalid_and_raw_values_preserved(self):
        raw=fixture();raw[36:40]=bytes([24,1,25,60]);slot=candidate.decode(raw)['days'][0]['slots'][0]
        self.assertFalse(slot['clock_values_valid']);self.assertEqual(slot['start_hour'],24);self.assertEqual(slot['end_hour'],25)

    def test_size_and_version_fail_closed(self):
        for raw in (b'',bytes(507),bytes(509),[0]*508):
            with self.assertRaises(candidate.RecordConfigError):candidate.sdk_view(raw)
        for version in (0,507,509):
            raw=fixture();struct.pack_into('!I',raw,0,version)
            with self.assertRaises(candidate.RecordConfigError):candidate.sdk_view(raw)

    def test_one_get_reuses_existing_transport_and_dynamic_reply_word(self):
        device=Device();result=candidate.RecordConfigReader(device).read(1)
        self.assertEqual((device.opens,device.closed,len(device.sent)),(1,1,1))
        packet=device.sent[0];self.assertEqual(struct.unpack_from('!4I',packet)[:2],(36,0x63000002))
        self.assertEqual(struct.unpack_from('!I',packet,12)[0],0x110020);self.assertEqual(packet[32:],struct.pack('!I',1))
        self.assertEqual(len(result['days']),7);self.assertEqual(len(result['days'][0]['slots']),8)

    def test_bad_channel_never_opens_connection(self):
        for channel in (True,False,0,-1,65,'1',1.0):
            device=Device()
            with self.assertRaises(ValueError):candidate.RecordConfigReader(device).read(channel)
            self.assertEqual(device.opens,0)

    def test_rejection_or_returned_word_not_retried(self):
        for status,returned in ((13,0),(1,7)):
            device=Device(status=status,returned=returned)
            with self.assertRaises(existing.RecordingError):candidate.RecordConfigReader(device).read(1)
            self.assertEqual((device.opens,device.closed,len(device.sent)),(1,1,1))

    def test_failed_response_decode_closes_transport_and_retains_no_revision(self):
        device=Device(raw=bytes(508));reader=candidate.RecordConfigReader(device)
        with self.assertRaises(candidate.RecordConfigError):reader.read(1)
        self.assertEqual(device.closed,1);self.assertFalse(hasattr(reader,'blobs'))

    def test_cancellation_and_network_errors_propagate_and_close(self):
        for error in (RuntimeError('synthetic cancellation'),OSError('synthetic network failure')):
            device=Device(error=error)
            with self.assertRaises(type(error)):candidate.RecordConfigReader(device).read(1)
            self.assertEqual(device.closed,1)

    def test_no_write_or_SDK_loading_in_extension(self):
        text=Path(candidate.__file__).read_text()
        self.assertNotIn('write_blob',text);self.assertNotIn('NET_DVR_Set',text);self.assertNotIn('library()',text)
        self.assertFalse(hasattr(candidate.RecordConfigReader,'write'))

if __name__=='__main__':unittest.main()
