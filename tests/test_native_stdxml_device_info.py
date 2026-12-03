# Copyright (c) 2026 LocalCamHub contributors
# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Device-info XML fixtures only, no cameras, configuration or SDK loading."""
import unittest
from unittest.mock import patch
from localcamhub_app.cameras.hikvision import camera_native_stdxml as xml
from localcamhub_app.cameras.hikvision.camera_native import NativeError
from test_native_stdxml import frame,Device,FixtureCase

NS='http://www.hikvision.com/ver20/XMLSchema'
GOOD=(f'<DeviceInfo xmlns="{NS}" version="2.0"><model>CS-FIXTURE</model>'
      '<firmwareVersion>V5.6.10</firmwareVersion><firmwareReleasedDate>build 191023</firmwareReleasedDate>'
      '<supportBeep>false</supportBeep><supportVideoLoss>true</supportVideoLoss>'
      '<serialNumber>PRIVATE-SERIAL</serialNumber><deviceName>PRIVATE-NAME</deviceName>'
      '<macAddress>00:00:00:00:00:01</macAddress><deviceID>PRIVATE-ID</deviceID></DeviceInfo>').encode()


class DeviceInfoParser(unittest.TestCase):
    def parse(self,payload):return xml.parse_response(frame(payload),'device_info')
    def reject(self,payload):
        with self.assertRaises(NativeError) as error:self.parse(payload)
        self.assertNotIn('PRIVATE',str(error.exception))
        return error
    def test_whitelisted_dto_never_contains_identifiers(self):
        result=self.parse(GOOD)
        self.assertEqual(result,{'model':'CS-FIXTURE','firmwareVersion':'V5.6.10','firmwareReleasedDate':'build 191023','supportBeep':False,'supportVideoLoss':True})
        for marker in ('PRIVATE','serial','deviceName','macAddress','00:00:00:00:00:01','deviceID'):
            self.assertNotIn(marker,str(result))
    def test_named_get_only_and_empty_body(self):
        self.assertTrue(xml.request_tail('device_info').endswith(b'GET /ISAPI/System/deviceInfo\r\n'))
        for name in ('deviceInfo','/ISAPI/System/deviceInfo','device_info\r\nPUT /x'):
            with self.assertRaises(NativeError):xml.request_tail(name)
        with self.assertRaises(NativeError):xml.request_tail('device_info',body=b'<DeviceInfo/>')
    def test_exact_synthetic_official_sdk_device_info_tail(self):
        expected='00000000000000000000002a0000001e01000000474554202f49534150492f53797374656d2f646576696365496e666f0d0a'
        self.assertEqual(xml.request_tail('device_info').hex(),expected)
    def test_primary_documented_declaration_and_namespace_prefix(self):
        self.assertEqual(self.parse(b'<?xml version="1.0" encoding="UTF-8"?>'+GOOD)['model'],'CS-FIXTURE')
        prefixed=(f'<x:DeviceInfo xmlns:x="{NS}" version="2.0"><x:model>CS-FIXTURE</x:model><x:firmwareVersion>V5.6.10</x:firmwareVersion></x:DeviceInfo>').encode()
        self.assertTrue(self.parse(prefixed))
    def test_wrong_or_absent_namespace_root_and_version(self):
        for bad in (GOOD.replace(NS.encode(),b'urn:fake'),GOOD.replace(b'DeviceInfo',b'ResponseStatus'),GOOD.replace(b'version="2.0"',b'version="1.0"'),GOOD.replace(f'xmlns="{NS}"'.encode(),b'')):
            self.reject(bad)
    def test_response_status_never_positive_even_for_success_code(self):
        for code in ('1','4'):
            self.reject(f'<ResponseStatus xmlns="{NS}" version="2.0"><statusCode>{code}</statusCode><statusString>PRIVATE-ERROR</statusString></ResponseStatus>'.encode())
    def test_dtd_entities_comments_cdata_and_pi_forbidden(self):
        for bad in (b'<!DOCTYPE DeviceInfo [<!ENTITY x "PRIVATE">]>'+GOOD,
                    GOOD.replace(b'CS-FIXTURE',b'&x;'),GOOD.replace(b'CS-FIXTURE',b'CS&amp;X'),
                    b'<!--PRIVATE-->'+GOOD,GOOD.replace(b'CS-FIXTURE',b'<![CDATA[PRIVATE]]>'),
                    b'<?unsafe PRIVATE?>'+GOOD):self.reject(bad)
    def test_utf16_invalid_utf8_bom_and_encoding_declarations(self):
        for bad in (GOOD.decode().encode('utf-16'),b'\xff'+GOOD,b'\xef\xbb\xbf'+GOOD,b'<?xml version="1.0" encoding="UTF-16"?>'+GOOD):self.reject(bad)
    def test_duplicate_unknown_foreign_nested_attribute_and_mixed_nodes(self):
        for insert in (b'<model>PRIVATE</model>',b'<unknown>PRIVATE</unknown>',b'<model xmlns="urn:fake">PRIVATE</model>',
                       b'<deviceDescription><nested>PRIVATE</nested></deviceDescription>',
                       b'<deviceDescription secret="PRIVATE"/>',b'PRIVATE-MIXED'):
            self.reject(GOOD.replace(b'</DeviceInfo>',insert+b'</DeviceInfo>'))
    def test_missing_required_field_and_invalid_safe_values(self):
        for bad in (GOOD.replace(b'<model>CS-FIXTURE</model>',b''),GOOD.replace(b'V5.6.10',b'PRIVATE-MAC'),
                    GOOD.replace(b'CS-FIXTURE',b'x'*65),GOOD.replace(b'build 191023',b'build 199999'),GOOD.replace(b'>true<',b'>1<')):
            self.reject(bad)
    def test_nonempty_json_or_trailing_document_is_not_xml_success(self):
        for bad in (b'{"statusCode":1}',GOOD+b'<extra/>',GOOD[:-1],b'PRIVATE'+GOOD):self.reject(bad)
    def test_payload_nodes_and_text_limits(self):
        self.reject(GOOD+b' '*4096)
        self.reject(GOOD.replace(b'PRIVATE-NAME',b'x'*257))
        self.reject(GOOD.replace(b'</DeviceInfo>',b'<bootVersion/>'*33+b'</DeviceInfo>'))
    def test_service_parser_does_not_accept_device_xml(self):
        with self.assertRaises(NativeError):xml.parse_response(frame(GOOD))


class DeviceInfoTransport(FixtureCase):
    def test_one_get_bounded_projection_and_close(self):
        device=Device(frame(GOOD))
        with patch.object(xml.time,'monotonic',return_value=100):result=xml.read(device,'device_info')
        self.assertEqual(result['model'],'CS-FIXTURE');self.assertTrue(device.transport.closed)
        self.assertEqual(device.commands,[(xml.COMMAND,xml.request_tail('device_info'))])
    def test_xml_parse_failure_closes_and_error_is_sanitized(self):
        device=Device(frame(b'<PRIVATE>'))
        with self.assertRaises(NativeError) as error:xml.read(device,'device_info')
        self.assertTrue(device.transport.closed);self.assertNotIn('PRIVATE',str(error.exception))
    def test_final_check_failure_propagates_after_xml_and_closes(self):
        device=Device(frame(GOOD))
        def cancelled():raise NativeError('fixture cancellation')
        device.transport.check=cancelled
        with self.assertRaises(NativeError):xml.read(device,'device_info')
        self.assertTrue(device.transport.closed)


if __name__=='__main__':unittest.main()
