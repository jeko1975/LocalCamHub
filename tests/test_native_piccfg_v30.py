import ast
from contextlib import contextmanager
import hashlib,json,random,struct,sys,unittest
from pathlib import Path
from unittest.mock import patch
from localcamhub_app.cameras.hikvision import camera_native_piccfg_v30 as candidate
from localcamhub_app.cameras.hikvision import camera_native_settings as existing
from localcamhub_app.cameras import sd_recordings as sd
ROOT=Path(__file__).resolve().parents[1]

def fixture():
    raw=bytearray(candidate.WIRE_SIZE);struct.pack_into('!I',raw,0,len(raw))
    raw[4:36]=b'SYNTHETIC-PRIVATE-NAME'.ljust(32,b'\0')
    raw[40:104]=b'SYNTHETIC-PRIVATE-RESERVED'.ljust(64,b'\0')
    return raw

class FakeDevice:
    def __init__(self,reply=None,error=None):
        self.reply=(1234567,1,0,fixture()) if reply is None else reply
        self.error=error;self.packets=[];self.opens=0;self.closed=0
    def command(self,number,tail=b''):
        return struct.pack('!4I',32+len(tail),0x63000000,0,number)+bytes(16)+tail
    @contextmanager
    def wire(self):
        self.opens+=1
        try:yield self
        finally:self.closed+=1
    def send(self,packet):self.packets.append(packet)
    def frame(self):
        if self.error:raise self.error
        return self.reply

class PictureConfigTests(unittest.TestCase):


    def test_length_type_and_version_rejected_before_existing_codec(self):
        for raw in (None,'bad',bytes(1967),bytes(1969),bytes(1968)):
            with patch.object(existing,'view',side_effect=AssertionError('must not reach codec')):
                with self.assertRaises(candidate.PictureConfigError):candidate.sdk_view(raw)
        raw=fixture();struct.pack_into('!I',raw,0,7752)
        with self.assertRaises(candidate.PictureConfigError):candidate.decode(raw)

    def test_reuses_compact_grid_codec_and_preserves_original(self):
        raw=fixture();raw[608]=129;before=bytes(raw)
        original=existing.view
        with patch.object(existing,'view',wraps=original) as view:
            abi=candidate.sdk_view(raw)
        view.assert_called_once_with('osd',raw)
        self.assertEqual(raw,before)
        self.assertEqual(abi[768:776],bytes([1,0,0,0,0,0,0,1]))
        self.assertEqual(struct.unpack_from('<I',abi)[0],7752)

    def test_video_format_and_unexposed_DWORDs(self):
        raw=fixture()
        for offset in (36,116,364,1380,1640,1652,1896,1952):struct.pack_into('!I',raw,offset,0x12345678)
        abi=candidate.sdk_view(raw)
        for offset in (36,116,444,6916,7304,7316,7640,7696):self.assertEqual(struct.unpack_from('<I',abi,offset)[0],0x12345678)

    def test_lost_enable_low_byte_and_padding_sdk_normalization(self):
        raw=fixture();raw[112:116]=bytes([3,4,5,201]);raw[360:364]=bytes([7,8,9,202])
        abi=candidate.sdk_view(raw)
        self.assertEqual(abi[112:116],bytes([201,0,0,0]))
        self.assertEqual(abi[440:444],bytes([202,0,0,0]))

    def test_three_handle_linkage_bitfields_expand_all_96_positions(self):
        for source,target in ((120,120),(1384,6920),(1656,7320)):
            for bit in range(96):
                raw=fixture();raw[source+bit//8]|=1<<(bit%8)
                flags=candidate.sdk_view(raw)[target:target+96]
                self.assertEqual(sum(flags),1);self.assertEqual(flags[bit],1)

    def test_motion_record_channels_expand_only_evidenced_64_slots(self):
        for bit in range(64):
            raw=fixture();raw[1624+bit//8]|=1<<(bit%8)
            flags=candidate.sdk_view(raw)[7240:7304]
            self.assertEqual(sum(flags),1);self.assertEqual(flags[bit],1)

    def test_SDK_ignored_fields_and_reserved_bytes_not_reinterpreted(self):
        raw=fixture();before=candidate.sdk_view(raw)
        for start,end in ((132,136),(380,384),(1396,1400),(1632,1640),(1668,1672),(1379,1380),(1951,1952),(1959,1960)):
            raw[start:end]=bytes([255])*(end-start)
        self.assertEqual(candidate.sdk_view(raw),before)
        self.assertEqual(before[7712:],bytes(40))

    def test_all_three_schedule_blocks_and_invalid_clock_preserved(self):
        raw=fixture()
        for start in (136,1400,1672):
            for slot in range(56):raw[start+slot*4:start+slot*4+4]=bytes([slot%24,slot%60,24,0])
            raw[start:start+4]=bytes([255,255,255,255])
        data=candidate.decode(raw)
        for key in ('signal_lost','motion','tamper'):
            self.assertEqual(len(data[key]['days']),7)
            self.assertEqual(len(data[key]['days'][0]['slots']),8)
            first=data[key]['days'][0]['slots'][0]
            self.assertEqual(first['start_hour'],255);self.assertFalse(first['clock_values_valid'])
            self.assertTrue(data[key]['days'][-1]['slots'][-1]['clock_values_valid'])

    def test_privacy_and_tamper_rectangles_are_distinct_native_words(self):
        raw=fixture();struct.pack_into('!4H',raw,1644,11,22,33,44)
        for index in range(4):struct.pack_into('!4H',raw,1900+index*8,index+1,index+2,index+3,index+4)
        data=candidate.decode(raw)
        self.assertEqual(data['tamper']['rectangle'],{'left':11,'top':22,'width':33,'height':44})
        self.assertEqual(data['privacy']['rectangles'][3],{'left':4,'top':5,'width':6,'height':7,'region_index':3})

    def test_new_OSD_fields_and_RGB_padding(self):
        raw=fixture();raw[1944:1952]=bytes(range(1,9));raw[1956:1964]=bytes(range(11,19))
        struct.pack_into('!I',raw,1952,0x12345678);struct.pack_into('!2H',raw,1964,321,654)
        abi=candidate.sdk_view(raw);osd=candidate.decode(raw)['osd']
        self.assertEqual(abi[7695],0);self.assertEqual(abi[7703],0)
        self.assertEqual(osd['color_rgb'],[5,6,7]);self.assertEqual(osd['background_rgb'],[11,12,13])
        self.assertEqual(osd['boundary_code'],0x12345678)
        self.assertEqual((osd['tilt_left'],osd['tilt_top']),(321,654))

    def test_decoded_result_excludes_names_and_reserved_private_bytes(self):
        data=candidate.decode(fixture());serialized=json.dumps(data)
        self.assertNotIn('SYNTHETIC-PRIVATE',serialized)
        self.assertTrue(data['name_excluded']);self.assertTrue(data['reserved_channel_bytes_excluded'])
        self.assertFalse(data['hardware_availability_verified'])
        self.assertFalse(data['recorded_media_or_actual_alarm_operation_verified'])
        self.assertEqual(data['motion']['output_linkages'][0]['output_slot_index'],0)

    def test_one_GET_exact_request_with_variable_second_response_word(self):
        device=FakeDevice();data=candidate.PictureConfigReader(device).read(1)
        self.assertEqual((device.opens,device.closed),(1,1));self.assertEqual(len(device.packets),1)
        size,family,_,number=struct.unpack_from('!4I',device.packets[0])
        self.assertEqual((size,family,number),(36,0x63000002,0x110010))
        self.assertEqual(device.packets[0][32:],struct.pack('!I',1))
        self.assertEqual((data['motion']['scope_rows'],data['motion']['scope_columns']),(64,96))

    def test_invalid_native_channels_do_not_open_connection(self):
        for channel in (0,-1,65,True,1.0,'1',None):
            device=FakeDevice()
            with self.assertRaises(ValueError):candidate.PictureConfigReader(device).read(channel)
            self.assertEqual(device.opens,0)

    def test_status_returned_length_and_version_failure_close_without_retry(self):
        for response in ((999,13,0,b''),(999,1,7,fixture()),(999,1,0,bytes(1967)),(999,1,0,bytes(1968))):
            device=FakeDevice(reply=response)
            with self.assertRaises((sd.RecordingError,candidate.PictureConfigError)):candidate.PictureConfigReader(device).read(1)
            self.assertEqual((device.opens,device.closed),(1,1))

    def test_network_and_cancellation_failures_propagate_and_close(self):
        for error in (TimeoutError('synthetic'),sd.RecordingError('synthetic-cancel')):
            device=FakeDevice(error=error)
            with self.assertRaises(type(error)):candidate.PictureConfigReader(device).read(1)
            self.assertEqual((device.opens,device.closed),(1,1))

    def test_no_SDK_load_write_method_or_actuation_command(self):
        self.assertIsNone(sd._sdk)
        self.assertEqual([n for n in candidate.PictureConfigReader.__dict__ if not n.startswith('_')],['read'])
        source=Path(candidate.__file__).read_text(encoding='utf-8')
        self.assertNotIn('0x110011',source)
        names={n.attr for n in ast.walk(ast.parse(source)) if isinstance(n,ast.Attribute)}
        self.assertFalse(names&{'write_blob','library','NET_DVR_SetDVRConfig'})

if __name__=='__main__':unittest.main()
