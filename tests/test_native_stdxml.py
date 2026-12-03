# Copyright (c) 2026 LocalCamHub contributors
# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Private STDXML fixtures; no physical camera, server or proprietary library."""
from contextlib import contextmanager
import json
import struct
import unittest
from unittest.mock import patch
from localcamhub_app.cameras.hikvision import camera_native_stdxml as xml
from localcamhub_app.cameras.hikvision.camera_native import NativeError, NativeNetworkError, Wire as RealWire

GOOD = b'{"servicesSwitch":{"hiksdk":1,"web":0,"rtsp":1}}'


def frame(payload=GOOD, *, prefix=None, status=1, returned=0, opaque=1):
    if prefix is None:prefix=struct.pack('<3I',12+len(payload),0,1)
    body = prefix + payload
    return struct.pack('!4I', 16 + len(body), opaque, status, returned) + body


class Wire:
    def __init__(self, response):
        self.response = response; self.offset = 0; self.sent = []; self.reads = []
        self.deadline = 9999; self.closed = False; self.failure = None
    def send(self, packet):
        if self.failure: raise self.failure
        self.sent.append(packet)
    def read(self, size):
        self.reads.append(size)
        data = self.response[self.offset:self.offset+size]; self.offset += len(data)
        return data
    def check(self): pass
    def close(self): self.closed=True


class Device:
    instances={}
    def __init__(self, response):
        self.transport = Wire(response); self.opened = 0; self.commands = []
        self.deadline = 30000;self.stop=None;self.host='fixture-'+str(id(self))
        self.instances[self.host]=self
    @contextmanager
    def wire(self, idle):
        self.opened += 1; self.idle = idle
        try: yield self.transport
        finally: self.transport.closed = True
    def command(self, number, tail):
        self.commands.append((number, tail)); return b'synthetic-command:' + tail


class FixtureCase(unittest.TestCase):
    def setUp(self):
        def factory(host,deadline,stop,idle):
            device=Device.instances[host];device.opened+=1;device.idle=idle
            device.constructor_deadline=deadline
            device.transport.deadline=min(device.transport.deadline,deadline)
            device.transport.idle=idle
            return device.transport
        patcher=patch.object(xml,'Wire',side_effect=factory);patcher.start();self.addCleanup(patcher.stop)
        self.addCleanup(Device.instances.clear)


class SerializerTests(unittest.TestCase):
    def test_exact_official_sdk_synthetic_tail(self):
        # Captured after fake RSA login, never a real-device/authentication trace.
        expected = '0000000000000000000000440000003801000000474554202f49534150492f455a56495a2f4950432f53797374656d2f73657276696365735377697463683f666f726d61743d6a736f6e0d0a'
        self.assertEqual(xml.request_tail().hex(), expected)
        self.assertEqual(xml.COMMAND, 0x117000)
    def test_only_named_get_with_empty_bytes_body(self):
        for operation in ('GET /ISAPI/System/deviceInfo', 'PUT', '', 'services\r\nPUT x', None, True, b'services'):
            with self.subTest(operation=operation), self.assertRaises(NativeError): xml.request_tail(operation)
        for body in (b'{}', '{}', None, bytearray(), False):
            with self.subTest(body=body), self.assertRaises(NativeError): xml.request_tail(body=body)


class ParserTests(unittest.TestCase):
    def test_synthetic_sdk_supported_profile(self):
        self.assertEqual(xml.parse_response(frame()), {'hiksdk':True,'web':False,'rtsp':True})
    def test_zero_prefix_requires_explicit_synthetic_parser_option(self):
        zero=frame(prefix=b'\0'*12)
        with self.assertRaises(NativeError):xml.parse_response(zero)
        self.assertTrue(xml.parse_response(zero,synthetic_zero=True)['rtsp'])
        with self.assertRaises(NativeError):xml.parse_response(frame(),synthetic_zero=True)
        with self.assertRaises(NativeError):xml.parse_response(zero,synthetic_zero=1)
    def test_little_endian_profile_tracks_exact_variable_payload_length(self):
        for padding in (b'',b' ',b' '*100,b' '*(xml.MAX_JSON_BYTES-len(GOOD))):
            payload=padding+GOOD
            self.assertTrue(xml.parse_response(frame(payload))['rtsp'])
    def test_length_reserved_format_and_wrong_endian_are_rejected(self):
        length=12+len(GOOD)
        for prefix in (struct.pack('<3I',length-1,0,1),struct.pack('<3I',length+1,0,1),
                       struct.pack('<3I',length,1,1),struct.pack('<3I',length,0,0),
                       struct.pack('<3I',length,0,2),struct.pack('!3I',length,0,1)):
            with self.subTest(prefix=prefix),self.assertRaises(NativeError):xml.parse_response(frame(prefix=prefix))
    def test_optional_declared_success_and_upnp(self):
        body = b'{"statusCode":1,"statusString":"OK","subStatusCode":"ok","servicesSwitch":{"hiksdk":1,"web":0,"rtsp":1,"upnp":0}}'
        self.assertEqual(xml.parse_response(frame(body))['upnp'], False)
    def test_nonempty_isapi_error_is_not_success_even_when_sdk_returned_true(self):
        for body in (b'{"statusCode":4,"statusString":"Invalid Operation"}',
                     b'{"statusCode":4,"servicesSwitch":{"hiksdk":1,"web":0,"rtsp":1}}',
                     b'{"statusCode":true,"servicesSwitch":{"hiksdk":1,"web":0,"rtsp":1}}'):
            with self.subTest(body=body), self.assertRaises(NativeError): xml.parse_response(frame(body))
    def test_transport_error_and_returned_word_rejected_before_body(self):
        for status, returned in ((18,0),(0,0),(2,0),(1,1),(1,0xffffffff)):
            with self.subTest(status=status,returned=returned), self.assertRaises(NativeError):
                xml.parse_response(frame(status=status,returned=returned))
    def test_second_header_word_not_a_fixed_family_or_unverified_checksum(self):
        for word in (0,1,677,0x63000000,0xffffffff):
            self.assertEqual(xml.parse_response(frame(opaque=word))['rtsp'], True)
    def test_fixed_offset_no_marker_scanning_or_unknown_prefix(self):
        for prefix in (b'', b'\0'*24, b'garbage-text', b'\0'*11+b'\1'):
            with self.subTest(prefix=prefix), self.assertRaises(NativeError): xml.parse_response(frame(prefix=prefix))
        for payload in (b'garbage'+GOOD,b'\0'+GOOD,GOOD+b'\0',GOOD+b'junk',b'\xef\xbb\xbf'+GOOD):
            with self.subTest(payload=payload), self.assertRaises(NativeError): xml.parse_response(frame(payload))
    def test_exact_size_short_trailing_and_max_bounds(self):
        valid = frame()
        for invalid in (b'',valid[:15],valid[:-1],valid+b'x',frame(b'x'*(xml.MAX_JSON_BYTES+1))):
            with self.subTest(length=len(invalid)), self.assertRaises(NativeError): xml.parse_response(invalid)
    def test_positive_schema_required_not_merely_json(self):
        for body in (b'{}',b'[]',b'null',b'1',b'"OK"',b'{"servicesSwitch":[]}',
                     b'{"servicesSwitch":{"hiksdk":1,"web":0}}',
                     b'{"servicesSwitch":{"hiksdk":1,"web":0,"rtsp":1,"unknown":1}}',
                     b'{"servicesSwitch":{"hiksdk":1,"web":0,"rtsp":1},"secret":"do-not-return"}'):
            with self.subTest(body=body), self.assertRaises(NativeError): xml.parse_response(frame(body))
    def test_switches_strict_integer_binary_not_bool_string_number(self):
        for value in (True,False,'1',None,2,-1,1.0,[],{}):
            body = json.dumps({'servicesSwitch':{'hiksdk':value,'web':0,'rtsp':1}}).encode()
            with self.subTest(value=value), self.assertRaises(NativeError): xml.parse_response(frame(body))
    def test_duplicate_keys_nonfinite_invalid_utf8_and_nesting_rejected(self):
        for body in (b'{"servicesSwitch":{"hiksdk":1,"web":0,"rtsp":1,"rtsp":0}}',
                     b'{"servicesSwitch":{"hiksdk":NaN,"web":0,"rtsp":1}}', b'\xff',
                     b'['*1500+b'0'+b']'*1500):
            with self.subTest(length=len(body)), self.assertRaises(NativeError): xml.parse_response(frame(body))
    def test_arbitrary_device_body_not_exposed_in_exception(self):
        secret = b'NEVER-LOG-FIXTURE'
        with self.assertRaises(NativeError) as error: xml.parse_response(frame(secret))
        self.assertNotIn(secret.decode(), str(error.exception))


class TransportTests(FixtureCase):
    def test_valid_input_then_one_command_bounded_reads_and_close(self):
        device = Device(frame())
        with patch.object(xml.time,'monotonic',return_value=100): result=xml.read(device,timeout_seconds=3)
        self.assertTrue(result['rtsp']); self.assertEqual(device.opened,1)
        self.assertEqual(device.commands,[(xml.COMMAND,xml.request_tail())])
        self.assertEqual(device.transport.reads,[16,len(frame())-16])
        self.assertEqual(device.transport.deadline,103); self.assertEqual(device.deadline,30000)
        self.assertEqual(device.constructor_deadline,103)
        self.assertTrue(device.transport.closed)
    def test_invalid_inputs_fail_before_socket_or_command(self):
        for kwargs in ({'operation':'PUT'},{'body':b'{}'},{'timeout_seconds':0},{'timeout_seconds':11},
                       {'timeout_seconds':True},{'timeout_seconds':float('nan')},{'timeout_seconds':float('inf')}):
            device = Device(frame())
            with self.subTest(kwargs=kwargs),self.assertRaises(NativeError): xml.read(device,**kwargs)
            self.assertEqual(device.opened,0);self.assertFalse(device.commands)
    def test_oversized_or_negative_header_never_reads_payload(self):
        for header in (struct.pack('!4I',xml.MAX_FRAME_BYTES+1,1,1,0),struct.pack('!4I',200,1,18,0)):
            device=Device(header)
            with self.assertRaises(NativeError): xml.read(device)
            self.assertEqual(device.transport.reads,[16]);self.assertTrue(device.transport.closed)
    def test_transport_never_automatically_selects_synthetic_zero_profile(self):
        device=Device(frame(prefix=b'\0'*12))
        with self.assertRaises(NativeError):xml.read(device)
        self.assertEqual(device.opened,1);self.assertTrue(device.transport.closed)
    def test_send_failure_closes_without_retry_fallback_or_payload_read(self):
        device=Device(frame());device.transport.failure=NativeNetworkError('synthetic transport failure')
        with self.assertRaises(NativeNetworkError): xml.read(device)
        self.assertEqual(device.opened,1);self.assertFalse(device.transport.reads);self.assertTrue(device.transport.closed)
    def test_existing_earlier_deadline_preserved(self):
        device=Device(frame());device.transport.deadline=101
        with patch.object(xml.time,'monotonic',return_value=100): xml.read(device,timeout_seconds=10)
        self.assertEqual(device.transport.deadline,101)


class NativeWireBoundaryTests(FixtureCase):
    def device(self, response):
        class Socket:
            def __init__(self): self.data=response;self.closed=False;self.calls=[]
            def settimeout(self, value): pass
            def sendall(self, data): self.calls.append(('send',len(data)))
            def recv(self, size):
                amount=min(size,3);chunk,self.data=self.data[:amount],self.data[amount:]
                self.calls.append(('recv',len(chunk)));return chunk
            def shutdown(self, how): pass
            def close(self): self.closed=True
        wire=RealWire.__new__(RealWire);wire.sock=Socket();wire.deadline=200;wire.last=100
        wire.idle=5;wire.stop=None;wire.on_tick=None
        device=Device(response);device.transport=wire
        return device,wire
    def test_real_wire_fragmented_reads_return_complete_positive_dto(self):
        device,wire=self.device(frame());sock=wire.sock
        with patch.object(xml.time,'monotonic',return_value=100):result=xml.read(device)
        self.assertTrue(result['rtsp']);self.assertTrue(sock.closed);self.assertIsNone(wire.sock)
    def test_real_constructor_receives_short_command_connect_budget(self):
        device,unused_wire=self.device(frame());sock=unused_wire.sock
        with patch.object(xml,'Wire',RealWire),patch('localcamhub_app.cameras.hikvision.camera_native.socket.create_connection',return_value=sock) as connect,patch.object(xml.time,'monotonic',return_value=100):
            self.assertTrue(xml.read(device,timeout_seconds=.1)['rtsp'])
        self.assertEqual(connect.call_args.args,((device.host,8000),))
        self.assertAlmostEqual(connect.call_args.kwargs['timeout'],.1)
        self.assertTrue(sock.closed)
    def test_real_wire_cancellation_stops_before_send_and_closes(self):
        device,wire=self.device(frame());sock=wire.sock
        class Cancelled:
            def is_set(self):return True
        wire.stop=Cancelled()
        with patch.object(xml.time,'monotonic',return_value=100),self.assertRaises(NativeError):xml.read(device)
        self.assertEqual(sock.calls,[]);self.assertTrue(sock.closed)
    def test_real_wire_absolute_deadline_wins_over_incoming_data(self):
        device,wire=self.device(frame());sock=wire.sock;tick=iter((100,100,100,100,111))
        with patch.object(xml.time,'monotonic',side_effect=lambda:next(tick,111)),self.assertRaises(NativeNetworkError):
            xml.read(device,timeout_seconds=10)
        self.assertTrue(sock.closed);self.assertTrue(sock.data)
    def test_final_recv_crossing_deadline_is_not_returned_as_success(self):
        device,wire=self.device(frame());sock=wire.sock;clock=[100]
        old_recv=sock.recv
        def recv(size):
            chunk=old_recv(size)
            if not sock.data:clock[0]=111
            return chunk
        sock.recv=recv
        with patch.object(xml.time,'monotonic',side_effect=lambda:clock[0]),self.assertRaises(NativeNetworkError):
            xml.read(device,timeout_seconds=10)
        self.assertTrue(sock.closed);self.assertFalse(sock.data)
    def test_cancel_during_final_recv_is_not_returned_as_success(self):
        device,wire=self.device(frame());sock=wire.sock;cancelled=[False]
        class Cancel:
            def is_set(self):return cancelled[0]
        wire.stop=Cancel();old_recv=sock.recv
        def recv(size):
            chunk=old_recv(size)
            if not sock.data:cancelled[0]=True
            return chunk
        sock.recv=recv
        with patch.object(xml.time,'monotonic',return_value=100),self.assertRaises(NativeError):xml.read(device)
        self.assertTrue(sock.closed)


if __name__ == '__main__': unittest.main()
