# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""PS demux and client-side frame capture; FFmpeg is faked unless explicitly requested."""
from io import BytesIO
from pathlib import Path
import struct
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from PIL import Image
from localcamhub_app.cameras.hikvision import camera_native_preview_client as client
import native_sd_test_support as media
from test_native_preview import IMKH, PACK, pes

PSM = (b'\0\0\1\xbc' + struct.pack('!H', 18) + b'\xe0\xff' + struct.pack('!H', 0) + struct.pack('!H', 8)
       + b'\x1b\xe0\0\0' + b'\x0f\xc0\0\0' + bytes(4))


def picture(fmt):
    out = BytesIO(); Image.new('RGB', (8, 8), (9, 9, 9)).save(out, format=fmt); return out.getvalue()


class Demux(unittest.TestCase):
    def test_packets_across_arbitrary_chunks_with_psm_types(self):
        stream = b'garbage' + PACK + PSM + pes(0xE0, b'video-1', 90000) + PACK + pes(0xC0, b'audio-1', 93600) + pes(0xBD, b'private')
        for size in (1, 3, 7, len(stream)):
            demuxer = client.PsDemuxer(); got = []
            for start in range(0, len(stream), size):
                got += demuxer.feed(stream[start:start + size])
            self.assertEqual([(p.stream_id, p.kind, p.stream_type, p.pts, p.payload) for p in got],
                             [(0xE0, 'video', 0x1B, 90000, b'video-1'), (0xC0, 'audio', 0x0F, 93600, b'audio-1'),
                              (0xBD, 'private', None, None, b'private')])

    def test_dts_and_failures_close(self):
        body = b'\x80\xc0\x0a' + bytes((0x31, 0, 1, 0, 1)) + bytes((0x11, 0, 1, 0, 1)) + b'x'
        packet = b'\0\0\1\xe0' + struct.pack('!H', len(body)) + body
        self.assertEqual([(p.pts, p.dts) for p in client.PsDemuxer().feed(PACK + packet)], [(0, 0)])
        bad = [PACK + b'\x00\x00\x02junk', PACK + b'\0\0\1\x09rest', b'\0\0\1\xba\x21' + bytes(9) + PACK,
               PACK + b'\0\0\1\xe0\0\0', PACK + b'\0\0\1\xe0\0\x03\x00\x00\x00', PACK + b'\0\0\1\xe0\0\x08\x80\x80\x05' + bytes(5)]
        for data in bad:
            with self.subTest(data=data.hex()), self.assertRaises(client.PsError):
                client.PsDemuxer().feed(data)
        with self.assertRaises(client.PsError):
            client.PsDemuxer(max_buffer=10).feed(PACK + b'\0\0\1\xe0\xff\xff' + bytes(100))

    def test_strip_imkh(self):
        self.assertEqual(client.strip_imkh(IMKH + PACK), PACK); self.assertEqual(client.strip_imkh(PACK), PACK)


class FakeRun:
    def __init__(self, outputs):
        self.outputs = list(outputs); self.calls = []

    def __call__(self, command, **options):
        self.calls.append((command, options))
        code, out = self.outputs.pop(0)
        return SimpleNamespace(returncode=code, stdout=out)


class Capture(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(); self.addCleanup(self.temp.cleanup)
        self.ffmpeg = Path(self.temp.name) / 'ffmpeg.exe'; self.ffmpeg.write_bytes(b'fake')

    def test_last_frame_is_selected_after_counting(self):
        jpeg = picture('JPEG'); run = FakeRun([(0, b'#tb 0: 1/90000\n0, 0, 0, 1, 100, 0x1\n0, 1, 1, 1, 100, 0x2\n0, 2, 2, 1, 100, 0x3\n'), (0, jpeg)])
        self.assertEqual(client.capture_frame(self.ffmpeg, IMKH + PACK, _run=run), jpeg)
        (first, options), (second, _) = run.calls
        self.assertEqual(options['input'], PACK); self.assertIn('framecrc', first)
        self.assertIn('select=eq(n\\,2)', second); self.assertEqual(second[second.index('-c:v') + 1], 'mjpeg')
        self.assertEqual(first[first.index('-f') + 1], 'mpeg'); self.assertEqual(options['timeout'], 20)

    def test_first_frame_bmp(self):
        bmp = picture('BMP'); run = FakeRun([(0, bmp)])
        self.assertEqual(client.capture_frame(self.ffmpeg, PACK, fmt='bmp', position='first', _run=run), bmp)
        self.assertEqual(len(run.calls), 1); self.assertNotIn('-vf', run.calls[0][0])

    def test_failures(self):
        jpeg = picture('JPEG')
        cases = [([(1, b'')], {}), ([(0, b'#tb\n')], {}), ([(0, b'0, 0, 0, 1, 1, 0x1\n'), (0, b'not jpeg')], {}),
                 ([(0, jpeg[:20])], {'position': 'first'}), ([(0, b'BM' + bytes(30))], {'position': 'first', 'fmt': 'bmp'})]
        for outputs, options in cases:
            with self.subTest(outputs=outputs[0]), self.assertRaises(client.FrameError):
                client.capture_frame(self.ffmpeg, PACK, _run=FakeRun(outputs), **options)
        for call in (lambda: client.capture_frame('ffmpeg', PACK), lambda: client.capture_frame(self.ffmpeg, b''),
                     lambda: client.capture_frame(self.ffmpeg, PACK, fmt='png'), lambda: client.capture_frame(self.ffmpeg, PACK, timeout_seconds=0)):
            with self.assertRaises(client.FrameError):
                call()

    def test_preview_handle_uses_retained_bytes(self):
        jpeg = picture('JPEG'); run = FakeRun([(0, b'0, 0, 0, 1, 1, 0x1\n'), (0, jpeg)])
        handle = SimpleNamespace(retained=lambda: IMKH + PACK)
        self.assertEqual(client.capture_preview_frame(handle, self.ffmpeg, _run=run), jpeg)
        self.assertIn('select=eq(n\\,0)', run.calls[1][0])


@media.media_tests
class RealFFmpeg(unittest.TestCase):
    def test_last_frame_of_a_generated_program_stream(self):
        with tempfile.TemporaryDirectory() as folder:
            out = Path(folder) / 'ps.mpg'
            subprocess.run([media.BINARY, '-nostdin', '-hide_banner', '-loglevel', 'error', '-f', 'lavfi', '-i',
                            'testsrc2=size=64x48:rate=5:duration=2', '-c:v', 'libx264', '-g', '5', '-bf', '0', '-pix_fmt', 'yuv420p',
                            '-f', 'vob', '-y', str(out)], check=True, timeout=60, capture_output=True)
            data = IMKH + out.read_bytes()
        for fmt in ('jpeg', 'bmp'):
            image = client.capture_frame(str(Path(media.BINARY).resolve()), data, fmt=fmt)
            with Image.open(BytesIO(image)) as decoded:
                self.assertEqual(decoded.size, (64, 48))


if __name__ == '__main__':
    unittest.main()
