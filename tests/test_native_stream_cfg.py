# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""NET_DVR_GET_STREAM_ATTACHINFO_CFG against the SDK capture (section 'stream_attach_info' of
test_rest_functions_sdk_fixtures.json, recorded by tools/rest_functions_sdk_capture.py from
HCNetSDK V6.1.9.4 on a loopback fake device with synthetic replies, 2026-12-01). These tests
never load the DLL."""
import hashlib
import json
from pathlib import Path
import struct
import sys
import unittest

from localcamhub_app.cameras.hikvision import camera_native_stream_cfg as stream_cfg

ROOT = Path(__file__).resolve().parents[1]
FIXTURE_DIR = Path(__file__).resolve().parent / 'fixtures'
sys.path.insert(0, str(ROOT / 'tools'))
import rest_functions_sdk_capture as capture  # noqa: E402

SECTION = json.loads((FIXTURE_DIR / 'test_rest_functions_sdk_fixtures.json').read_text(encoding='utf-8'))['sections']['stream_attach_info']


class FakeDevice:
    def command(self, number, tail=b''):
        return struct.pack('!4I', 32 + len(tail), 0x63000000, 0, number) + bytes(16) + tail


class StreamAttachInfo(unittest.TestCase):
    def test_views_and_errors_match_the_sdk(self):
        cases = capture.stream_attach_info_cases()
        self.assertEqual(sorted(cases), sorted(SECTION['cases']))
        for label, (status, body) in cases.items():
            row = SECTION['cases'][label]
            with self.subTest(case=label):
                if row['ok']:
                    view = stream_cfg.stream_attach_info_view(status, body)
                    self.assertEqual(view.hex() + 'ee' * 8, row['out_hex']); self.assertEqual(row['returned'], 132)
                else:
                    with self.assertRaises(stream_cfg.StreamConfigError) as caught:
                        stream_cfg.stream_attach_info_view(status, body)
                    self.assertEqual(caught.exception.sdk_error, row['error'])
                    self.assertEqual(row['out_hex'], 'ee' * 140)  # nothing written on a refusal

    def test_requests_match_the_sdk(self):
        for channel, packets in SECTION['requests'].items():
            packet = stream_cfg.stream_attach_info_request(FakeDevice(), int(channel))
            self.assertEqual(packets, [{'size': len(packet), 'family': struct.unpack_from('!I', packet, 4)[0],
                                        'bytes30_32': packet[30:32].hex(), 'tail_hex': packet[32:].hex()}])

    def test_unmeasured_and_bad_inputs(self):
        with self.assertRaises(stream_cfg.bulk.NotMeasured):
            stream_cfg.stream_attach_info_view(1, b'\0')
        for bad in (-1, 1 << 32, '1'):
            with self.assertRaises(stream_cfg.StreamConfigError):
                stream_cfg.stream_attach_info_request(FakeDevice(), bad)


START = json.loads((FIXTURE_DIR / 'test_rest_functions_sdk_fixtures.json').read_text(encoding='utf-8'))['sections']['start_video_audio']['cases']
STATUS_OF = {'ack': (1, b''), 's0': (0, b''), 's2': (2, b''), 's13': (13, b''), 's23': (23, b''), 'body8': (1, bytes(8))}


class StartVideoAudio(unittest.TestCase):
    def test_requests_match_the_sdk(self):
        cases = capture.start_video_audio_cases()
        self.assertEqual(sorted(cases), sorted(START))
        for label, (structure, _reply) in cases.items():
            with self.subTest(case=label):
                packet = stream_cfg.start_video_audio_request(FakeDevice(), structure)
                self.assertEqual(START[label]['requests'], [{
                    'size': len(packet), 'family': struct.unpack_from('!I', packet, 4)[0], 'bytes30_32': packet[30:32].hex(),
                    'tail_sha256': hashlib.sha256(packet[32:]).hexdigest(), 'tail_head_hex': packet[32:80].hex()}])

    def test_results_match_the_sdk(self):
        for label, (_structure, reply) in capture.start_video_audio_cases().items():
            row = START[label]
            with self.subTest(case=label):
                if reply in STATUS_OF:
                    status, body = STATUS_OF[reply]
                    if row['ok']:
                        self.assertTrue(stream_cfg.start_video_audio_result(status, body))
                    else:
                        with self.assertRaises(stream_cfg.StreamConfigError) as caught:
                            stream_cfg.start_video_audio_result(status, body)
                        self.assertEqual(caught.exception.sdk_error, row['error'])
                else:  # closed connection (SDK 9) / no answer (SDK 10): uncertain natively, never retried
                    self.assertEqual(row['error'], {'close': 9, 'none': 10}[reply])

    def test_guards(self):
        with self.assertRaises(stream_cfg.bulk.OptInRequired):
            stream_cfg.set_start_video_audio(FakeDevice(), bytes(64))
        for size in (0, 4, 16, 43, 65537):  # below 44 the SDK crashed or refused
            with self.assertRaises(stream_cfg.bulk.NotMeasured):
                stream_cfg.start_video_audio_tail(bytes(size))


if __name__ == '__main__':
    unittest.main()
