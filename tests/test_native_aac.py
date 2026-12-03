# Copyright (c) 2026 LocalCamHub contributors
# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""AAC framing/unit tests and opt-in FFmpeg memory roundtrip, no audio device."""
from pathlib import Path
import math
import os
import struct
import subprocess
import unittest
from unittest.mock import patch
from localcamhub_app.cameras.hikvision import camera_native_aac as aac
from localcamhub_app.cameras.hikvision import camera_native_aac_codec as codec


def frame(payload=b'\1' * 31):
    size=7+len(payload)
    return bytes([255,241,0x60,0x40|(size>>11),(size>>3)&255,((size&7)<<5)|31,252])+payload


def receive_packet(encoded):
    return struct.pack('!2I',len(encoded)+8,1)+encoded


class ADTS(unittest.TestCase):
    def test_supported_header_reports_explicit_format_without_audio_values(self):
        value=aac.frame_info(frame())
        self.assertEqual(value,{'codec':'aac','adts_object_type':2,'payload_profile_verified':False,
            'sample_rate_hz':16000,'channels':1,
            'samples':1024,'encoded_bytes':38,'crc_present':False,'raw_blocks':1})
        self.assertEqual(aac.frame_info(bytearray(frame())),value)
        self.assertEqual(aac.frame_info(memoryview(frame())),value)
        self.assertFalse(aac.frame_info(frame(b'opaque-payload-not-decoded'))['payload_profile_verified'])

    def test_complete_sequence_and_different_send_and_receive_headers(self):
        frames=(frame(b'one'),frame(b'two-three'))
        self.assertEqual(aac.split_adts(b''.join(frames)),frames)
        for encoded in frames:
            self.assertEqual(aac.send_packet(encoded),struct.pack('!I',len(encoded))+encoded)
            self.assertNotEqual(aac.send_packet(encoded),receive_packet(encoded))

    def test_non_lc_rate_channels_crc_and_multiple_raw_blocks_are_rejected(self):
        for offset,value in ((0,0),(1,0xF0),(1,0xF9),(1,0xF3),(2,0x20),(2,0x64),(3,0x80),(6,253)):
            raw=bytearray(frame());raw[offset]=value
            with self.assertRaises(aac.AACError):aac.frame_info(raw)

    def test_truncation_trailing_junk_empty_and_tags_are_never_silently_accepted(self):
        raw=frame()
        for bad in (b'',raw[:6],raw[:-1],raw+b'\0',b'ID3'+raw):
            with self.assertRaises(aac.AACError):aac.frame_info(bad)
        for bad in (b'',raw[:-1],raw+b'\0',raw+b'ID3',b'ID3'+raw):
            with self.assertRaises(aac.AACError):aac.split_adts(bad)

    def test_buffer_validation_and_upper_frame_size(self):
        for bad in (None,0,'private-audio-data',[1,2],memoryview(b'\0'*20)[::2]):
            with self.assertRaises(aac.AACError) as error:aac.frame_info(bad)
            self.assertNotIn('private-audio-data',str(error.exception))
        released=memoryview(b'abc');released.release()
        with self.assertRaises(aac.AACError):aac.frame_info(released)
        raw=frame(b'\0'*(8191-7))
        self.assertEqual(aac.frame_info(raw)['encoded_bytes'],8191)
        with self.assertRaises(aac.AACError):aac.frame_info(raw+b'\0')
        with self.assertRaises(aac.AACError):aac.split_adts(b'\0'*65537)


class Receive(unittest.TestCase):
    def test_all_fragment_boundaries_preserve_frames(self):
        frames=[frame(bytes([n&255])*n) for n in (1,7,80,160,320,1000)]
        wire=b''.join(receive_packet(encoded) for encoded in frames)
        for step in (1,2,3,4,7,8,9,13,31,160,8199,65536):
            parser=aac.ReceiveFrames();result=[]
            for offset in range(0,len(wire),step):
                result.extend(parser.feed(wire[offset:offset+step]))
                self.assertLessEqual(parser.pending_bytes,8198)
            parser.finish();self.assertEqual(result,frames,step);self.assertTrue(parser.closed)

    def test_invalid_kind_length_or_adts_closes_and_clears(self):
        for raw in (struct.pack('!2I',16,2)+frame(b'x'),struct.pack('!2I',15,1),
                    struct.pack('!2I',8200,1),receive_packet(b'\0'*8)):
            parser=aac.ReceiveFrames()
            with self.assertRaises(aac.AACError):parser.feed(raw)
            self.assertTrue(parser.closed);self.assertEqual(parser.pending_bytes,0)
            with self.assertRaises(aac.AACError):parser.feed(b'')

    def test_final_incomplete_header_or_body_closes_without_padding(self):
        for raw in (b'\0',receive_packet(frame())[:-1]):
            parser=aac.ReceiveFrames();self.assertEqual(parser.feed(raw),[])
            with self.assertRaises(aac.AACError):parser.finish()
            self.assertTrue(parser.closed);self.assertEqual(parser.pending_bytes,0)
        parser=aac.ReceiveFrames();parser.finish()
        with self.assertRaises(aac.AACError):parser.finish()

    def test_bad_caller_chunk_does_not_destroy_a_valid_pending_frame(self):
        raw=receive_packet(frame());parser=aac.ReceiveFrames();parser.feed(raw[:5])
        for bad in (b'\0'*65537,True,None,'private'):
            with self.assertRaises(aac.AACError):parser.feed(bad)
            self.assertEqual(parser.pending_bytes,5);self.assertFalse(parser.closed)
        self.assertEqual(parser.feed(raw[5:]),[frame()]);parser.finish()

    def test_largest_frame_remains_bounded_and_close_is_idempotent(self):
        encoded=frame(b'\0'*(8191-7));raw=receive_packet(encoded)
        parser=aac.ReceiveFrames();self.assertEqual(parser.feed(raw[:-1]),[])
        self.assertEqual(parser.pending_bytes,8198)
        self.assertEqual(parser.feed(raw[-1:]),[encoded]);parser.close();parser.close()


class ClipCodec(unittest.TestCase):
    def setUp(self):
        # An existing absolute file is sufficient for mocked command-building
        # tests; subprocess.run is replaced before every execution attempt.
        self.binary=Path(__file__).resolve()
        self.codec=codec.FFmpegAAC(self.binary)

    def result(self,stdout,code=0,stderr=b''):
        return subprocess.CompletedProcess([],code,stdout,stderr)

    def test_only_an_existing_absolute_local_executable_is_accepted(self):
        for bad in ('ffmpeg.exe',self.binary.with_name('missing.exe'),'https://example.invalid/codec'):
            with self.assertRaises(aac.AACError):codec.FFmpegAAC(bad)

    def test_encode_forces_fixed_format_pipe_only_and_exposes_gapless_limit(self):
        with patch.object(codec.subprocess,'run',return_value=self.result(frame())) as run:
            result=self.codec.encode_clip(b'\0'*2048)
        self.assertEqual(result.input_samples,1024);self.assertEqual(result.frames,(frame(),))
        self.assertFalse(result.gapless_timing_available)
        self.assertNotIn(str(frame()),repr(result))
        command=run.call_args.args[0]
        self.assertEqual(command[0],str(self.binary));self.assertIn('pipe:0',command);self.assertEqual(command[-1],'pipe:1')
        self.assertEqual(command[command.index('-protocol_whitelist')+1],'pipe')
        self.assertEqual(command[command.index('-frames:a')+1],'34')
        self.assertEqual(run.call_args.kwargs['timeout'],10)
        self.assertEqual(run.call_args.kwargs['input'],b'\0'*2048)
        self.assertEqual(run.call_args.kwargs['stderr'],subprocess.DEVNULL)
        self.assertNotIn('shell',run.call_args.kwargs)

    def test_decode_validates_format_and_bounds_before_execution(self):
        for bad in (b'',(),[],[b'not-adts'],[frame()]*65):
            with patch.object(codec.subprocess,'run',side_effect=AssertionError('Must not execute')):
                with self.assertRaises(aac.AACError):self.codec.decode_clip(bad)
        for bad in (None,b'',b'\0',b'\0'*64002,'audio'):
            with patch.object(codec.subprocess,'run',side_effect=AssertionError('Must not execute')):
                with self.assertRaises(aac.AACError):self.codec.encode_clip(bad)

    def test_decoder_output_is_bounded_complete_pcm16(self):
        with patch.object(codec.subprocess,'run',return_value=self.result(b'\0'*2048)):
            self.assertEqual(self.codec.decode_clip([frame()]),b'\0'*2048)
        for output in (b'\0'*2049,b'\0'*1024,b'\0',b''):
            with patch.object(codec.subprocess,'run',return_value=self.result(output)):
                with self.assertRaises(aac.AACError):self.codec.decode_clip([frame()])
        with patch.object(codec.subprocess,'run',return_value=self.result(b'\0'*2048)):
            with self.assertRaises(aac.AACError):self.codec.decode_clip([frame(),frame()])

    def test_codec_failures_timeouts_and_untrusted_stderr_are_sanitized(self):
        for failure in (OSError('private-executable-path'),subprocess.TimeoutExpired('private',10)):
            with patch.object(codec.subprocess,'run',side_effect=failure):
                with self.assertRaises(aac.AACError) as error:self.codec.encode_clip(b'\0'*2048)
                self.assertNotIn('private',str(error.exception))
        for result in (self.result(b'',1,b'private-raw-audio'),self.result(b'\0'*65537),self.result(b'bad-adts')):
            with patch.object(codec.subprocess,'run',return_value=result):
                with self.assertRaises(aac.AACError) as error:self.codec.encode_clip(b'\0'*2048)
                self.assertNotIn('private-raw-audio',str(error.exception))


FFMPEG=os.environ.get('LOCALCAMHUB_TEST_FFMPEG')


@unittest.skipUnless(FFMPEG,'Opt-in external FFmpeg memory codec test')
class RealMemoryCodec(unittest.TestCase):
    def test_synthetic_pcm_aac_pcm_roundtrip_preserves_signal_and_explicit_delay(self):
        samples=[round(8000*math.sin(2*math.pi*440*n/16000)) for n in range(5120)]
        converter=codec.FFmpegAAC(FFMPEG);clip=converter.encode_clip(struct.pack('<5120h',*samples))
        for encoded in clip.frames:
            self.assertEqual(aac.frame_info(encoded)['sample_rate_hz'],16000)
        decoded=converter.decode_clip(clip.frames)
        result=struct.unpack('<'+str(len(decoded)//2)+'h',decoded)
        self.assertEqual(len(result),len(clip.frames)*1024)
        # This reference encoder has a 1024-sample priming delay. It is not
        # silently trimmed or promoted to a universal/gapless timing contract.
        compared=result[1024:1024+len(samples)]
        correlation=sum(x*y for x,y in zip(samples,compared))/(sum(x*x for x in samples)*sum(y*y for y in compared))**0.5
        self.assertGreater(correlation,.97)
        self.assertFalse(clip.gapless_timing_available)

    def test_real_encoded_frames_survive_every_receive_byte_boundary(self):
        converter=codec.FFmpegAAC(FFMPEG);clip=converter.encode_clip(b'\0'*8192)
        parser=aac.ReceiveFrames();received=[]
        for encoded in clip.frames:
            packet=receive_packet(encoded)
            self.assertEqual(aac.send_packet(encoded)[4:],encoded)
            for byte in packet:received.extend(parser.feed(bytes([byte])))
        parser.finish();self.assertEqual(tuple(received),clip.frames)
        self.assertTrue(converter.decode_clip(received))


if __name__=='__main__':unittest.main()
