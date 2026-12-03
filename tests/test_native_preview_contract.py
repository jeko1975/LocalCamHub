# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""camera_native_preview against requests captured from the original SDK on a synthetic peer.

The fixture comes from tools/preview_sdk_capture.py (HCNetSDK V6.1.9.4, loopback only,
synthetic inputs). Compared: command word, family word, size, tail and bytes 30:32.
Not compared (by design): the auth word and bytes 24:30, where the SDK puts the
bench PC's MAC; neither is recorded in the fixture. Pure: no socket, no DLL.
"""
import json
from pathlib import Path
import unittest
from localcamhub_app.cameras.hikvision import camera_native as native
from localcamhub_app.cameras.hikvision import camera_native_preview as preview

FIXTURE = Path(__file__).resolve().parent / 'fixtures' / 'test_preview_sdk_capture_fixtures.json'


def device():
    session = native.Session({'host': '192.0.2.55', 'username': 'synthetic', 'password': 'synthetic-only'})
    session.session_id = b'\1\2\3\4'; session.seed = 12345678; session.key = b'0123456789abcdef'
    session.local_ip = bytes((1, 0, 0, 127))
    return session


def view(packet):
    return {'command': int.from_bytes(packet[12:16], 'big'), 'family': int.from_bytes(packet[4:8], 'big'), 'size': len(packet),
            'channel_30_32': int.from_bytes(packet[30:32], 'big'), 'tail_hex': packet[32:].hex()}


def strip(request):
    return {k: request[k] for k in ('command', 'family', 'size', 'channel_30_32', 'tail_hex')}


@unittest.skipUnless(FIXTURE.is_file(), 'SDK fixture not captured (run tools/preview_sdk_capture.py).')
class Contract(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.data = json.loads(FIXTURE.read_text(encoding='utf-8'))

    def test_open_serializer_matches_sdk(self):
        tcp = [case for case in self.data['open'] if case['link_mode'] == 0]
        self.assertGreaterEqual(len(tcp), 7)
        for case in tcp:
            with self.subTest(case={k: case[k] for k in ('channel', 'stream_type', 'passback_record')}):
                info = preview.PreviewInfo(case['channel'], case['stream_type'], 0, case['passback_record'])
                self.assertEqual([strip(r) for r in case['requests']], [view(preview.open_packet(device(), info))])
                self.assertTrue(case['handle_ok'])

    def test_udp_open_is_not_offered(self):
        udp = [case for case in self.data['open'] if case['link_mode'] == 1]
        self.assertEqual([r['command'] for case in udp for r in case['requests']], [preview.OPEN_UDP])
        with self.assertRaises(preview.PreviewNotSent):
            preview.PreviewInfo(1, 0, 1)

    def test_open_reply_outcomes_match_measured_sdk_errors(self):
        for case in self.data['open_replies']:
            with self.subTest(reply=case['reply']):
                if case['handle_ok']:
                    self.assertIn(case['reply'], ('ack_1', 'ack_29'))
                elif case['reply'] == 'close':
                    self.assertEqual(case['sdk_error'], preview.MEASURED_SDK_ERRORS['closed'])
                else:
                    status = int.from_bytes(bytes.fromhex(case['reply_hex'])[8:12], 'big')
                    self.assertEqual(case['sdk_error'], preview.MEASURED_SDK_ERRORS[status])

    def test_stream_heartbeat_and_stop(self):
        stream = self.data['stream']
        self.assertEqual(stream['callback_types'], [preview.NET_DVR_STREAMDATA])
        self.assertTrue(stream['received_is_prefix_of_sent'])
        self.assertEqual(stream['first_callbacks_hex'][:2], stream['sent_chunks_hex'][:2])
        beats = [r for r in stream['requests'] if r['command'] == preview.HEARTBEAT]
        self.assertGreaterEqual(len(beats), 2)
        for beat in beats:
            self.assertEqual(strip(beat), view(preview.heartbeat_packet(device())))
        gaps = [b['t'] - a['t'] for a, b in zip(beats, beats[1:])] + [beats[0]['t']]
        self.assertTrue(all(abs(gap - preview.HEARTBEAT_SECONDS) < .5 for gap in gaps), gaps)
        # StopRealPlay: no packet after the last heartbeat, socket closed promptly.
        self.assertEqual({r['command'] for r in stream['requests']}, {preview.OPEN_TCP, preview.HEARTBEAT})
        self.assertIsNotNone(stream['connection_closed_after_stop_s']); self.assertLess(stream['connection_closed_after_stop_s'], 1)
        self.assertNotIn(preview.NET_DVR_SYSHEAD, [kind for kind, _ in self.data['late_callback']['deliveries']])

    def test_key_frame_serializer_and_outcomes(self):
        for case in self.data['key_frame']:
            with self.subTest(function=case['function'], channel=case['channel'], reply=case['reply']):
                sub = case['function'].endswith('Sub')
                packet = device().command(preview.KEYFRAME_SUB if sub else preview.KEYFRAME_MAIN, preview.keyframe_tail(case['channel']))
                self.assertEqual([strip(r) for r in case['requests']], [view(packet)])
                expected = {'ack_1': (True, 0), 'status0': (False, 9), 'status2': (False, 2), 'close': (False, 9)}[case['reply']]
                self.assertEqual((case['ok'], case['sdk_error']), expected)
        self.assertEqual(preview.MEASURED_SDK_ERRORS[0], 9); self.assertEqual(preview.MEASURED_SDK_ERRORS[2], 2)

    def test_jpeg_serializer_and_body(self):
        for case in self.data['jpeg']:
            with self.subTest(case={k: case[k] for k in ('channel', 'pic_size', 'pic_quality', 'reply')}):
                packet = device().command(preview.JPEG_COMMAND, preview.jpeg_tail(case['channel'], case['pic_size'], case['pic_quality']))
                self.assertEqual([strip(r) for r in case['requests']], [view(packet)])
                if case['reply'] == 'jpeg_body':
                    self.assertTrue(case['ok'] and case['returned_equals_reply_body'])
        picture = bytes.fromhex(self.data['synthetic_jpeg_hex'])
        self.assertEqual(preview._decoded_jpeg(picture), picture)
        # The SDK returned TRUE with zero bytes for an empty ACK; the native candidate refuses it.
        self.assertTrue(any(c['reply'] == 'empty_ack' and c['ok'] and c['returned'] == 0 for c in self.data['jpeg']))
        with self.assertRaises(preview.PreviewUncertain):
            preview._decoded_jpeg(b'')


if __name__ == '__main__':
    unittest.main()
