"""Synthetic Wi-Fi reads. No LAN, SDK, reconnect, secrets or AP changes."""
from contextlib import contextmanager
import json
import struct
import unittest
from unittest.mock import patch
from localcamhub_app.cameras.hikvision import camera_native as protocol
from localcamhub_app.cameras.hikvision import camera_native_diagnostics as diagnostics
from localcamhub_app.cameras.hikvision import camera_native_wifi as wifi
from localcamhub_app.cameras import sd_recordings as sd
from localcamhub_app.cameras import sd_recordings_sdk  # the DLL loader lives here; sd_recordings only re-exports it

def scan_reply():
    raw=bytearray(1048);struct.pack_into('!2I',raw,0,1048,3)
    for index,name,signal,channel in ((0,b'Test-network',40,1),(1,b'Test-network',80,6),(2,b'Other-network',60,11)):
        base=8+index*52;raw[base:base+32]=name.ljust(32,b'\0');struct.pack_into('!5I',raw,base+32,0,4,channel,signal,7200)
    return bytes(raw)

def profile_reply():
    raw=bytearray(236);struct.pack_into('!I',raw,0,236);raw[48:80]=b'Test-network'.ljust(32,b'\0')
    struct.pack_into('!2I',raw,80,0,4);raw[88:236]=b'private-key-fixture'.ljust(148,b'X')
    return bytes(raw)

def status_reply():
    raw=bytearray(256);struct.pack_into('<I',raw,0,1);raw[4]=2;struct.pack_into('!I',raw,8,0x12345678);return bytes(raw)

class Device:
    def __init__(self):self.sent=[];self.status=1;self.failure=None
    def command(self,command,body=b''):return protocol.Session.packet(0x63000000,command,b'\0'*16+body)
    @contextmanager
    def wire(self):
        device=self
        class Wire:
            def send(self,packet):self.packet=packet;device.sent.append(packet)
            def frame(self):
                if device.failure:raise device.failure
                command=struct.unpack_from('!I',self.packet,12)[0]
                return 0x28f,device.status,0,{0x20140:scan_reply(),0x20141:profile_reply(),0x20145:status_reply()}[command]
        yield Wire()

class Codec(unittest.TestCase):
    def test_duplicate_names_remain_distinct_scan_rows_and_signal_unit_is_percent(self):
        value=wifi.survey(scan_reply());rows=value['networks']
        self.assertEqual(len(rows),3);self.assertEqual(value['duplicate_ssid_groups'],[2]);self.assertEqual(value['signal_unit'],'percent')
        self.assertEqual(rows[0]['ssid_id'],rows[1]['ssid_id']);self.assertNotEqual(rows[0]['channel'],rows[1]['channel'])
        self.assertEqual([r['signal_percent'] for r in rows],[40,80,60]);self.assertEqual(rows[0]['speed_mbps'],72)
        self.assertFalse(value['bssid_available']);self.assertFalse(value['ap_selection_verified'])
    def test_decoding_display_names_never_merges_distinct_binary_ssids(self):
        raw=bytearray(scan_reply());raw[8:40]=b'\xff'.ljust(32,b'\0');raw[60:92]=b'\xfe'.ljust(32,b'\0')
        rows=wifi.survey(raw)['networks'];self.assertEqual(rows[0]['ssid'],rows[1]['ssid']);self.assertNotEqual(rows[0]['ssid_id'],rows[1]['ssid_id'])
    def test_profile_returns_no_key_or_interface_addresses(self):
        value=wifi.profile(profile_reply());text=json.dumps(value)
        self.assertEqual(value['ssid'],'Test-network');self.assertTrue(value['enabled']);self.assertEqual(value['security_code'],4)
        for word in ('private-key-fixture','password','username','MAC','gateway','raw'):self.assertNotIn(word,text)
        raw=bytearray(profile_reply());raw[18]=7;self.assertIsNone(wifi.profile(raw)['enabled'])
    def test_status_uses_verified_mixed_endianness_and_retains_unknown_codes(self):
        value=wifi.connection_status(status_reply());self.assertEqual(value['state'],'disconnected');self.assertEqual(value['error_code'],0x12345678)
        self.assertTrue(value['error_valid']);raw=bytearray(status_reply());raw[4]=9
        self.assertEqual(wifi.connection_status(raw)['state'],'unknown');self.assertFalse(wifi.connection_status(raw)['error_valid'])
    def test_malformed_sizes_count_signal_or_format_are_not_successes(self):
        for function,raw in ((wifi.survey,scan_reply()),(wifi.profile,profile_reply()),(wifi.connection_status,status_reply())):
            for changed in (b'',raw[:-1],raw+b'\0'):
                with self.assertRaises(sd.RecordingError):function(changed)
            changed=bytearray(raw);changed[:4]=b'\xff'*4
            with self.assertRaises(sd.RecordingError):function(changed)
        for offset,value in ((4,21),(52,101)):
            changed=bytearray(scan_reply());struct.pack_into('!I',changed,offset,value)
            with self.assertRaises(sd.RecordingError):wifi.survey(changed)

class Transport(unittest.TestCase):
    def test_only_gets_use_their_reference_families_and_no_sdk_loads(self):
        device=Device();candidate=diagnostics.Diagnostics(device).wifi()
        with patch.object(sd_recordings_sdk,'library',side_effect=AssertionError('SDK must not load')):candidate.scan();candidate.profile();candidate.status()
        self.assertEqual([(struct.unpack_from('!I',p,12)[0],struct.unpack_from('!I',p,4)[0]) for p in device.sent],[(0x20140,0x63000000),(0x20141,0x63000001),(0x20145,0x63000002)])
        self.assertEqual(device.sent[-1][32:],b'\xff'*4)
        for method in ('reconnect','write','roam','set_profile'):self.assertFalse(hasattr(candidate,method))
    def test_unknown_kind_rejected_before_transport(self):
        device=Device();candidate=wifi.Wifi(device)
        for kind in ('set','reconnect',0x20142):
            with self.assertRaises(ValueError):candidate._read(kind)
        self.assertEqual(device.sent,[])
    def test_failures_never_become_empty_scan_or_unsupported_and_are_not_retried(self):
        for status in (0,7,13,17,23):
            device=Device();device.status=status
            with self.assertRaises(sd.RecordingError):wifi.Wifi(device).scan()
            self.assertEqual(len(device.sent),1)
        device=Device();device.failure=protocol.NativeNetworkError('timeout')
        with self.assertRaises(protocol.NativeNetworkError):wifi.Wifi(device).scan()
        self.assertEqual(len(device.sent),1)

if __name__=='__main__':unittest.main()
