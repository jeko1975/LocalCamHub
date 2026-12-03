"""Synthetic diagnostics only: never contact a camera or load vendor DLLs."""
from contextlib import contextmanager
import json
import ipaddress
import struct
import unittest
from unittest.mock import patch
from localcamhub_app.cameras.hikvision import camera_native as protocol
from localcamhub_app.cameras.hikvision import camera_native_diagnostics as diagnostics
from localcamhub_app.cameras.hikvision import camera_native_settings as settings
from localcamhub_app.cameras import sd_recordings as sd
from localcamhub_app.cameras import sd_recordings_sdk  # the DLL loader lives here; sd_recordings only re-exports it

def device_reply():
    raw=bytearray(180);struct.pack_into('!I',raw,0,180)
    raw[4:36]=b'private-device-label'.ljust(32,b'\0')
    raw[44:92]=b'private-serial'.ljust(48,b'\0')
    struct.pack_into('!6I',raw,92,0x05050001,0x0011090e,0x01020304,0,7,0x01000000)
    raw[122]=2;raw[124]=1;raw[125]=1;raw[131]=2;raw[170]=1
    struct.pack_into('!H',raw,138,0x1234);struct.pack_into('!H',raw,172,151)
    raw[140:164]=b'Test-camera'.ljust(24,b'\0');return bytes(raw)

def disk_reply():
    raw=bytearray(4760);struct.pack_into('!2I',raw,0,len(raw),2)
    for slot,number in enumerate((0,5)):
        base=8+144*slot;struct.pack_into('!4I',raw,base,number,65536,32768,0 if slot==0 else 4)
        raw[base+16]=2;raw[base+17]=5;raw[base+24]=1
        struct.pack_into('!I',raw,base+20,3);struct.pack_into('!3I',raw,base+28,7,1024,512)
        raw[base+40:base+144]=b'\xa7'*104
    return bytes(raw)

def state_reply():
    raw=bytearray(11704);struct.pack_into('!4I',raw,0,1,65536,32768,4)
    raw[400:]=b'\xa7'*(len(raw)-400);return bytes(raw)

def detailed_state_reply(links=6):
    stride=28+24*links;raw=bytearray(400+64*stride+296)
    struct.pack_into('!4I',raw,0,2,65536,32768,0)
    for slot in range(64):struct.pack_into('!I',raw,400+slot*stride+stride-4,0xffffffff)
    raw[400:403]=bytes((1,1,0));struct.pack_into('!2I',raw,404,123456,links)
    for slot in range(links):
        base=412+24*slot
        raw[base:base+4]=ipaddress.IPv4Address(f'192.0.2.{10+slot}').packed[::-1]
        raw[base+4:base+20]=ipaddress.IPv6Address(f'2001:db8::{slot+1}').packed
        raw[base+20:base+24]=b'\xa7'*4
    end=412+24*links;struct.pack_into('!I',raw,end,3);raw[end+4]=1
    struct.pack_into('!2I',raw,end+8,654321,1)
    tail=400+64*stride;raw[tail+2]=1;raw[tail+160+3]=1
    struct.pack_into('!I',raw,tail+256,1);raw[tail+260:tail+262]=b'\x01\xff';raw[tail+262:]=b'\xa7'*34
    return bytes(raw)

class Device:
    def __init__(self):self.sent=[];self.status=1;self.failure=None;self.reply=None
    def command(self,command,tail=b''):return protocol.Session.packet(0x63000000,command,b'\0'*16+tail)
    @contextmanager
    def wire(self):
        device=self
        class Wire:
            def send(self,packet):self.packet=packet;device.sent.append(packet)
            def frame(self):
                if device.failure:raise device.failure
                command=struct.unpack_from('!I',self.packet,12)[0]
                value=device.reply if device.reply is not None else {diagnostics.DEVICE_GET:device_reply(),diagnostics.DISKS_GET:disk_reply(),diagnostics.WORK_STATE_GET:state_reply()}[command]
                return 0x28f,device.status,0,value
        yield Wire()

class Codec(unittest.TestCase):
    def test_device_maps_numeric_fields_and_redacts_identity(self):
        value=diagnostics.device_info(device_reply())
        self.assertEqual(value['model'],'Test-camera');self.assertEqual(value['firmware_version_code'],0x05050001)
        self.assertEqual(value['firmware_build_code'],0x0011090e);self.assertEqual(value['ip_channel_count'],258)
        self.assertEqual(value['device_type_wire_code'],0x1234);self.assertEqual(value['device_class_wire_code'],151)
        self.assertNotIn('dsp_build',value['sdk_normalizations_unmapped'])
        self.assertNotIn('private-',json.dumps(value));self.assertNotIn('serial',str(value))
    def test_catalog_maps_distinct_status_enum_and_preserves_disk_numbers(self):
        value=diagnostics.disk_info(disk_reply());self.assertEqual(value['reported_count'],2)
        first,second=value['disks'];self.assertEqual(second['number'],5);self.assertEqual(second['state'],'unmatched')
        self.assertEqual(first['capacity_mb'],65536);self.assertEqual(first['free_mb'],32768)
        self.assertEqual(first['storage_type_flags'],7);self.assertEqual(first['picture_free_mb'],512)
        self.assertEqual(first['type_code'],5);self.assertEqual(first['group'],3)
    def test_work_state_decodes_only_verified_prefix(self):
        value=diagnostics.work_state(state_reply());self.assertEqual(value['device_state'],'high_cpu')
        self.assertEqual(value['disk_slots'][0]['state'],'unformatted');self.assertEqual(value['disk_slots'][0]['free_mb'],32768)
        self.assertEqual(value['disk_slots'][1]['state'],'unverified_slot');self.assertEqual(len(value['disk_slots']),33)
        self.assertIn('client_addresses',value['redacted_sections']);self.assertEqual(value['unmapped_sections'],['reserved_bytes']);self.assertNotIn('raw',value)
    def test_unmapped_enums_are_unknown_never_silently_healthy(self):
        raw=bytearray(disk_reply());struct.pack_into('!I',raw,20,900)
        value=diagnostics.disk_info(raw)['disks'][0];self.assertEqual((value['state'],value['state_code']),('unknown',900))
        raw=bytearray(state_reply());struct.pack_into('!I',raw,0,900);struct.pack_into('!I',raw,12,900)
        value=diagnostics.work_state(raw);self.assertEqual(value['device_state'],'unknown');self.assertEqual(value['disk_slots'][0]['state'],'unknown')
    def test_lengths_and_declared_sizes_fail_closed(self):
        for function,original in ((diagnostics.device_info,device_reply()),(diagnostics.disk_info,disk_reply()),(diagnostics.work_state,state_reply())):
            for raw in (b'',original[:-1],original+b'\0'):
                with self.subTest(function=function.__name__,size=len(raw)),self.assertRaises(sd.RecordingError):function(raw)
        for function,raw in ((diagnostics.device_info,bytearray(device_reply())),(diagnostics.disk_info,bytearray(disk_reply()))):
            struct.pack_into('!I',raw,0,1)
            with self.assertRaises(sd.RecordingError):function(raw)
    def test_disk_count_bounds_and_duplicate_or_invalid_numbers(self):
        for offset,value in ((4,34),(152,0),(8,33)):
            raw=bytearray(disk_reply());struct.pack_into('!I',raw,offset,value)
            with self.assertRaises(sd.RecordingError):diagnostics.disk_info(raw)
        raw=bytearray(disk_reply());struct.pack_into('!I',raw,4,0);self.assertEqual(diagnostics.disk_info(raw)['disks'],[])
    def test_model_control_characters_cannot_enter_outputs(self):
        for byte in (1,10,127,255):
            raw=bytearray(device_reply());raw[140]=byte
            with self.assertRaises(sd.RecordingError):diagnostics.device_info(raw)
    def test_both_layouts_decode_channel_flags_and_tail_without_offset_drift(self):
        for links in (6,8):
            with self.subTest(links=links):
                value=diagnostics.work_state(detailed_state_reply(links));channel=value['channels'][0]
                self.assertEqual(len(value['channels']),64);self.assertEqual(value['client_slots_per_channel'],links)
                self.assertTrue(channel['recording']);self.assertTrue(channel['signal_lost']);self.assertFalse(channel['hardware_error'])
                self.assertEqual((channel['bitrate'],channel['client_count'],channel['ip_link_count']),(123456,links,3))
                self.assertEqual((channel['all_clients_bitrate'],channel['channel_number_code']),(654321,1))
                self.assertTrue(channel['channel_number_valid']);self.assertFalse(value['channels'][1]['channel_number_valid'])
                self.assertEqual(value['alarm_inputs'][2],1);self.assertEqual(value['alarm_outputs'][3],1)
                self.assertEqual(value['local_display_code'],1);self.assertEqual(value['audio_channel_codes'],[255,1])
    def test_addresses_are_redacted_by_default_and_eight_slots_are_never_truncated(self):
        for links in (6,8):
            raw=detailed_state_reply(links);masked=diagnostics.work_state(raw)
            self.assertFalse(any('client_addresses' in row for row in masked['channels']))
            self.assertNotIn('192.0.2.',json.dumps(masked));self.assertNotIn('2001:db8',json.dumps(masked))
            value=diagnostics.work_state(raw,include_client_addresses=True);addresses=value['channels'][0]['client_addresses']
            self.assertEqual(len(addresses),links);self.assertEqual(addresses[-1],{'ipv4':f'192.0.2.{9+links}','ipv6':f'2001:db8::{links}'})
            self.assertEqual(value['redacted_sections'],[]);self.assertEqual(value['channels'][1]['client_addresses'][0],{'ipv4':None,'ipv6':None})
    def test_channel_unknown_flags_remain_unknown_and_zero_ids_are_not_validated(self):
        raw=bytearray(detailed_state_reply());raw[400:403]=bytes((9,9,9));struct.pack_into('!I',raw,568,0)
        row=diagnostics.work_state(raw)['channels'][0]
        self.assertIsNone(row['recording']);self.assertIsNone(row['signal_lost']);self.assertIsNone(row['hardware_error'])
        self.assertEqual(row['recording_code'],9);self.assertFalse(row['channel_number_valid'])
    def test_unknown_layout_and_non_boolean_privacy_choices_fail_closed(self):
        for size in (11680,11703,11705,14775,14777,20000):
            with self.assertRaises(sd.RecordingError):diagnostics.work_state(bytes(size))
        for value in (1,None,'yes',[],{}):
            with self.assertRaises(ValueError):diagnostics.work_state(detailed_state_reply(),include_client_addresses=value)
    def test_firmware_dates_are_validated_and_raw_codes_preserved(self):
        raw=bytearray(device_reply());struct.pack_into('!I',raw,104,0x00190b1a)
        value=diagnostics.device_info(raw)
        self.assertEqual(value['firmware_version'],'5.5.1');self.assertEqual(value['firmware_build_date'],'2017-09-14')
        self.assertEqual(value['dsp_build_date'],'2025-11-26');self.assertEqual(value['dsp_build_code'],(2025<<16)+0x0b1a)
        self.assertEqual(value['dsp_build_wire_code'],0x00190b1a)
        self.assertEqual(diagnostics.version_text(0x00020006),'2.6');self.assertIsNone(diagnostics.version_text(0))
        for code in (0,0x0019021e,0x00640101,0x07e90101):
            self.assertIsNone(diagnostics.build_date(code))
        for code in (0,0x0019021e):
            struct.pack_into('!I',raw,104,code);self.assertIsNone(diagnostics.device_info(raw)['dsp_build_code'])

class Transport(unittest.TestCase):
    def test_three_reads_are_get_only_without_sdk(self):
        device=Device();candidate=settings.Settings(device).diagnostics()
        with patch.object(sd_recordings_sdk,'library',side_effect=AssertionError('SDK must not load')):
            candidate.device_info();candidate.disks();candidate.work_state()
        self.assertEqual([struct.unpack_from('!I',packet,12)[0] for packet in device.sent],[diagnostics.DEVICE_GET,diagnostics.DISKS_GET,diagnostics.WORK_STATE_GET])
        self.assertTrue(all(len(packet)==32 and struct.unpack_from('!I',packet,4)[0]==0x63000000 for packet in device.sent))
        self.assertFalse(hasattr(candidate,'write'));self.assertFalse(hasattr(candidate,'format'))
    def test_arbitrary_and_motor_commands_rejected_before_any_send(self):
        device=Device();candidate=diagnostics.Diagnostics(device)
        for command in (0x30200,0x30203,0x30291,0x20113,0x111051,0,0x20000):
            with self.assertRaises(ValueError):candidate._read(command)
        self.assertEqual(device.sent,[])
    def test_device_rejections_are_errors_not_empty_success_or_unsupported(self):
        for status in (0,7,17,23,1000):
            device=Device();device.status=status
            with self.assertRaises(sd.RecordingError):diagnostics.Diagnostics(device).disks()
            self.assertEqual(len(device.sent),1)
    def test_network_and_cancellation_failures_propagate_without_retry(self):
        for error in (protocol.NativeNetworkError('timeout'),protocol.NativeError('cancelled')):
            device=Device();device.failure=error
            with self.assertRaises(type(error)):diagnostics.Diagnostics(device).work_state()
            self.assertEqual(len(device.sent),1)
    def test_truncated_success_is_still_rejected(self):
        device=Device();device.reply=b'\0'*400
        with self.assertRaises(sd.RecordingError):diagnostics.Diagnostics(device).work_state()
    def test_extended_layout_is_read_once_and_privacy_choice_is_validated_before_network(self):
        device=Device();device.reply=detailed_state_reply(8);candidate=diagnostics.Diagnostics(device)
        for value in ('yes',1,None):
            with self.assertRaises(ValueError):candidate.work_state(include_client_addresses=value)
        self.assertEqual(device.sent,[])
        self.assertEqual(candidate.work_state()['client_slots_per_channel'],8);self.assertEqual(len(device.sent),1)
        self.assertEqual(len(candidate.work_state(include_client_addresses=True)['channels'][0]['client_addresses']),8)

if __name__=='__main__':unittest.main()
