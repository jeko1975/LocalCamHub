"""Synthetic NTP and capability packets; no SDK or live devices."""
from contextlib import contextmanager
import struct
import ipaddress
import json
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from localcamhub_app.cameras.hikvision import camera_native as protocol
from localcamhub_app.cameras.hikvision import camera_native_network as network
from localcamhub_app.cameras.hikvision import camera_native_settings as settings
from localcamhub_app.cameras import sd_recordings as sd
from localcamhub_app.cameras import sd_recordings_sdk  # the DLL loader lives here; sd_recordings only re-exports it


class NetworkPreparation(unittest.TestCase):
    def test_prepares_ports_flags_addresses_and_preserves_credentials_and_unknown_bytes(self):
        raw=network_fixture()
        changes={'http_port':9444,'alarm_host_port':0,'dhcp_enabled':False,'ipv6_mode_code':1,
                 'dns_mode_code':2,'private_discovery_code':2,'onvif_discovery_code':1,
                 'interface_0_service_port':8554,'interface_1_mtu':1400,'interface_0_mask':'255.255.255.0',
                 'interface_0_ipv4':'192.0.2.40','interface_1_ipv6':'2001:db8::42',
                 'dns1_ipv4':'192.0.2.53','dns2_ipv6':'2001:db8::53','gateway_ipv4':'192.0.2.1'}
        result=network.patch_network(raw,network.revision(raw),changes)
        self.assertEqual(len(result),len(raw));self.assertEqual(result[388:],raw[388:])
        parsed=network.read_network(result,include_addresses=True)
        self.assertEqual(parsed['http_port'],9444);self.assertFalse(parsed['dhcp_enabled'])
        self.assertEqual(parsed['interfaces'][0]['service_port'],8554);self.assertEqual(parsed['interfaces'][1]['mtu'],1400)
        self.assertEqual(parsed['interfaces'][0]['address']['ipv4'],'192.0.2.40')
        self.assertEqual(parsed['interfaces'][1]['address']['ipv6'],'2001:db8::42')
        self.assertEqual(parsed['interfaces'][0]['mask']['ipv4'],'255.255.255.0')
        self.assertEqual(parsed['addresses']['dns1']['ipv4'],'192.0.2.53')
        self.assertEqual(result[4:8],ipaddress.IPv4Address('192.0.2.40').packed[::-1])

    def test_every_selected_field_patches_only_the_documented_span(self):
        raw=network_fixture()
        cases={'http_port':(9444,334,2),'alarm_host_port':(0,208,2),'dhcp_enabled':(False,210,1),
               'ipv6_mode_code':(1,211,1),'private_discovery_code':(2,212,1),'onvif_discovery_code':(1,213,1),
               'dns_mode_code':(2,214,1)}
        for slot in range(2):
            base=4+64*slot;prefix=f'interface_{slot}_'
            cases.update({prefix+'service_port':(8554,base+52,2),prefix+'mtu':(1400,base+54,2),
                prefix+'ipv4':('192.0.2.42',base,4),prefix+'ipv6':('2001:db8::42',base+4,16),
                prefix+'mask':('255.255.255.0',base+24,4)})
        for name,offset in [('dns1',220),('dns2',244),('gateway',364)]:
            cases[name+'_ipv4']=('192.0.2.53',offset,4);cases[name+'_ipv6']=('2001:db8::53',offset+4,16)
        for key,(value,offset,length) in cases.items():
            with self.subTest(field=key):
                after=network.patch_network(raw,network.revision(raw),{key:value})
                self.assertEqual(after[:offset],raw[:offset]);self.assertEqual(after[offset+length:],raw[offset+length:])
                self.assertNotEqual(after,raw)

    def test_noop_preserves_all_original_bytes(self):
        raw=network_fixture();changes={'http_port':8443,'dhcp_enabled':True,'interface_0_service_port':8000,'dns1_ipv4':'192.0.2.6'}
        self.assertEqual(network.patch_network(raw,network.revision(raw),changes),raw)

    def test_revision_conflict_and_malformed_input_never_produce_a_payload(self):
        raw=network_fixture()
        for revision in ('','x'*64,'0'*64,network.revision(raw).upper(),None):
            with self.subTest(revision=revision),self.assertRaises(sd.RecordingError):network.patch_network(raw,revision,{'http_port':9444})
        for malformed in (b'',raw[:-1],raw+b'x',b'xxxx'+raw[4:],None):
            with self.assertRaises(sd.RecordingError):network.patch_network(malformed,'0'*64,{'http_port':9444})

    def test_credentials_resolver_mac_and_unknown_fields_are_never_editable(self):
        raw=network_fixture()
        for key in ('pppoe','pppoe_enabled','pppoe_username','pppoe_password','resolver','resolver_port','mac','interface_0_mac','interface_0_type_code','unknown'):
            with self.subTest(key=key),self.assertRaises(ValueError):network.patch_network(raw,network.revision(raw),{key:'private-fixture'})

    def test_rejects_invalid_types_ranges_addresses_and_noncontiguous_mask(self):
        raw=network_fixture()
        invalid=[{},[],{'http_port':True},{'http_port':0},{'http_port':65536},{'alarm_host_port':-1},
            {'dhcp_enabled':1},{'ipv6_mode_code':3},{'dns_mode_code':True},{'private_discovery_code':-1},
            {'interface_0_mtu':575},{'interface_0_mtu':9001},{'interface_1_service_port':0},
            {'dns1_ipv4':'bad'},{'dns1_ipv4':'::1'},{'dns1_ipv4':'127.0.0.1'},{'dns1_ipv4':'224.0.0.1'},
            {'gateway_ipv4':'255.255.255.255'},{'interface_0_ipv6':'fe80::1%3'},{'dns2_ipv6':'ff02::1'},
            {'interface_0_mask':'255.0.255.0'},{'interface_1_ipv4':123}]
        for changes in invalid:
            with self.subTest(changes=changes),self.assertRaises(ValueError):network.patch_network(raw,network.revision(raw),changes)

    def test_clear_optional_addresses_and_mask_boundary_values(self):
        raw=network_fixture()
        result=network.patch_network(raw,network.revision(raw),{'dns1_ipv4':'0.0.0.0','dns1_ipv6':'::','interface_0_mask':'0.0.0.0','interface_1_mask':'255.255.255.255'})
        self.assertEqual(result[220:240],b'\0'*20);self.assertEqual(result[28:32],b'\0'*4);self.assertEqual(result[92:96],b'\xff'*4)

    def test_preparation_is_pure_and_does_not_add_network_save_api(self):
        raw=network_fixture()
        with patch.object(protocol,'Session',side_effect=AssertionError('camera access')),patch.object(sd_recordings_sdk,'library',side_effect=AssertionError('SDK access')):
            result=network.patch_network(raw,network.revision(raw),{'http_port':9444})
        self.assertEqual(len(result),492)
        self.assertFalse(hasattr(network.Network,'save_configuration'))

    def test_bytearray_input_is_never_mutated(self):
        raw=bytearray(network_fixture());original=bytes(raw)
        result=network.patch_network(raw,network.revision(raw),{'http_port':9444})
        self.assertEqual(raw,original);self.assertNotEqual(result,original)

def fixture():
    data=bytearray(80);data[:64]=b'time.example.test'.ljust(64,b'\0');struct.pack_into('!H',data,64,24)
    data[66]=1;struct.pack_into('bb',data,67,-3,-30);data[69]=0xa7;struct.pack_into('!H',data,70,123);data[72:]=bytes(range(8))
    return bytes(data)

def network_fixture():
    data=bytearray(492);struct.pack_into('!I',data,0,len(data))
    for index,offset in enumerate((4,28,68,92,180,220,244,340,364,444),1):
        data[offset:offset+4]=ipaddress.IPv4Address(f'192.0.2.{index}').packed[::-1]
        data[offset+4:offset+20]=ipaddress.IPv6Address(f'2001:db8::{index}').packed
        data[offset+20:offset+24]=b'\xa7'*4
    for slot in range(2):
        base=4+64*slot;struct.pack_into('!IHH',data,base+48,5+slot,8000+slot,1500+slot)
        data[base+56:base+62]=bytes((2,0,0,0,0,slot+1));data[base+62]=slot+1
    struct.pack_into('!H',data,208,7123);data[210:215]=bytes((1,2,1,2,1))
    data[268:332]=b'resolver.example.test'.ljust(64,b'\0');struct.pack_into('!H',data,334,8443)
    struct.pack_into('!I',data,388,1);data[392:424]=b'private-fixture-user'.ljust(32,b'\0')
    data[424:440]=b'private-key'.ljust(16,b'\0');return bytes(data)

class Device:
    def __init__(self):self.raw=fixture();self.sent=[];self.failure=None;self.ack=(1,1,0,b'');self.reads=0;self.race=False;self.normalize=False
    def command(self,command,body=b''):return struct.pack('!4I',32+len(body),0x63000000,0,command)+b'\0'*16+body
    @contextmanager
    def wire(self):
        device=self
        class Wire:
            def send(self,packet):self.packet=packet;device.sent.append(packet)
            def frame(self):
                command=struct.unpack_from('!I',self.packet,12)[0]
                if command==network.NETWORK_GET:return 0xee4,1,0,network_fixture()
                if command==network.NTP_GET:
                    device.reads+=1
                    if device.race and device.reads==2:device.raw=device.raw[:-1]+b'X'
                    return 0x87c,1,0,device.raw
                if command==network.NTP_SET:
                    device.raw=self.packet[32:]
                    if device.normalize:device.raw=network.patch_ntp(device.raw,{'interval_hours':12})
                    if device.failure:raise device.failure
                    return device.ack
                return 0x87c,1,0,b'<PTZAbility><patrolNum>8</patrolNum><sensitive>hidden</sensitive></PTZAbility>'
        yield Wire()

class Codec(unittest.TestCase):
    def test_reads_network_byte_order_signed_timezone_and_revision(self):
        raw=fixture();value=network.read_ntp(raw)
        self.assertEqual((value['interval_hours'],value['port'],value['timezone_hour'],value['timezone_minute']),(24,123,-3,-30))
        self.assertTrue(value['enabled']);self.assertEqual(len(value['revision']),64);self.assertNotIn('_raw',value)
        self.assertNotEqual(value['revision'],network.read_ntp(raw[:-1]+b'X')['revision'])
    def test_partial_patch_preserves_every_other_byte(self):
        before=fixture();after=network.patch_ntp(before,{'interval_hours':256,'port':8123})
        self.assertEqual(after[:64],before[:64]);self.assertEqual(after[66:70],before[66:70]);self.assertEqual(after[72:],before[72:])
        self.assertEqual(struct.unpack_from('!H',after,64)[0],256);self.assertEqual(struct.unpack_from('!H',after,70)[0],8123)
        renamed=network.patch_ntp(before,{'server':'a'*63});self.assertEqual(renamed[:64],b'a'*63+b'\0');self.assertEqual(renamed[64:],before[64:])
    def test_rejects_unmapped_fields_invalid_types_and_invalid_servers(self):
        invalid=[{}, {'timezone_hour':1},{'enabled':1},{'interval_hours':True},{'port':0},{'port':65536},{'interval_hours':-1},
                 {'server':'https://example.test/'},{'server':'user@example.test'},{'server':'a'*64},{'server':'bad\nname'}, {'server':'-bad.test'},{'server':'例.test'},{'server':'bad..'}]
        for changes in invalid:
            with self.subTest(changes=changes),self.assertRaises(ValueError):network.patch_ntp(fixture(),changes)
        for raw in (b'',fixture()[:-1],fixture()+b'\0'):
            with self.assertRaises(sd.RecordingError):network.read_ntp(raw)
    def test_enable_requires_complete_valid_configuration(self):
        raw=bytearray(80);raw[69]=0xa7
        with self.assertRaises(ValueError):network.patch_ntp(raw,{'enabled':True})
        configured=network.patch_ntp(raw,{'enabled':True,'server':'192.0.2.20','port':123,'interval_hours':1})
        self.assertTrue(network.read_ntp(configured)['enabled']);self.assertEqual(configured[69],0xa7)
    def test_capabilities_return_names_and_allowlisted_flags_without_values(self):
        response=b'prefix<BasicCapability><AudioTalkNum>1</AudioTalkNum><Network><Password>private-fixture</Password><Address>192.0.2.1</Address></Network><NtpSupport>True</NtpSupport></BasicCapability>\0'
        value=network.capability_summary(response,'BasicCapability')
        self.assertEqual(value['status'],'declared_not_operationally_verified');self.assertEqual(value['flags'],{'AudioTalkNum':'1','NtpSupport':'True'})
        self.assertNotIn('private-fixture',str(value));self.assertNotIn('192.0.2.1',str(value));self.assertNotIn('supported',value)
    def test_malformed_or_declared_xml_is_unverified_never_unsupported(self):
        for response in (b'',b'no xml',b'<broken',b'<!DOCTYPE x><BasicCapability/>',b'<wrong/>',b'<BasicCapability>'+b'<n/>'*4097+b'</BasicCapability>'):
            with self.subTest(length=len(response)):self.assertEqual(network.capability_summary(response,'BasicCapability')['status'],'unverified')

    def test_network_reads_two_slots_and_mixed_byte_order_without_identities(self):
        value=network.read_network(network_fixture());first,second=value['interfaces']
        self.assertEqual((first['type_code'],first['service_port'],first['mtu'],first['ethernet_port_code']),(5,8000,1500,1))
        self.assertEqual((second['type_code'],second['service_port'],second['mtu'],second['ethernet_port_code']),(6,8001,1501,2))
        self.assertEqual((value['http_port'],value['alarm_host_port']),(8443,7123));self.assertTrue(value['dhcp_enabled'])
        self.assertEqual(value['ipv6_mode'],'dhcp');self.assertTrue(value['pppoe_enabled'])
        self.assertEqual((value['private_discovery_code'],value['onvif_discovery_code'],value['dns_mode_code']),(1,2,1))
        text=json.dumps(value)
        for private in ('192.0.2.','2001:db8','02:00:00','resolver.example','private-fixture','private-key'):
            self.assertNotIn(private,text)
        self.assertEqual(value['redacted_sections'],['pppoe_credentials','addresses','mac','resolver'])
    def test_network_addresses_opt_in_still_excludes_all_credential_bytes(self):
        value=network.read_network(network_fixture(),include_addresses=True)
        self.assertEqual(value['interfaces'][1]['address'],{'ipv4':'192.0.2.3','ipv6':'2001:db8::3'})
        self.assertEqual(value['interfaces'][0]['mask'],{'ipv4':'192.0.2.2','ipv6':'2001:db8::2'})
        self.assertEqual(value['interfaces'][1]['mac'],'02:00:00:00:00:02')
        self.assertEqual(value['addresses']['gateway'],{'ipv4':'192.0.2.9','ipv6':'2001:db8::9'})
        self.assertEqual(value['addresses']['pppoe'],{'ipv4':'192.0.2.10','ipv6':'2001:db8::10'})
        self.assertEqual(value['resolver'],'resolver.example.test');self.assertEqual(value['redacted_sections'],['pppoe_credentials'])
        for private in ('private-fixture','private-key','password','username','_raw'):self.assertNotIn(private,json.dumps(value))
    def test_network_unknown_enums_and_empty_slots_do_not_assert_hardware(self):
        raw=bytearray(492);struct.pack_into('!I',raw,0,len(raw));raw[210:212]=bytes((255,99));struct.pack_into('!I',raw,388,99)
        value=network.read_network(raw)
        self.assertIsNone(value['dhcp_enabled']);self.assertIsNone(value['pppoe_enabled']);self.assertEqual(value['ipv6_mode'],'unknown')
        self.assertEqual(value['dhcp_code'],255);self.assertEqual(value['interfaces'][0]['ethernet_port_code'],0)
        self.assertNotIn('present',value['interfaces'][0]);self.assertNotIn('active',value['interfaces'][0])
    def test_network_invalid_sizes_and_privacy_types_fail_closed(self):
        for raw in (b'',network_fixture()[:-1],network_fixture()+b'\0',bytes(492)):
            with self.assertRaises(sd.RecordingError):network.read_network(raw)
        for choice in (1,None,'yes',[],{}):
            with self.assertRaises(ValueError):network.read_network(network_fixture(),include_addresses=choice)
    def test_network_reserved_and_credential_mutation_does_not_change_summary(self):
        raw=bytearray(network_fixture());before=network.read_network(raw)
        for start,end in ((24,28),(48,52),(67,68),(88,92),(112,116),(131,132),(132,180),(204,208),(215,220),(240,244),(264,268),(332,334),(336,340),(360,364),(384,388),(392,444),(464,492)):
            raw[start:end]=b'\xb7'*(end-start)
        self.assertEqual(network.read_network(raw),before)
    def test_network_resolver_is_never_an_arbitrary_url_or_control_string(self):
        for content in (b'https://example.test/',b'user:secret@example.test',b'bad\nname',b'\xff'):
            raw=bytearray(network_fixture());raw[268:332]=content.ljust(64,b'\0')
            self.assertIsNone(network.read_network(raw,include_addresses=True)['resolver'])

class Transport(unittest.TestCase):
    def test_capability_status_is_unverified_and_other_errors_are_not_hidden(self):
        device=Device();candidate=network.Network(device)
        @contextmanager
        def wire():yield SimpleNamespace(send=lambda packet:None,frame=lambda:(0xeb,1000,0,b''))
        with patch.object(device,'wire',side_effect=wire):
            self.assertEqual(candidate.capabilities('analytics')['status'],'unverified')
            with self.assertRaises(sd.RecordingError):candidate.ntp()
        @contextmanager
        def busy():yield SimpleNamespace(send=lambda packet:None,frame=lambda:(0xeb,7,0,b''))
        with patch.object(device,'wire',side_effect=busy),self.assertRaises(sd.RecordingError):candidate.capabilities('analytics')
    def test_roundtrip_no_sdk_and_settings_candidate_only(self):
        device=Device();candidate=settings.Settings(device).network()
        with patch.object(sd_recordings_sdk,'library',side_effect=AssertionError('SDK must not load')):
            current=candidate.ntp();result=candidate.save_ntp(current['revision'],{'interval_hours':48})
        self.assertTrue(result['verified']);self.assertEqual(result['settings']['interval_hours'],48)
        writes=[packet for packet in device.sent if struct.unpack_from('!I',packet,12)[0]==network.NTP_SET]
        self.assertEqual(len(writes),1);self.assertEqual(struct.unpack_from('!I',writes[0],4)[0],0x63000000)
        self.assertEqual(device.raw[67:70],fixture()[67:70]);self.assertEqual(device.raw[72:],fixture()[72:])
    def test_conflicts_including_reserved_bytes_block_the_write(self):
        for stale,race in ((True,False),(False,True)):
            device=Device();device.race=race;candidate=network.Network(device)
            expected='bad' if stale else network.read_ntp(device.raw)['revision']
            with self.assertRaises(sd.RecordingError):candidate.save_ntp(expected,{'interval_hours':48})
            self.assertFalse(any(struct.unpack_from('!I',p,12)[0]==network.NTP_SET for p in device.sent))
    def test_uncertain_writes_are_single_attempt_and_not_retryable(self):
        for failure,ack in ((protocol.NativeNetworkError('timeout'),(1,1,0,b'')),(None,(2,1,0,b'')),(None,(1,0,0,b'')),(None,(1,1,0,b'extra'))):
            device=Device();device.failure=failure;device.ack=ack;candidate=network.Network(device)
            with self.assertRaises(sd.RecordingError) as raised:candidate.save_ntp(network.revision(device.raw),{'interval_hours':48})
            self.assertNotIsInstance(raised.exception,sd.RetryableRecordingError)
            self.assertEqual(sum(struct.unpack_from('!I',p,12)[0]==network.NTP_SET for p in device.sent),1)
    def test_noop_is_read_only_and_normalized_values_are_reported(self):
        device=Device();candidate=network.Network(device);current=candidate.ntp()
        self.assertTrue(candidate.save_ntp(current['revision'],{'interval_hours':24})['verified'])
        self.assertFalse(any(struct.unpack_from('!I',p,12)[0]==network.NTP_SET for p in device.sent))
        device.normalize=True;result=candidate.save_ntp(current['revision'],{'interval_hours':48})
        self.assertFalse(result['verified']);self.assertEqual(result['settings']['interval_hours'],12)
    def test_capability_requests_are_allowlisted_and_channel_bound(self):
        device=Device();candidate=network.Network(device)
        self.assertEqual(candidate.capabilities('ptz',2)['flags'],{'patrolNum':'8'})
        self.assertIn(b'<channelNO>2</channelNO>',device.sent[-1]);self.assertEqual(struct.unpack_from('!I',device.sent[-1],32)[0],17)
        self.assertEqual(struct.unpack_from('!I',device.sent[-1],4)[0],0x63000002)
        for kind,channel in (('unknown',1),('ptz',True),('ptz',0),('ptz',65)):
            with self.assertRaises(ValueError):candidate.capabilities(kind,channel)
        with patch.object(candidate,'_read',side_effect=protocol.NativeNetworkError('timeout')):
            with self.assertRaises(protocol.NativeNetworkError):candidate.capabilities('ptz',1)

    def test_network_get_is_candidate_only_family_and_privacy_validates_before_send(self):
        device=Device();candidate=settings.Settings(device).network()
        for choice in (1,None,'yes'):
            with self.assertRaises(ValueError):candidate.configuration(include_addresses=choice)
        self.assertEqual(device.sent,[])
        with patch.object(sd_recordings_sdk,'library',side_effect=AssertionError('SDK must not load')):
            value=candidate.configuration()
        self.assertEqual(len(device.sent),1);packet=device.sent[0]
        self.assertEqual(len(packet),32);self.assertEqual(struct.unpack_from('!I',packet,4)[0],0x63000001)
        self.assertEqual(struct.unpack_from('!I',packet,12)[0],network.NETWORK_GET)
        self.assertEqual(value['http_port'],8443);self.assertFalse(hasattr(candidate,'save_configuration'))
    def test_network_get_rejection_and_network_errors_are_not_hidden_or_retried(self):
        device=Device();candidate=network.Network(device)
        for status in (0,7,17,23,1000):
            @contextmanager
            def wire():yield SimpleNamespace(send=lambda packet:device.sent.append(packet),frame=lambda:(0xee4,status,0,b''))
            with patch.object(device,'wire',side_effect=wire),self.assertRaises(sd.RecordingError):candidate.configuration()
        self.assertEqual(len(device.sent),5)
        with patch.object(candidate,'_read',side_effect=protocol.NativeNetworkError('timeout')) as read:
            with self.assertRaises(protocol.NativeNetworkError):candidate.configuration()
        self.assertEqual(read.call_count,1)

if __name__=='__main__':unittest.main()
