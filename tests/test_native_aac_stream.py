# Copyright (c) 2026 LocalCamHub contributors
# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Streaming AAC wrapper: fake FFmpeg process (pipes + thread), optional real FFmpeg.

No audio device, camera or SDK. The real-FFmpeg test runs only when
LOCALCAMHUB_TEST_FFMPEG names a local ffmpeg.exe.
"""
import math
import os
from pathlib import Path
import struct
import threading
import time
import unittest
from localcamhub_app.cameras.hikvision import camera_native_aac as aac
from localcamhub_app.cameras.hikvision import camera_native_aac_stream as stream


def adts(payload=b'\1' * 31):
    size = 7 + len(payload)
    return bytes([255, 241, 0x60, 0x40 | (size >> 11), (size >> 3) & 255, ((size & 7) << 5) | 31, 252]) + payload


class FakeProcess:
    """Popen-like fake: encoder mode emits one ADTS frame per 2048 PCM bytes (plus one
    tail frame at EOF, like the AAC priming flush); decoder mode emits 2048 PCM bytes
    per ADTS frame. ``stall`` keeps stdout silent; ``garbage`` emits invalid bytes."""
    def __init__(self, command, mode, stall=False, garbage=False, burst=1):
        self.command, self.mode, self.stall, self.garbage, self.burst = command, mode, stall, garbage, burst
        rin, win = os.pipe(); rout, wout = os.pipe()
        self.stdin = os.fdopen(win, 'wb', buffering=0); self._in = os.fdopen(rin, 'rb', buffering=0)
        self.stdout = os.fdopen(rout, 'rb', buffering=0); self._out = os.fdopen(wout, 'wb', buffering=0)
        self.returncode = None; self.killed = False; self.received = bytearray()
        self.thread = threading.Thread(target=self._run, daemon=True); self.thread.start()

    def _run(self):
        pending = bytearray()
        try:
            while True:
                chunk = self._in.read(4096)
                if not chunk:
                    break
                self.received.extend(chunk); pending.extend(chunk)
                if self.stall:
                    continue
                if self.garbage:
                    self._out.write(b'\0' * 64); continue
                if self.mode == 'encode':
                    while len(pending) >= 2048:
                        del pending[:2048]
                        for _ in range(self.burst):
                            self._out.write(adts(bytes([len(self.received) & 255]) * 40))
                else:
                    while len(pending) >= 7:
                        size = ((pending[3] & 3) << 11) | (pending[4] << 3) | (pending[5] >> 5)
                        if len(pending) < size:
                            break
                        del pending[:size]
                        self._out.write(b'\x01\x00' * 1024)
            if self.mode == 'encode' and not self.stall and not self.garbage:
                self._out.write(adts(b'\2' * 20))
        except (OSError, ValueError):
            pass
        finally:
            try:
                self._out.close()
            except OSError:
                pass
            self.returncode = 0 if self.returncode is None else self.returncode

    def poll(self):
        return self.returncode

    def kill(self):
        self.killed = True; self.returncode = -9
        for handle in (self._out, self._in):
            try:
                handle.close()
            except OSError:
                pass

    def wait(self, timeout=None):
        self.thread.join(timeout)
        return self.returncode


def factory(mode, **options):
    made = []
    def popen(command):
        process = FakeProcess(command, mode, **options); made.append(process); return process
    return popen, made


BINARY = Path(__file__).resolve()


class Encoder(unittest.TestCase):
    def test_arguments_are_pipe_only_low_delay_adts_lc_16k_mono(self):
        popen, made = factory('encode')
        with stream.AACStreamEncoder(BINARY, popen=popen) as encoder:
            command = made[0].command
        self.assertEqual(command[0], str(BINARY)); self.assertEqual(command[-1], 'pipe:1')
        for pair in (('-protocol_whitelist', 'pipe'), ('-profile:a', 'aac_low'), ('-f', 'adts'), ('-flush_packets', '1'),
                     ('-ar', '16000'), ('-ac', '1'), ('-analyzeduration', '0')):
            self.assertIn(pair[1], command[command.index(pair[0]):])
        self.assertIn('+nobuffer', command); self.assertNotIn('http', ' '.join(command))
        self.assertTrue(made[0].killed or made[0].returncode is not None)
        with self.assertRaises(aac.AACError):
            stream.encoder_arguments(8000)

    def test_frames_stream_while_input_continues_and_tail_is_flushed_on_close(self):
        popen, made = factory('encode')
        encoder = stream.AACStreamEncoder(BINARY, popen=popen)
        frames = []
        for _ in range(4):
            encoder.write_pcm(b'\0' * 2048)
            frames.append(encoder.read_frame(2))
        self.assertTrue(all(aac.frame_info(frame)['sample_rate_hz'] == 16000 for frame in frames))
        tail = encoder.close()
        self.assertEqual(len(tail), 1); self.assertEqual(aac.frame_info(tail[0])['encoded_bytes'], 27)
        self.assertEqual(bytes(made[0].received), b'\0' * 8192)
        packet = aac.send_packet(frames[0]); self.assertEqual(struct.unpack_from('!I', packet)[0], len(frames[0]))
        self.assertEqual(encoder.close(), [])
        with self.assertRaises(aac.AACError):
            encoder.write_pcm(b'\0' * 2)

    def test_split_output_chunks_are_reassembled_into_frames(self):
        popen, made = factory('encode')
        encoder = stream.AACStreamEncoder(BINARY, popen=popen)
        frames = encoder._parse(adts()[:3]) + encoder._parse(adts()[3:] + adts()[:9]) + encoder._parse(adts()[9:])
        self.assertEqual(frames, [adts(), adts()]); encoder.close()

    def test_input_is_validated_before_any_write(self):
        popen, made = factory('encode')
        with stream.AACStreamEncoder(BINARY, popen=popen) as encoder:
            for bad in (b'', b'\0', b'\0' * 65538, 'pcm', None):
                with self.subTest(bad=bad), self.assertRaises(aac.AACError):
                    encoder.write_pcm(bad)
        self.assertEqual(bytes(made[0].received), b'')

    def test_invalid_codec_output_stops_the_stream(self):
        popen, made = factory('encode', garbage=True)
        encoder = stream.AACStreamEncoder(BINARY, popen=popen)
        encoder.write_pcm(b'\0' * 2048)
        deadline = time.monotonic() + 3
        with self.assertRaises(aac.AACError):
            while time.monotonic() < deadline:
                encoder.read_frame(.2)
        self.assertTrue(made[0].killed); encoder.close()

    def test_output_queue_is_bounded_and_overflow_is_an_error(self):
        popen, made = factory('encode', burst=10)
        encoder = stream.AACStreamEncoder(BINARY, popen=popen, max_pending=4)
        encoder.write_pcm(b'\0' * 2048)
        deadline = time.monotonic() + 3
        while made[0].killed is False and time.monotonic() < deadline:
            time.sleep(.02)
        self.assertTrue(made[0].killed)
        self.assertLessEqual(encoder.pending_output, 4)
        with self.assertRaises(aac.AACError):
            encoder.write_pcm(b'\0' * 2)
        encoder.close()

    def test_stalled_codec_read_times_out_and_close_kills_it(self):
        popen, made = factory('encode', stall=True)
        encoder = stream.AACStreamEncoder(BINARY, popen=popen)
        encoder.write_pcm(b'\0' * 2048)
        start = time.monotonic(); self.assertIsNone(encoder.read_frame(.3)); self.assertLess(time.monotonic() - start, 2)
        encoder.close(timeout=.3); self.assertIsNotNone(made[0].poll())

    def test_only_an_absolute_existing_executable_is_accepted(self):
        for bad in ('ffmpeg.exe', BINARY.with_name('missing.exe'), 'https://example.invalid/ffmpeg'):
            with self.subTest(bad=bad), self.assertRaises(aac.AACError):
                stream.AACStreamEncoder(bad, popen=lambda command: self.fail('started'))


class Decoder(unittest.TestCase):
    def test_frames_in_pcm_out_and_invalid_frames_refused_before_write(self):
        popen, made = factory('decode')
        decoder = stream.AACStreamDecoder(BINARY, popen=popen)
        for bad in (b'', b'\0' * 7, adts()[:-1]):
            with self.assertRaises(aac.AACError):
                decoder.write_frame(bad)
        received = aac.ReceiveFrames()
        for frame in received.feed(struct.pack('!2I', 8 + len(adts()), 1) + adts()):
            decoder.write_frame(frame)
        pcm = b''
        while len(pcm) < 2048:
            chunk = decoder.read_pcm(2); self.assertIsNotNone(chunk); pcm += chunk
        self.assertEqual(pcm, b'\x01\x00' * 1024)
        decoder.close()
        command = made[0].command
        self.assertEqual(command[command.index('-f') + 1], 'aac'); self.assertEqual(command[-1], 'pipe:1')

    def test_odd_pcm_bytes_are_kept_for_the_next_chunk(self):
        popen, made = factory('decode')
        decoder = stream.AACStreamDecoder(BINARY, popen=popen)
        self.assertEqual(decoder._parse(b'\1\2\3'), [b'\1\2']); self.assertEqual(decoder._parse(b'\4'), [b'\3\4'])
        decoder.close()


class Jitter(unittest.TestCase):
    def test_paced_buffer_is_bounded_and_drops_oldest(self):
        buffer = stream.PacedPCM(frame_bytes=640, max_ms=100)
        self.assertEqual(buffer.max_bytes, 3200)
        for index in range(10):
            buffer.push(bytes([index]) * 640)
        self.assertEqual(buffer.dropped_bytes, 3200)
        self.assertEqual(buffer.pop(), bytes([5]) * 640)
        buffer.push(b'\1' * 100); self.assertEqual(len(buffer.pop()), 640)


FFMPEG = os.environ.get('LOCALCAMHUB_TEST_FFMPEG')


@unittest.skipUnless(FFMPEG, 'Opt-in real FFmpeg streaming test (set LOCALCAMHUB_TEST_FFMPEG)')
class RealFFmpeg(unittest.TestCase):
    def test_streaming_roundtrip_keeps_the_signal_and_bounded_latency(self):
        samples = [round(8000 * math.sin(2 * math.pi * 440 * n / 16000)) for n in range(16000)]
        pcm = struct.pack('<16000h', *samples)
        encoder = stream.AACStreamEncoder(FFMPEG)
        frames, first = [], None
        start = time.monotonic()
        for offset in range(0, len(pcm), 2048):
            encoder.write_pcm(pcm[offset:offset + 2048])
            for frame in encoder.drain():
                first = first or time.monotonic() - start; frames.append(frame)
            time.sleep(.064)  # real time: 1024 samples at 16 kHz
        frames += encoder.close()
        self.assertGreaterEqual(len(frames), 15)
        self.assertIsNotNone(first); self.assertLess(first, 1.0)
        for frame in frames:
            self.assertEqual(aac.frame_info(frame)['channels'], 1)
        decoder = stream.AACStreamDecoder(FFMPEG)
        for frame in frames:
            decoder.write_frame(frame)
        decoded = b''.join(decoder.drain()); time.sleep(.5); decoded += b''.join(decoder.close())
        values = struct.unpack('<%dh' % (len(decoded) // 2), decoded[:len(decoded) - len(decoded) % 2])
        self.assertGreater(len(values), 12000)
        best = 0
        for delay in range(0, 3072, 64):
            part = values[delay:delay + 8000]
            ref = samples[:len(part)]
            norm = (sum(x * x for x in ref) * sum(y * y for y in part)) ** .5
            if norm:
                best = max(best, sum(x * y for x, y in zip(ref, part)) / norm)
        self.assertGreater(best, .9)


if __name__ == '__main__':
    unittest.main()
