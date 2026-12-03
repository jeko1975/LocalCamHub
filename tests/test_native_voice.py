# Copyright (c) 2026 LocalCamHub contributors
# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Private forwarding candidate tests: fake device only, no SDK/LAN/speakers."""
from contextlib import contextmanager
import struct
import unittest
from unittest.mock import patch
from localcamhub_app.cameras.hikvision import camera_native_audio as audio
from localcamhub_app.cameras.hikvision import camera_native as protocol
from localcamhub_app.cameras.hikvision import camera_native_voice as voice


class Device:
    def __init__(self, codec=1, rate=5):
        self.compression = bytes([codec, rate, 3, 0, 0, 0, 0, 1])
        self.get_status = 1;self.start_status = 1;self.start_raw = b''
        self.get_returned = 0;self.start_returned = 0;self.start_checksum = 1
        self.sent = [];self.opened = 0;self.closed = 0
        self.failure = None;self.close_failure = None

    def command(self, command, tail=b''):
        return struct.pack('!4I', 32 + len(tail), 0x63000000, 0, command) + b'\0' * 16 + tail

    @contextmanager
    def wire(self, idle=8):
        device = self;self.opened += 1
        class Wire:
            deadline = 999999999999
            packet = None
            def send(self, packet):
                device.sent.append(packet);self.packet = packet
                if device.failure:raise device.failure
            def frame(self):
                command = struct.unpack_from('!I', self.packet, 12)[0]
                # Deliberately varying response second word; not a fixed family.
                if command == voice.GET_COMPRESSION:
                    return 13, device.get_status, device.get_returned, device.compression
                return device.start_checksum, device.start_status, device.start_returned, device.start_raw
        try:yield Wire()
        finally:
            self.closed += 1
            if self.close_failure:raise self.close_failure


class Reads(unittest.TestCase):
    def test_get_matches_reference_shape_and_real_first_camera_aac(self):
        device = Device(7, 1);result = voice.current_compression(device)
        self.assertEqual(result['codec'], 'aac');self.assertEqual(result['sample_rate_hz'], 16000)
        self.assertEqual(result['bitrate_code'], 3);self.assertFalse(result['candidate_send_supported'])
        packet = device.sent[0]
        self.assertEqual(struct.unpack_from('!I', packet, 12)[0], 0x110044)
        self.assertEqual(packet[32:], b'\0' * 4 + b'\1' + b'\0' * 31)
        self.assertEqual(device.opened, device.closed)
        self.assertEqual(voice.compression_request(2), b'\0\0\0\1\1' + b'\0' * 31)

    def test_unknown_codes_remain_unknown_without_fabricated_defaults(self):
        result = voice.parse_compression(bytes([255, 255, 255, 0, 0, 0, 0, 255]))
        self.assertEqual(result['codec'], 'unknown');self.assertIsNone(result['sample_rate_hz'])
        self.assertEqual(result['bitrate_code'], 255);self.assertEqual(result['support_flags'], 255)
        self.assertFalse(result['candidate_send_supported'])
        for codec in (1, 2):
            self.assertTrue(voice.parse_compression(bytes([codec,5,0,0,0,0,0,0]))['candidate_send_supported'])
            self.assertFalse(voice.parse_compression(bytes([codec,0,0,0,0,0,0,0]))['candidate_send_supported'])

    def test_get_failure_never_uses_sdk_style_g722_default(self):
        for status, data in ((0, b'\0' * 8), (1, b''), (1, b'\0' * 7), (1, b'\0' * 9)):
            device=Device();device.get_status=status;device.compression=data
            with self.assertRaises(voice.VoiceError):voice.current_compression(device)
            self.assertEqual(device.closed, 1)
        for bad in (None, 'private-response', 8, [0] * 8):
            with self.assertRaises(voice.VoiceError):voice.parse_compression(bad)

    def test_channel_is_validated_before_transport(self):
        for bad in (0, -1, 65, True, 1.0, '1', None):
            device=Device()
            with self.assertRaises(voice.VoiceError):voice.current_compression(device,bad)
            with self.assertRaises(voice.VoiceError):voice.Forwarder(device,bad)
            self.assertFalse(device.sent);self.assertEqual(device.opened,0)

    def test_get_rejects_unexpected_response_command(self):
        device=Device();device.get_returned=99
        with self.assertRaises(voice.VoiceError):voice.current_compression(device)
        self.assertEqual(device.closed,1)


class Forwarding(unittest.TestCase):
    def test_default_gate_prevents_even_get_and_unknown_gate_is_rejected(self):
        device=Device();candidate=voice.Forwarder(device)
        with self.assertRaises(voice.VoiceError):candidate.start()
        self.assertFalse(device.sent);self.assertEqual(device.opened,0)
        for bad in (None, 0, 1, 'true'):
            with self.assertRaises(voice.VoiceError):voice.Forwarder(device,_allow_transmit=bad)
        for bad in (True,0,61,float('nan'),float('inf'),'30'):
            with self.assertRaises(voice.VoiceError):voice.Forwarder(device,max_seconds=bad)

    def test_unsupported_codec_or_rate_prevents_start_on_real_aac_configuration(self):
        for codec,rate in ((7,1),(0,1),(1,0),(2,1),(255,5)):
            device=Device(codec,rate);candidate=voice.Forwarder(device,_allow_transmit=True)
            with self.assertRaises(voice.VoiceError):candidate.start()
            self.assertEqual(len(device.sent),1);self.assertEqual(candidate.state,'closed')
            self.assertEqual(device.opened,device.closed)

    def test_start_data_and_close_match_offline_sdk_reference(self):
        for channel in (1,2):
            for codec in (1,2):
                device=Device(codec);candidate=voice.Forwarder(device,channel,_allow_transmit=True)
                self.assertIs(candidate.start(),candidate);self.assertEqual(candidate.state,'active')
                self.assertEqual(struct.unpack_from('!I',device.sent[1],12)[0],0x111030)
                self.assertEqual(device.sent[1][32:],struct.pack('!I',channel-1))
                for pattern in (1,2,3):
                    data=bytes([pattern])*160;candidate.send_encoded(data)
                    self.assertEqual(device.sent[-1],b'\0\0\0\1'+data)
                before=len(device.sent);candidate.close();candidate.close()
                self.assertEqual(len(device.sent),before);self.assertEqual(device.closed,2)
                self.assertEqual(candidate.state,'closed')
                with self.assertRaises(voice.VoiceError):candidate.start()
                with self.assertRaises(voice.VoiceError):candidate.send_encoded(b'\0'*160)

    def test_pcm_codec_frame_is_split_into_two_voice_packets_without_padding(self):
        for codec,law in ((1,'mulaw'),(2,'alaw')):
            device=Device(codec)
            with voice.Forwarder(device,_allow_transmit=True) as candidate:
                pcm=struct.pack('<320h',*range(-160,160));encoded=audio.encode_frame(pcm,law)
                candidate.send_pcm_frame(pcm)
                self.assertEqual(device.sent[-2:],[b'\0\0\0\1'+encoded[:160],b'\0\0\0\1'+encoded[160:]])
                for data in (b'',b'\0'*80,b'\0'*320,'private-audio-fixture',None):
                    before=len(device.sent)
                    with self.assertRaises(voice.VoiceError):candidate.send_encoded(data)
                    self.assertEqual(len(device.sent),before)
                with self.assertRaises(audio.AudioCodecError):candidate.send_pcm_frame(b'\0'*639)
            self.assertEqual(candidate.state,'closed')

    def test_bad_start_ack_closes_and_is_never_retried(self):
        for status,raw in ((0,b''),(1,b'\0')):
            device=Device();device.start_status=status;device.start_raw=raw
            candidate=voice.Forwarder(device,_allow_transmit=True)
            with self.assertRaises(voice.VoiceError):candidate.start()
            self.assertEqual(device.opened,2);self.assertEqual(device.closed,2)
            self.assertEqual(len(device.sent),2);self.assertEqual(candidate.state,'closed')
        for attribute in ('start_returned','start_checksum'):
            device=Device();setattr(device,attribute,99)
            candidate=voice.Forwarder(device,_allow_transmit=True)
            with self.assertRaises(voice.VoiceError):candidate.start()
            self.assertEqual(device.closed,2);self.assertEqual(candidate.state,'closed')

    def test_deadline_expiry_closes_without_sending_data(self):
        device=Device()
        with patch.object(voice.time,'monotonic',return_value=10):
            candidate=voice.Forwarder(device,_allow_transmit=True,max_seconds=5).start()
            self.assertEqual(candidate._wire.deadline,15)
        before=len(device.sent)
        with patch.object(voice.time,'monotonic',return_value=15):
            with self.assertRaises(voice.VoiceError):candidate.send_encoded(b'\0'*160)
        self.assertEqual(len(device.sent),before);self.assertEqual(candidate.state,'closed')
        self.assertEqual(device.opened,device.closed)

    def test_network_uncertainty_closes_without_retry_and_preserves_original_error(self):
        device=Device();candidate=voice.Forwarder(device,_allow_transmit=True).start()
        device.failure=OSError('synthetic-network-failure');device.close_failure=RuntimeError('cleanup-failure')
        before=len(device.sent)
        with self.assertRaisesRegex(OSError,'synthetic-network-failure'):candidate.send_encoded(b'\0'*160)
        self.assertEqual(len(device.sent),before+1);self.assertEqual(candidate.state,'closed')
        self.assertEqual(device.opened,device.closed)

    def test_context_cleanup_preserves_caller_error_and_no_receive_claim_is_exposed(self):
        device=Device()
        with self.assertRaisesRegex(RuntimeError,'caller-failed'):
            with voice.Forwarder(device,_allow_transmit=True) as candidate:
                raise RuntimeError('caller-failed')
        self.assertEqual(device.opened,device.closed);self.assertEqual(candidate.state,'closed')
        for name in ('receive','recv','callback','http','run','library'):
            self.assertFalse(hasattr(candidate,name));self.assertFalse(hasattr(voice,name))

    def test_real_wire_check_allows_send_only_beyond_eight_seconds_until_deadline(self):
        now=[10.0]
        class RealWireDevice(Device):
            @contextmanager
            def wire(self,idle=8):
                device=self;self.opened+=1
                class Socket:
                    def settimeout(self,value):pass
                    def sendall(self,data):device.sent.append(data)
                    def shutdown(self,how):pass
                    def close(self):device.closed+=1
                # Exercise real Wire.check/send/close, replacing only socket
                # I/O and frame reading with a deterministic successful reply.
                wire=protocol.Wire.__new__(protocol.Wire)
                wire.deadline=1000;wire.stop=None;wire.idle=idle
                wire.last=now[0];wire.sock=Socket();wire.on_tick=None
                def frame():
                    wire.last=now[0]
                    command=struct.unpack_from('!I',device.sent[-1],12)[0]
                    return ((13,1,0,device.compression) if command==voice.GET_COMPRESSION
                            else (1,1,0,b''))
                wire.frame=frame
                try:yield wire
                finally:wire.close()
        device=RealWireDevice()
        with patch.object(voice.time,'monotonic',side_effect=lambda:now[0]):
            candidate=voice.Forwarder(device,_allow_transmit=True,max_seconds=30).start()
            self.assertEqual(candidate._wire.idle,30)
            self.assertEqual(candidate._wire.deadline,40)
            for second in range(11,40):
                now[0]=float(second);candidate.send_encoded(b'\0'*160)
                self.assertEqual(candidate.state,'active')
            before=len(device.sent);now[0]=40.0
            with self.assertRaises(voice.VoiceError):candidate.send_encoded(b'\0'*160)
            self.assertEqual(len(device.sent),before)
            self.assertEqual(candidate.state,'closed')
            self.assertEqual(device.closed,device.opened)


if __name__=='__main__':unittest.main()
