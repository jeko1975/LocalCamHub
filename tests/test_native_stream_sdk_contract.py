# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Stream remux/RTP modules against what the original SDK handed to its callbacks.

Fixtures: test_stream_sdk_fixtures.json (tools/stream_sdk_capture.py, HCNetSDK V6.1.9.4,
loopback fake devices, synthetic streams only). The DLL is never loaded here; the
native preview runs against the loopback fake camera of test_native_preview."""
import json
from pathlib import Path
import threading
import unittest
from unittest.mock import patch

from localcamhub_app.cameras.hikvision import camera_native_preview as preview
from localcamhub_app.cameras.hikvision import camera_native_rtp as rtp
from localcamhub_app.cameras.hikvision import camera_native_stream_header as header
from localcamhub_app.cameras.hikvision import camera_native_stream_remux as remux
from test_native_preview import Base, PreviewCamera

SDK = json.loads((Path(__file__).resolve().parent / 'fixtures' / 'test_stream_sdk_fixtures.json').read_text(encoding='utf-8'))


def frames_of_chunks(chunks):
    """Remux the bytes exactly as a data callback received them (IMKH split off first)."""
    parser = remux.PsParser(); assembler = remux.FrameAssembler(); prefix = b''; frames = []; codec = None
    for chunk in chunks:
        if prefix is not None:
            prefix += chunk
            if len(prefix) < header.IMKH_SIZE and header.IMKH_MAGIC.startswith(prefix[:4]):
                continue
            if prefix[:4] == header.IMKH_MAGIC:
                try:  # 40 bytes split off like camera_native_preview; the codec only from a v1.1 header
                    codec = header.VIDEO_CODECS.get(header.parse_imkh(prefix[:40]).video_codec_code)
                except header.StreamHeaderError:
                    codec = None
                chunk = prefix[40:]
            else:
                chunk = prefix
            prefix = None; assembler.video_codec = codec
        for pes in parser.feed(chunk):
            frames += assembler.feed(pes)
    return frames + assembler.flush()


def key(frames):
    return [(f.kind, f.pts, f.frame_type, f.sdk_packet_type, f.data) for f in frames]


class SdkDataCallback(unittest.TestCase):
    def test_sdk_delivers_the_sent_bytes_verbatim_in_its_own_chunks(self):
        for name, case in SDK['es_preview'].items():
            with self.subTest(name):
                delivered = [bytes.fromhex(data) for kind, data in case['data_callbacks']]
                self.assertEqual({kind for kind, _ in case['data_callbacks']}, {preview.NET_DVR_STREAMDATA})
                self.assertEqual(b''.join(delivered), b''.join(bytes.fromhex(h) for h in case['sent_hex']))

    def test_remux_of_sdk_chunks_equals_remux_of_the_sent_stream(self):
        for name, case in SDK['es_preview'].items():
            with self.subTest(name):
                delivered = [bytes.fromhex(data) for _, data in case['data_callbacks']]
                sent = [bytes.fromhex(h) for h in case['sent_hex']]
                self.assertEqual(key(frames_of_chunks(delivered)), key(frames_of_chunks(sent)))
                self.assertEqual(key(frames_of_chunks(delivered)), key(frames_of_chunks([b''.join(sent)])))

    def test_earlier_preview_bench_stream(self):
        """test_preview_sdk_capture_fixtures.json: the PS chunks the SDK delivered parse here."""
        earlier = json.loads((Path(__file__).resolve().parent / 'fixtures' / 'test_preview_sdk_capture_fixtures.json').read_text(encoding='utf-8'))
        chunks = [bytes.fromhex(h) for h in earlier['stream']['first_callbacks_hex']]
        frames = frames_of_chunks(chunks)
        self.assertEqual(len(frames), 3); self.assertEqual({(f.kind, f.pts, f.data) for f in frames}, {('video', 0, b'\0\0\0\1\x65')})

    def test_frame_assembler_accepts_the_existing_psdemuxer_packets(self):
        """The proposed set_es_callback(frames=True) feeds PsDemuxer EsPackets to FrameAssembler."""
        from localcamhub_app.cameras.hikvision import camera_native_preview_client as client
        case = SDK['es_preview']['synthetic_h264_g711']; sent = [bytes.fromhex(h) for h in case['sent_hex']]
        demuxer = client.PsDemuxer(); assembler = remux.FrameAssembler(video_codec='h264'); frames = []
        for chunk in [client.strip_imkh(sent[0])] + sent[1:]:
            for packet in demuxer.feed(chunk):
                frames += assembler.feed(packet)
        self.assertEqual(key(frames + assembler.flush()), key(frames_of_chunks(sent)))

    def test_synthetic_stream_frames(self):
        case = SDK['es_preview']['synthetic_h264_g711']
        frames = frames_of_chunks([bytes.fromhex(d) for _, d in case['data_callbacks']])
        video = [f for f in frames if f.kind == 'video']; audio = [f for f in frames if f.kind == 'audio']
        self.assertEqual(len(video), 12); self.assertEqual(len(audio), 12)
        self.assertEqual([f.frame_type for f in video], ['I'] + ['P'] * 5 + ['I'] + ['P'] * 5)
        self.assertEqual([f.pts for f in video], [3600 * (n + 1) for n in range(12)])
        self.assertEqual({f.codec for f in audio}, {'g711a'}); self.assertEqual({f.codec for f in video}, {'h264'})

    def test_sdk_es_callback_produced_nothing_on_the_bench(self):
        """Recorded fact, not an equivalence: SetESRealPlayCallBack returned TRUE but the SDK
        handed no NET_DVR_PACKET_INFO_EX for these synthetic streams, with or without a play
        window, so the frame aggregation here is NOT SDK-compared."""
        for case in SDK['es_preview'].values():
            self.assertEqual(case['set_es'], [1, 0]); self.assertEqual(case['es_callbacks'], [])
        self.assertEqual(SDK['es_window']['set_es'], [1, 0]); self.assertEqual(SDK['es_window']['es_callbacks'], [])


class SdkRtspDataPlane(unittest.TestCase):
    def test_standard_callback_accepted_but_nothing_delivered(self):
        cases = {k: v for k, v in SDK['rtsp_data_plane'].items() if k != 'sent_rtp_hex'}
        self.assertGreaterEqual(len(cases), 14)
        for name, case in cases.items():
            with self.subTest(name):
                self.assertTrue(case['handle_ok']); self.assertEqual(case['set_standard'], [1, 0, 1, 0])
                self.assertEqual(case['rtsp_methods'], ['DESCRIBE', 'SETUP', 'PLAY', 'TEARDOWN'])
                self.assertEqual(case['data_connection'][0], ['greeting', '00bc614e'])
                self.assertEqual((case['data_callbacks'], case['standard_callbacks'], case['standard_ex_callbacks']), ([], [], []))

    def test_the_rtp_sent_to_the_sdk_depacketizes_to_the_same_frames(self):
        """The RTP the bench offered the SDK (H.264 RFC 6184 and PS-in-RTP) decodes here to the
        frames of the PS stream it was generated from."""
        sent = SDK['rtsp_data_plane']['sent_rtp_hex']
        units = []; dep = rtp.H264Depacketizer()
        for packet in sent['h264']:
            units += dep.feed(rtp.parse_rtp(bytes.fromhex(packet)))
        units += dep.flush()
        carrier = rtp.PsOverRtp(); assembler = remux.FrameAssembler(); frames = []
        for packet in sent['ps']:
            for pes in carrier.feed(rtp.parse_rtp(bytes.fromhex(packet))):
                frames += assembler.feed(pes)
        frames += assembler.flush()
        video = [f for f in frames if f.kind == 'video']
        self.assertEqual(len(units), 8); self.assertEqual(len(video), 8)
        self.assertEqual([u.annexb() for u in units], [f.data for f in video])
        self.assertEqual([u.timestamp for u in units], [f.pts for f in video])
        self.assertEqual([u.key() for u in units], [f.frame_type == 'I' for f in video])


class NativePreviewLoopback(Base):
    def test_native_preview_chunks_remux_like_the_sdk_chunks(self):
        """camera_native_preview.RealPlay on the loopback fake camera, fed the same synthetic
        stream the SDK received; its data-callback chunks give the frames the SDK chunks give."""
        case = SDK['es_preview']['synthetic_h264_g711']; sent = [bytes.fromhex(h) for h in case['sent_hex']]
        got = []; done = threading.Event(); total = sum(map(len, sent))
        def callback(handle, kind, data, user):
            got.append(data)
            if sum(map(len, got)) >= total:
                done.set()
        with PreviewCamera(stream=[x for chunk in sent for x in (.01, chunk)]) as camera:
            device = self.session(camera)
            with patch('localcamhub_app.cameras.sd_recordings_sdk.library', side_effect=AssertionError('SDK')):
                handle = preview.real_play(device, 1, callback=callback)
                self.assertTrue(done.wait(5)); handle.stop()
        sdk_frames = frames_of_chunks([bytes.fromhex(d) for _, d in case['data_callbacks']])
        self.assertEqual(key(frames_of_chunks(got)), key(sdk_frames))
        self.assertEqual(header.parse_imkh(handle.header), header.parse_imkh(sent[0]))


if __name__ == '__main__':
    unittest.main()
