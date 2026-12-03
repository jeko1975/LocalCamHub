# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""camera_native_rtp on synthetic golden fixtures and a loopback TCP peer.
Never a camera, never the DLL."""
import json
from pathlib import Path
import socket
import struct
import threading
import unittest

from localcamhub_app.cameras.hikvision import camera_native_rtp as rtp
from localcamhub_app.cameras.hikvision import camera_native_stream_remux as remux

FIXTURES = json.loads((Path(__file__).resolve().parent / 'fixtures' / 'test_stream_remux_fixtures.json').read_text(encoding='utf-8'))
# Expected Annex-B asserted by pyEzvizApi tests/streaming/test_stream_conformance.py @ 57be4a4f (PR #287).
X80_EXPECTED_ANNEXB = b'\0\0\0\1\x40\x01vps' b'\0\0\0\1\x42\x01sps' b'\0\0\0\1\x26\x01idr-frame'


def run(depacketizer, packets):
    units = []
    for packet in packets:
        units += depacketizer.feed(rtp.parse_rtp(packet) if isinstance(packet, bytes) else packet)
    return units + depacketizer.flush()


def units_summary(units):
    return [{'timestamp': u.timestamp, 'complete': u.complete, 'key': u.key(), 'annexb_hex': u.annexb().hex()} for u in units]


class Header(unittest.TestCase):
    def test_fields_csrc_extension_padding(self):
        raw = (struct.pack('!BBHII', 0x80 | 0x20 | 0x10 | 2, 0x80 | 96, 65535, 0xFFFFFFFF, 7) + struct.pack('!II', 1, 2)
               + struct.pack('!HH', 0xBEDE, 1) + b'extn' + b'payload' + b'\0\0\3')
        packet = rtp.parse_rtp(raw)
        self.assertEqual((packet.payload_type, packet.marker, packet.sequence, packet.timestamp, packet.ssrc), (96, True, 65535, 0xFFFFFFFF, 7))
        self.assertEqual((packet.csrc, packet.extension_profile, packet.extension, packet.payload), ((1, 2), 0xBEDE, b'extn', b'payload'))
        self.assertEqual(rtp.parse_rtp(rtp.build_rtp(8, 1, 2, b'ab', padding=4)).payload, b'ab')

    def test_refusals(self):
        good = rtp.build_rtp(96, 1, 2, b'x')
        for bad in (good[:11], b'\x40' + good[1:], b'\x81' + good[1:], b'\x90' + good[1:12] + b'\0\0\0\5',
                    b'\xa0' + good[1:12] + b'\0', b'\xa0' + good[1:12] + b'\x09', bytes(70000)):
            with self.assertRaises(rtp.RtpError):
                rtp.parse_rtp(bad)


class Golden(unittest.TestCase):
    def test_h264_stap_fu_single(self):
        item = FIXTURES['rtp_h264']
        self.assertEqual(units_summary(run(rtp.H264Depacketizer(), [bytes.fromhex(p) for p in item['packets_hex']])), item['expected_units'])

    def test_h265_ap_fu(self):
        item = FIXTURES['rtp_h265']
        self.assertEqual(units_summary(run(rtp.H265Depacketizer(), [bytes.fromhex(p) for p in item['packets_hex']])), item['expected_units'])

    def test_pyezvizapi_x80_idmx_fixture(self):
        item = FIXTURES['pyezvizapi_x80_idmx_hevc']
        codec, units = rtp.idmx_access_units(bytes.fromhex(item['hex']))
        self.assertEqual(codec, 'hevc'); self.assertEqual(len(units), 1); self.assertTrue(units[0].complete)
        self.assertEqual(units[0].annexb(), X80_EXPECTED_ANNEXB); self.assertEqual(units[0].annexb().hex(), item['expected_annexb_hex'])
        with self.assertRaises(rtp.RtpError):
            rtp.idmx_access_units(bytes.fromhex(item['hex'])[:-1])

    def test_aac_hbr(self):
        item = FIXTURES['rtp_aac_hbr']
        aac = rtp.Rfc3640AacDepacketizer(sample_rate=item['sample_rate'], channels=item['channels'])
        got = [{'timestamp': t, 'adts_hex': aac.adts(u).hex()} for t, u in aac.feed(rtp.parse_rtp(bytes.fromhex(item['packet_hex'])))]
        self.assertEqual(got, item['expected'])

    def test_interleaved(self):
        item = FIXTURES['interleaved']; data = bytes.fromhex(item['hex'])
        expected = [['rtsp', item['expected'][0][1]], ['rtp', 0, item['expected'][1][2]], ['rtp', 1, item['expected'][2][2]]]
        for size in (1, 5, len(data)):
            reader = rtp.InterleavedReader(); records = []
            for i in range(0, len(data), size):
                records += reader.feed(data[i:i + size])
            self.assertEqual([[r[0], r[1].hex()] if r[0] == 'rtsp' else [r[0], r[1], r[2].hex()] for r in records], expected)
        for bad in (b'GET / HTTP/1.0\r\n\r\n', b'RTSP/1.0 200 OK\r\nContent-Length: x\r\n\r\n'):
            with self.assertRaises(rtp.RtpError):
                rtp.InterleavedReader().feed(bad)
        with self.assertRaises(rtp.RtpError):
            rtp.InterleavedReader(max_pending=10).feed(bytes(11))


class Loss(unittest.TestCase):
    def packets(self):
        return [bytes.fromhex(p) for p in FIXTURES['rtp_h264']['packets_hex']]

    def test_lost_fragment_marks_the_unit_incomplete(self):
        packets = self.packets(); del packets[2]  # middle FU-A
        dep = rtp.H264Depacketizer(); units = run(dep, packets)
        self.assertFalse(units[0].complete); self.assertEqual([n[0] & 0x1F for n in units[0].nals], [7, 8])
        self.assertTrue(units[1].complete); self.assertEqual(dep.tracker.lost, 1); self.assertEqual(dep.dropped_fragments, 1)

    def test_duplicates_and_late_packets_are_ignored(self):
        packets = self.packets()
        units = run(rtp.H264Depacketizer(), [packets[0], packets[0], packets[1], packets[2], packets[3], packets[1], packets[4]])
        self.assertEqual(units_summary(units), FIXTURES['rtp_h264']['expected_units'])

    def test_lost_marker_closed_by_the_next_timestamp(self):
        packets = self.packets(); last = rtp.parse_rtp(packets[3])
        unmarked = rtp.build_rtp(96, last.sequence, last.timestamp, last.payload)
        units = run(rtp.H264Depacketizer(), packets[:3] + [unmarked, packets[4]])
        self.assertEqual(len(units), 2); self.assertTrue(units[0].complete); self.assertFalse(units[0].marker)

    def test_sequence_wrap(self):
        tracker = rtp.SequenceTracker()
        self.assertEqual([tracker.update(s) for s in (65534, 65535, 0, 3, 2, 3)], ['first', 'next', 'next', 'gap', 'late', 'duplicate'])
        self.assertEqual(tracker.lost, 2)

    def test_unsupported_packetizations(self):
        for payload in (b'\x19ab', b'\x1aab', b'\x1bab', b'\x1dab', b'\x9cab', b'\x7c\xc5x'):
            with self.assertRaises(rtp.RtpError):
                rtp.H264Depacketizer().feed(rtp.parse_rtp(rtp.build_rtp(96, 1, 1, payload)))
        for payload in (bytes((50 << 1, 1)) + b'x', b'\x80\x01x', bytes((49 << 1, 1, 0xC0)) + b'x'):
            with self.assertRaises(rtp.RtpError):
                rtp.H265Depacketizer().feed(rtp.parse_rtp(rtp.build_rtp(96, 1, 1, payload)))

    def test_aac_refusals(self):
        for payload in (b'\0', struct.pack('!HH', 16, 50 << 3) + bytes(10), struct.pack('!HH', 16, (2 << 3) | 1) + b'ab',
                        struct.pack('!HH', 15, 2 << 3) + b'ab', struct.pack('!HH', 16, 2 << 3) + b'abc'):
            with self.assertRaises(rtp.RtpError):
                rtp.Rfc3640AacDepacketizer(sample_rate=8000, channels=1).feed(rtp.parse_rtp(rtp.build_rtp(97, 1, 1, payload)))
        with self.assertRaises(rtp.RtpError):
            rtp.Rfc3640AacDepacketizer(sample_rate=8000, channels=1, size_length=6, index_length=2)


class PsCarriage(unittest.TestCase):
    def test_ps_over_rtp_and_resync_after_loss(self):
        data = bytes.fromhex(FIXTURES['ps_full_syntax']['hex'])
        payloads = [data[i:i + 50] for i in range(0, len(data), 50)]
        packets = [rtp.parse_rtp(rtp.build_rtp(96, 10 + n, 0, p)) for n, p in enumerate(payloads)]
        carrier = rtp.PsOverRtp(); pes = []
        for packet in packets:
            pes += carrier.feed(packet)
        self.assertEqual([p.payload for p in pes], [p.payload for p in remux.PsParser().feed(data)])
        carrier = rtp.PsOverRtp(); pes = []
        for packet in packets[:2] + packets[3:]:
            pes += carrier.feed(packet)
        self.assertEqual(carrier.resyncs, 1); self.assertLess(len(pes), 9)

    def test_rtp_units_remuxed_to_ps(self):
        units = run(rtp.H264Depacketizer(), [bytes.fromhex(p) for p in FIXTURES['rtp_h264']['packets_hex']])
        to_ps = rtp.RtpToPs('h264', 'g711a')
        stream = to_ps.video(units[0]) + to_ps.audio_frame(8000, b'\xd5' * 160) + to_ps.video(units[1]) + remux.PsMuxer.end()
        frames = remux.demux_frames(stream)
        self.assertEqual([(f.kind, f.pts, f.frame_type) for f in frames], [('video', 90000, 'I'), ('audio', 90000, None), ('video', 93600, 'P')])
        self.assertEqual(frames[0].data, units[0].annexb())

    def test_timestamp_wrap_is_extended(self):
        to_ps = rtp.RtpToPs('h264'); unit = rtp.AccessUnit('h264', 0xFFFFF000, [b'\x65\x88'])
        first = remux.demux_frames(to_ps.video(unit))[0].pts
        unit = rtp.AccessUnit('h264', 0x00000E10, [b'\x41\x9a'])
        second = remux.demux_frames(to_ps.video(unit))[0].pts
        self.assertEqual(second - first, 0x1000 + 0xE10)


class Loopback(unittest.TestCase):
    def test_interleaved_tcp_peer_to_frames(self):
        """A loopback RTSP-like peer sends a response and interleaved RTP; the client side
        reads the socket, depacketizes and remuxes to PS frames."""
        packets = [bytes.fromhex(p) for p in FIXTURES['rtp_h264']['packets_hex']]
        wire = b'RTSP/1.0 200 OK\r\nCSeq: 4\r\nSession: 1\r\n\r\n' + b''.join(rtp.interleave(0, p) for p in packets)
        server = socket.socket(); server.bind(('127.0.0.1', 0)); server.listen(1)
        def serve():
            conn, _ = server.accept()
            with conn:
                for i in range(0, len(wire), 7):
                    conn.sendall(wire[i:i + 7])
        thread = threading.Thread(target=serve, daemon=True); thread.start()
        reader = rtp.InterleavedReader(); dep = rtp.H264Depacketizer(); to_ps = rtp.RtpToPs('h264'); ps = b''; texts = []
        with socket.create_connection(server.getsockname(), timeout=5) as sock:
            while chunk := sock.recv(64):
                for record in reader.feed(chunk):
                    if record[0] == 'rtsp':
                        texts.append(record[1])
                    elif record[1] == 0:
                        for unit in dep.feed(rtp.parse_rtp(record[2])):
                            ps += to_ps.video(unit)
        thread.join(5); server.close()
        self.assertEqual(len(texts), 1)
        frames = remux.demux_frames(ps)
        self.assertEqual([(f.pts, f.frame_type) for f in frames], [(90000, 'I'), (93600, 'P')])
        self.assertEqual([f.data.hex() for f in frames], [u['annexb_hex'] for u in FIXTURES['rtp_h264']['expected_units']])


if __name__ == '__main__':
    unittest.main()
