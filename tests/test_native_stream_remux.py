# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""camera_native_stream_remux / camera_native_stream_header on synthetic golden fixtures.
No device, no socket, never the DLL."""
import hashlib
import json
from pathlib import Path
import struct
import unittest

from localcamhub_app.cameras.hikvision import camera_native_preview_client as client
from localcamhub_app.cameras.hikvision import camera_native_stream_header as header
from localcamhub_app.cameras.hikvision import camera_native_stream_remux as remux
from runtime_test_support import runtime_source

FIXTURES = json.loads((Path(__file__).resolve().parent / 'fixtures' / 'test_stream_remux_fixtures.json').read_text(encoding='utf-8'))
# Values asserted by pyEzvizApi tests/streaming/test_stream_conformance.py @ 57be4a4f (PR #287).
PYEZVIZ_PS_SHA256 = 'acd07afebd3b1cdc2a269489f747ca48bf3e37c95032a71937efe8702ae95dc9'
PYEZVIZ_IDMX_SHA256 = '997cdecebf9eb8366efb01833b79d8a2c19ff0a5f7d1743119a05167d457c036'


def summary(frames):
    return [{'kind': f.kind, 'stream_id': f.stream_id, 'codec': f.codec, 'pts': f.pts, 'dts': f.dts,
             'frame_type': f.frame_type, 'sdk_packet_type': f.sdk_packet_type, 'pes_count': f.pes_count,
             'size': len(f.data), 'sha256': hashlib.sha256(f.data).hexdigest()} for f in frames]


def chunked(data, size, **options):
    parser = remux.PsParser(**options); assembler = remux.FrameAssembler(); frames = []
    for i in range(0, len(data), size):
        for pes in parser.feed(data[i:i + size]):
            frames += assembler.feed(pes)
    for pes in parser.finish():
        frames += assembler.feed(pes)
    return frames + assembler.flush()


class Golden(unittest.TestCase):
    def test_pyezvizapi_mpeg_ps_fixture(self):
        item = FIXTURES['pyezvizapi_mpeg_ps_h264']; data = bytes.fromhex(item['hex'])
        self.assertEqual(len(data), 61); self.assertEqual(hashlib.sha256(data).hexdigest(), PYEZVIZ_PS_SHA256)
        self.assertEqual(remux.complete_prefix_length(data), 61)
        frames = remux.demux_frames(data, video_codec='h264')
        self.assertEqual(summary(frames), item['expected_frames'])
        self.assertEqual([remux.split_annexb(frames[0].data)[n][0] & 0x1F for n in range(3)], [7, 8, 5])
        self.assertEqual(frames[1].data, bytes.fromhex('aacc0001'))

    def test_full_syntax_fixture(self):
        item = FIXTURES['ps_full_syntax']; data = bytes.fromhex(item['hex'])
        self.assertEqual(hashlib.sha256(data).hexdigest(), item['sha256'])
        self.assertEqual([[p.start, p.end, p.stream_id] for p in remux.validate_complete_ps(data)], item['packets'])
        self.assertEqual(summary(remux.demux_frames(data)), item['expected_frames'])
        kinds = [p[2] for p in item['packets']]
        for code in (0xBA, 0xBB, 0xBC, 0xBD, 0xBE, 0xBF, 0xC0, 0xE0, 0xB9):
            self.assertIn(code, kinds)

    def test_any_chunking_gives_the_same_frames(self):
        data = bytes.fromhex(FIXTURES['ps_full_syntax']['hex']); expected = FIXTURES['ps_full_syntax']['expected_frames']
        for size in (1, 2, 3, 7, 64, len(data)):
            with self.subTest(size=size):
                self.assertEqual(summary(chunked(data, size, sync='strict')), expected)

    def test_unbounded_video_only_on_request(self):
        item = FIXTURES['ps_unbounded_video']; data = bytes.fromhex(item['hex'])
        with self.assertRaises(remux.RemuxError):
            remux.demux_frames(data, video_codec='h264')
        self.assertEqual(summary(remux.demux_frames(data, video_codec='h264', allow_unbounded_video=True)), item['expected_frames'])
        # Streaming: the last unbounded PES stays open until finish().
        parser = remux.PsParser(allow_unbounded_video=True); out = parser.feed(data)
        self.assertEqual([p.stream_id for p in out], [0xE0, 0xC0]); self.assertEqual(len(parser.finish()), 1)

    def test_complete_prefix_never_splits_a_packet(self):
        data = bytes.fromhex(FIXTURES['ps_full_syntax']['hex']); ends = {0} | {p[1] for p in FIXTURES['ps_full_syntax']['packets']}
        for k in range(len(data) + 1):
            end = remux.complete_prefix_length(data[:k])
            self.assertIn(end, ends); self.assertLessEqual(end, k)
            self.assertFalse(any(end < e <= k for e in ends))


class CompareWithExistingDemuxer(unittest.TestCase):
    def test_same_pes_payloads_and_timestamps_as_psdemuxer(self):
        data = bytes.fromhex(FIXTURES['ps_full_syntax']['hex'])
        old = client.PsDemuxer().feed(data); new = remux.PsParser().feed(data)
        self.assertEqual([(p.stream_id, p.pts, p.dts, p.payload, p.stream_type) for p in old],
                         [(p.stream_id, p.pts, p.dts, p.payload, p.stream_type) for p in new])


class Refusals(unittest.TestCase):
    def test_fail_closed_shapes(self):
        pack = remux.pack_header(0); pes = remux.pes_packets(0xE0, b'\0\0\0\1\x65', pts=90)
        bad_marker = bytearray(pack); bad_marker[4] &= ~0x04
        dts_only = bytearray(pes); dts_only[7] = 0x40
        bad_pts = bytearray(pes); bad_pts[9] &= 0xFE
        mpeg1 = bytearray(pes); mpeg1[6] = 0x0F
        cases = {'pack marker': bytes(bad_marker) + pes, 'dts without pts': pack + bytes(dts_only),
                 'pts marker': pack + bytes(bad_pts), 'mpeg1 pes': pack + bytes(mpeg1),
                 'nal start code': pack + b'\0\0\1\x65abc', 'empty audio': pack + b'\0\0\1\xc0\0\0'}
        for name, data in cases.items():
            with self.subTest(name), self.assertRaises(remux.RemuxError):
                remux.PsParser(sync='strict').feed(data)

    def test_sync_strict_and_limits(self):
        with self.assertRaises(remux.RemuxError):
            remux.PsParser(sync='strict').feed(b'junk' + remux.pack_header(0))
        parser = remux.PsParser(); self.assertEqual(parser.feed(b'junk' + remux.pack_header(0)), []); self.assertEqual(parser.skipped, 4)
        with self.assertRaises(remux.RemuxError):
            remux.PsParser(max_buffer=100).feed(bytes(101))
        with self.assertRaises(remux.RemuxError):
            remux.FrameAssembler(max_frame=10).feed(remux.parse_pes(remux.pes_packets(0xE0, bytes(11), pts=0)))
        parser = remux.PsParser(); parser.feed(remux.pack_header(0) + remux.PsMuxer.end())
        with self.assertRaises(remux.RemuxError):
            parser.feed(remux.pack_header(0))

    def test_validate_complete_ps(self):
        data = bytes.fromhex(FIXTURES['ps_full_syntax']['hex'])
        for bad in (data[:-1], data[:-5], b'\0' + data, data + remux.pack_header(0)):
            with self.assertRaises(remux.RemuxError):
                remux.validate_complete_ps(bad)
        trailer = b'$kih\x04\x03\x02\x01'
        self.assertTrue(remux.validate_complete_ps(data + trailer, vendor_trailer=trailer))
        with self.assertRaises(remux.RemuxError):
            remux.validate_complete_ps(data, vendor_trailer=trailer)


class Muxer(unittest.TestCase):
    def test_pack_scr_and_timestamps_round_trip(self):
        for scr in (0, 1, 3600, 123456789, (1 << 33) - 1):
            self.assertEqual(remux.pack_scr(remux.pack_header(scr)), scr)
        for pts, dts in ((0, None), ((1 << 33) - 1, None), (7200, 3600)):
            pes = remux.parse_pes(remux.pes_packets(0xE0, b'x', pts=pts, dts=dts))
            self.assertEqual((pes.pts, pes.dts), (pts, dts))

    def test_large_payload_split_and_psm_crc(self):
        payload = bytes(range(256)) * 600
        data = remux.pack_header(0) + remux.pes_packets(0xE0, payload, pts=1)
        packets = remux.validate_complete_ps(data)
        self.assertEqual(len(packets), 1 + 3)
        frames = remux.demux_frames(data, video_codec='h264'); self.assertEqual(frames[0].data, payload); self.assertEqual(frames[0].pes_count, 3)
        psm = remux.program_stream_map({0xE0: 0x24, 0xC0: 0x0F})
        self.assertEqual(remux.parse_psm(psm), remux.ProgramStreamMap({0xE0: 0x24, 0xC0: 0x0F}, True))
        corrupted = psm[:-1] + bytes([psm[-1] ^ 1])
        self.assertFalse(remux.parse_psm(corrupted).crc_ok)
        self.assertEqual(remux.crc32_mpeg2(b'123456789'), 0x0376E6E7)  # CRC-32/MPEG-2 check value

    def test_muxer_refusals(self):
        with self.assertRaises(remux.RemuxError):
            remux.PsMuxer({0xBD: 0x90})
        with self.assertRaises(remux.RemuxError):
            remux.PsMuxer({0xE0: 0x1B}).frame(0xC0, b'a')
        with self.assertRaises(remux.RemuxError):
            remux.pes_packets(0xE0, b'a', dts=5)


class Timing(unittest.TestCase):
    def test_pts_span(self):
        self.assertEqual(remux.pts_span_seconds([0, 3600, 90000]), 1.0)
        wrap = remux.PTS_WRAP
        self.assertAlmostEqual(remux.pts_span_seconds([wrap - 45000, 45000]), 1.0)
        self.assertIsNone(remux.pts_span_seconds([90000, 0]))
        self.assertIsNone(remux.pts_span_seconds([0, 900000], max_gap_seconds=5))
        self.assertIsNone(remux.pts_span_seconds([5]))


class FrameTypes(unittest.TestCase):
    def test_h264_slice_types_and_hevc_irap(self):
        self.assertEqual(remux.h264_frame_type([bytes.fromhex('6588')]), 'I')
        self.assertEqual(remux.h264_frame_type([bytes.fromhex('419a')]), 'P')   # ue 0, ue 5 -> P
        self.assertEqual(remux.h264_frame_type([bytes.fromhex('01a8')]), 'B')   # ue 0, ue 1
        self.assertEqual(remux.h264_frame_type([bytes.fromhex('41b8')]), 'I')   # ue 0, ue 2
        self.assertIsNone(remux.h264_frame_type([bytes.fromhex('6742')]))
        self.assertEqual(remux.hevc_frame_type([bytes.fromhex('4001'), bytes.fromhex('2601')]), 'I')
        self.assertIsNone(remux.hevc_frame_type([bytes.fromhex('0201')]))
        self.assertEqual(remux.split_annexb(b'\0\0\0\1\x67\x42\0\0\1\x68\0\0\0\1\x65'), [b'\x67\x42', b'\x68', b'\x65'])


class Header(unittest.TestCase):
    def test_imkh_round_trip_and_refusals(self):
        raw = header.build_imkh(2, 5, 0x2001, 1, 16, 16000, 32000)
        parsed = header.parse_imkh(raw)
        self.assertEqual((parsed.system_format, parsed.video_codec, parsed.audio_codec, parsed.audio_sample_rate), (2, 'hevc', 'aac', 16000))
        # The synthetic header used by tools/fn_preview_alarm_sdk_capture.py has the same layout.
        bench = b'IMKH' + struct.pack('<HHHHHBBII', 0x0101, 0, 2, 0x100, 0x7111, 1, 16, 8000, 64000) + bytes(16)
        self.assertEqual(header.parse_imkh(bench), header.parse_imkh(header.build_imkh()))
        for bad in (raw[:39], raw + b'x', b'IMKX' + raw[4:], raw[:4] + struct.pack('<I', 0x102) + raw[8:], 'IMKH'):
            with self.assertRaises(header.StreamHeaderError):
                header.parse_imkh(bad)
        frames = remux.demux_frames(header.build_imkh(video=5) + bytes.fromhex(FIXTURES['pyezvizapi_mpeg_ps_h264']['hex']))
        self.assertEqual(frames[0].codec, 'hevc')  # the IMKH codec wins over a missing PSM

    def test_apache_attribution(self):
        here = Path(__file__).resolve().parents[1]; revision = '57be4a4fd27bbd50237cf7ceeecd2d9c2f34f772'
        head = runtime_source('camera_native_stream_header.py').read_text(encoding='utf-8')[:1500]
        self.assertTrue(head.startswith('# SPDX-License-Identifier: Apache-2.0'))
        self.assertIn(revision, head); self.assertIn('third_party/pyezvizapi/NOTICE', head)
        notice = (here / 'third_party' / 'pyezvizapi' / 'NOTICE').read_text(encoding='utf-8')
        third = (here / 'THIRD_PARTY.md').read_text(encoding='utf-8')
        for text in (notice, third):
            self.assertIn('camera_native_stream_header.py', text); self.assertIn(revision, text)
        self.assertIn('pyEzvizApi', FIXTURES['_comment']); self.assertIn(revision, FIXTURES['_comment'])

    def test_idmx_records(self):
        item = FIXTURES['pyezvizapi_x80_idmx_hevc']; data = bytes.fromhex(item['hex'])
        self.assertEqual(len(data), 69); self.assertEqual(hashlib.sha256(data).hexdigest(), PYEZVIZ_IDMX_SHA256)
        records, consumed = header.iter_idmx_records(data)
        self.assertEqual((len(records), consumed), (3, 69))
        records, consumed = header.iter_idmx_records(data[:-1]); self.assertEqual((len(records), consumed), (2, 42))
        shim = struct.pack('<I', 18) + b'\x0d' + records[0].rtp
        self.assertTrue(header.iter_idmx_records(shim)[0][0].shimmed)
        for bad in (struct.pack('<I', 5) + bytes(5), struct.pack('<I', 17) + b'\x80' + bytes(16),
                    struct.pack('<I', 1 << 30)):
            with self.assertRaises(header.StreamHeaderError):
                header.iter_idmx_records(bad)


if __name__ == '__main__':
    unittest.main()
