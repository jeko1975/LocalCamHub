# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Voice talk lifecycle tests: loopback TCP fake peer + SDK-captured wire fixtures.
No DLL, no camera, no audio device, no audio emission."""
from contextlib import contextmanager
import json
from pathlib import Path
import socket
import struct
import threading
import time
import unittest
import audio_codec_test_support as vectors
from localcamhub_app.cameras.hikvision import camera_native as protocol
from localcamhub_app.cameras.hikvision import camera_native_aac as aac
from localcamhub_app.cameras.hikvision import camera_native_audio as g711
from localcamhub_app.cameras.hikvision import camera_native_g726 as g726
from localcamhub_app.cameras.hikvision import camera_native_voicetalk as talk

FIXTURES = json.loads((Path(__file__).resolve().parent / 'fixtures' / 'test_audio_codec_sdk_fixtures.json').read_text(encoding='utf-8'))
VOICE = {item['name']: item for item in FIXTURES['voice']['scenarios']}
CODE = {'mulaw': (1, 5), 'alaw': (2, 5), 'g726': (6, 5), 'g722': (0, 1), 'aac': (7, 1)}


def adts(payload=b'\x21\x00'):
    size = 7 + len(payload)
    header = bytes([0xFF, 0xF1, (1 << 6) | (8 << 2), (1 << 6) | ((size >> 11) & 3),
                    (size >> 3) & 0xFF, ((size & 7) << 5) | 0x1F, 0xFC])
    return header + payload


def _exact(conn, count):
    data = bytearray()
    while len(data) < count:
        chunk = conn.recv(count - len(data))
        if not chunk:
            return None
        data.extend(chunk)
    return bytes(data)


class Peer:
    """Loopback fake camera: GET 0x110044 reply, voice start ACK, pushed blocks,
    then records the client stream until the client closes."""
    def __init__(self, codec='mulaw', pushes=(), get_status=1, start_reply=None, chunked=False):
        self.codec, self.pushes, self.get_status = codec, list(pushes), get_status
        self.start_reply = start_reply if start_reply is not None else struct.pack('!4I', 16, 1, 1, 0)
        self.chunked = chunked
        self.requests, self.streams, self.connections = [], [], 0
        self.listener = socket.socket(); self.listener.bind(('127.0.0.1', 0)); self.listener.listen(8)
        self.port = self.listener.getsockname()[1]
        self.done = threading.Event()
        threading.Thread(target=self._accept, daemon=True).start()

    def _accept(self):
        while True:
            try:
                conn, _ = self.listener.accept()
            except OSError:
                return
            self.connections += 1
            threading.Thread(target=self._serve, args=(conn,), daemon=True).start()

    def _serve(self, conn):
        conn.settimeout(5)
        try:
            head = _exact(conn, 16)
            if head is None:
                return
            packet = head + _exact(conn, struct.unpack_from('!I', head)[0] - 16)
            command = struct.unpack_from('!I', packet, 12)[0]
            self.requests.append(packet)
            if command == talk.GET_COMPRESSION:
                code, rate = CODE[self.codec]
                body = bytes([code, rate, 3, 0, 0, 0, 0, 1])
                conn.sendall(struct.pack('!4I', 16 + len(body), 1, self.get_status, 0) + body)
                return
            conn.sendall(self.start_reply)
            for chunk in self.pushes:
                if self.chunked:
                    for i in range(0, len(chunk), 3):
                        conn.sendall(chunk[i:i + 3]); time.sleep(.001)
                else:
                    conn.sendall(chunk)
            data = bytearray()
            try:
                while True:
                    chunk = conn.recv(65536)
                    if not chunk:
                        break
                    data.extend(chunk)
            except OSError:
                pass
            self.streams.append(bytes(data))
        finally:
            conn.close()
            self.done.set()

    def close(self):
        self.listener.close()


class LoopbackDevice:
    """camera_native.Session shape over a real loopback socket and real Wire."""
    def __init__(self, port):
        self.port, self.opened, self.closed = port, 0, 0

    def command(self, number, tail=b''):
        body = bytes(4) + b'\1\2\3\4' + bytes(8) + tail
        return protocol.Session.packet(0x63000000, number, body)

    @contextmanager
    def wire(self, idle=8):
        wire = protocol.Wire.__new__(protocol.Wire)
        wire.deadline = time.monotonic() + 30; wire.stop = None; wire.idle = idle
        wire.last = time.monotonic(); wire.on_tick = None
        wire.sock = socket.create_connection(('127.0.0.1', self.port), timeout=5); wire.sock.settimeout(1)
        self.opened += 1
        try:
            yield wire
        finally:
            wire.close(); self.closed += 1


def wait_streams(peer, count=1):
    for _ in range(300):
        if len(peer.streams) >= count:
            return
        time.sleep(.01)


def run(codec, *, channel=1, legacy=False, pushes=(), sends=(), receive=0, **peer_options):
    peer = Peer(codec, pushes, **peer_options)
    device = LoopbackDevice(peer.port)
    received = []
    try:
        session = talk.VoiceTalk(device, channel, legacy=legacy, callback=lambda f, p: received.append((f, p)),
                                 _allow_audio_output=True)
        with session:
            if receive:
                session.receive(receive)
            for payload in sends:
                session.send(payload)
        wait_streams(peer)
    finally:
        peer.close()
    return peer, device, session, received


class Serializers(unittest.TestCase):
    def test_start_and_get_tails_match_sdk_capture(self):
        for name, scenario in VOICE.items():
            with self.subTest(name):
                get, start = scenario['requests']
                channel = scenario['voice_channel'] or 1
                self.assertEqual(get['command'], '0x110044')
                self.assertEqual(get['tail_hex'], talk.compression_request(channel).hex())
                if scenario['function'] == 'NET_DVR_StartVoiceCom_MR':
                    self.assertEqual(start['command'], '0x%x' % talk.START_LEGACY)
                    self.assertEqual(start['tail_hex'], talk.legacy_start_request().hex())
                else:
                    self.assertEqual(start['command'], '0x%x' % talk.START_V30)
                    self.assertEqual(start['tail_hex'], talk.start_request(channel).hex())
                self.assertEqual(start['size'], 36)

    def test_fixed_codec_send_streams_match_sdk_byte_for_byte(self):
        for name in ('mulaw_160', 'alaw_160_channel2', 'g726_160', 'g722_80', 'legacy_mr_mulaw'):
            with self.subTest(name):
                scenario = VOICE[name]
                expected = b''.join(talk.data_packet(scenario['codec'], vectors.code_bytes(seed, size))
                                    for seed, size in zip(scenario['send_payload_seeds'], scenario['send_sizes']))
                self.assertEqual(expected.hex(), scenario['send_stream_hex'])
                self.assertTrue(all(scenario['send_results']))

    def test_aac_send_is_length_prefixed_like_sdk(self):
        scenario = VOICE['aac_lengths']
        stream = bytes.fromhex(scenario['send_stream_hex'])
        expected = b''.join(struct.pack('!I', size) + vectors.code_bytes(seed, size)
                            for seed, size in zip(scenario['send_payload_seeds'], scenario['send_sizes']))
        self.assertEqual(stream, expected)
        frame = adts()
        self.assertEqual(talk.data_packet('aac', frame), struct.pack('!I', len(frame)) + frame)
        with self.assertRaises(aac.AACError):
            talk.data_packet('aac', vectors.code_bytes(1, 80))

    def test_unmeasured_packet_sizes_are_refused(self):
        for codec, sizes in (('mulaw', (0, 80, 159, 161, 320)), ('g726', (80, 200)), ('g722', (40, 160))):
            for size in sizes:
                with self.assertRaises(talk.VoiceTalkError):
                    talk.data_packet(codec, bytes(size))
        with self.assertRaises(talk.VoiceTalkError):
            talk.data_packet('pcm', bytes(160))

    def test_receive_parser_matches_sdk_callbacks(self):
        for name in ('mulaw_160', 'alaw_160_channel2', 'g726_160', 'g722_80'):
            with self.subTest(name):
                scenario = VOICE[name]
                parser = talk.ReceiveBlocks(scenario['codec'])
                got = []
                for block in scenario['pushed_blocks_hex']:
                    raw = bytes.fromhex(block)
                    for i in range(0, len(raw), 7):
                        got.extend(parser.feed(raw[i:i + 7]))
                self.assertEqual([(f, p.hex()) for f, p in got],
                                 [(c['flag'], c['hex']) for c in scenario['callbacks']])
                self.assertEqual(parser.pending_bytes, 0)

    def test_receive_parser_fails_closed_on_shapes_sdk_dropped_or_left_unexplained(self):
        pushes = [bytes.fromhex(item) for item in VOICE['mulaw_receive_odd']['pushed_blocks_hex']]
        for block in pushes:  # 100-byte G.711 block (SDK: no callback); kind 2 (SDK: passed on)
            parser = talk.ReceiveBlocks('mulaw')
            with self.assertRaises(talk.VoiceTalkError):
                parser.feed(block)
            self.assertTrue(parser.closed)
            with self.assertRaises(talk.VoiceTalkError):
                parser.feed(b'')
        parser = talk.ReceiveBlocks('aac')
        with self.assertRaises(talk.VoiceTalkError):  # SDK passed non-ADTS bytes; native validates
            parser.feed(bytes.fromhex(VOICE['aac_lengths']['pushed_blocks_hex'][0]))
        parser = talk.ReceiveBlocks('aac')
        frame = adts()
        self.assertEqual(parser.feed(struct.pack('!2I', 8 + len(frame), 1) + frame), [(1, frame)])

    def test_compression_parsing_and_v50_view(self):
        reply = bytes.fromhex(FIXTURES['voice']['compression']['v1']['returned_hex'])
        self.assertEqual(talk.parse_compression(reply)['codec'], 'g726')
        v50 = FIXTURES['voice']['compression']['v50_channel_struct_first_dword_2']
        self.assertEqual(v50['requests'][0]['tail_hex'], talk.compression_request(2).hex())
        returned = bytes.fromhex(v50['returned_hex'])
        view = talk.compression_v50_view(reply)
        self.assertEqual((returned[0], returned[1], returned[2], returned[7]),
                         (view['byAudioEncType'], view['byAudioSamplingRate'], view['byAudioBitRate'], view['bySupport']))
        self.assertEqual(returned[3:7], b'\xaa' * 4)  # SDK left caller bytes untouched
        for bad in (b'', bytes(7), bytes(9), None, 'x'):
            with self.assertRaises(talk.VoiceTalkError):
                talk.parse_compression(bad)
        self.assertIsNone(talk.parse_compression(bytes([7, 5, 0, 0, 0, 0, 0, 0]))['codec'])

    def test_pcm_packetizing(self):
        pcm = vectors.pcm({'kind': 'sine', 'freq': 300, 'amp': 7000}, 320)
        encoded = g711.encode_frame(pcm, 'alaw')
        self.assertEqual(talk.encode_pcm_packets('alaw', pcm), [encoded[:160], encoded[160:]])
        two = vectors.pcm({'kind': 'noise', 'seed': 3}, 640)
        reference = g726.G726Encoder()
        expected = reference.encode_frame(two[:640]) + reference.encode_frame(two[640:])
        self.assertEqual(talk.encode_pcm_packets('g726', two, g726.G726Encoder()), [expected])
        with self.assertRaises(talk.VoiceTalkError):
            talk.encode_pcm_packets('g726', two)
        with self.assertRaises(talk.VoiceTalkError):
            talk.encode_pcm_packets('g726', two[:640], g726.G726Encoder())
        for codec in ('g722', 'aac'):
            with self.assertRaises(talk.VoiceTalkError):
                talk.encode_pcm_packets(codec, two)


class Gate(unittest.TestCase):
    def test_gate_is_checked_before_arguments_and_transport(self):
        class Untouchable:
            def __getattr__(self, name):
                raise AssertionError('device touched')
        for bad in (False, None, 1, 'true'):
            with self.assertRaises(talk.VoiceTalkError):
                talk.VoiceTalk(Untouchable(), 'not-a-channel', _allow_audio_output=bad)
        for bad in (0, 65, True, '1'):
            with self.assertRaises(talk.VoiceTalkError):
                talk.VoiceTalk(Untouchable(), bad, _allow_audio_output=True)
        for bad in (0, 61, float('nan'), True):
            with self.assertRaises(talk.VoiceTalkError):
                talk.VoiceTalk(Untouchable(), max_seconds=bad, _allow_audio_output=True)


class Loopback(unittest.TestCase):
    def test_full_lifecycle_g711_send_receive_stop(self):
        packets = [vectors.code_bytes(1000 + i, 160) for i in range(3)]
        pushes = [bytes.fromhex(item) for item in VOICE['mulaw_160']['pushed_blocks_hex']]
        peer, device, session, received = run('mulaw', pushes=pushes, sends=packets, receive=2, chunked=True)
        self.assertEqual(peer.streams[0].hex(), VOICE['mulaw_160']['send_stream_hex'])
        self.assertEqual([(f, p.hex()) for f, p in received],
                         [(c['flag'], c['hex']) for c in VOICE['mulaw_160']['callbacks']])
        get, start = peer.requests
        self.assertEqual(struct.unpack_from('!I', start, 12)[0], talk.START_V30)
        self.assertEqual(start[32:], talk.start_request(1))
        self.assertEqual(session.state, 'closed')
        self.assertEqual(device.opened, device.closed)
        self.assertEqual(peer.connections, 2)

    def test_g726_channel2_and_g722_and_legacy(self):
        for codec, name, options in (('g726', 'g726_160', {}), ('g722', 'g722_80', {}),
                                     ('alaw', 'alaw_160_channel2', {'channel': 2}),
                                     ('mulaw', 'legacy_mr_mulaw', {'legacy': True})):
            with self.subTest(name):
                scenario = VOICE[name]
                sends = [vectors.code_bytes(s, n) for s, n in zip(scenario['send_payload_seeds'], scenario['send_sizes'])]
                peer, device, session, _ = run(codec, sends=sends, **options)
                self.assertEqual(peer.streams[0].hex(), scenario['send_stream_hex'])
                start = peer.requests[1]
                self.assertEqual('0x%x' % struct.unpack_from('!I', start, 12)[0], scenario['requests'][1]['command'])
                self.assertEqual(start[32:].hex(), scenario['requests'][1]['tail_hex'])

    def test_unmeasured_codec_or_failed_get_never_starts(self):
        for options in ({'get_status': 0},):
            peer = Peer('mulaw', **options); device = LoopbackDevice(peer.port)
            session = talk.VoiceTalk(device, _allow_audio_output=True)
            with self.assertRaises(talk.VoiceTalkError):
                session.start()
            peer.close()
            self.assertEqual(len(peer.requests), 1); self.assertEqual(session.state, 'closed')
        original = CODE['mulaw']
        try:
            CODE['mulaw'] = (1, 1)  # G.711 at 16 kHz: not measured
            peer = Peer('mulaw'); device = LoopbackDevice(peer.port)
            with self.assertRaises(talk.VoiceTalkError):
                talk.VoiceTalk(device, _allow_audio_output=True).start()
            peer.close()
            self.assertEqual(len(peer.requests), 1)
        finally:
            CODE['mulaw'] = original

    def test_bad_start_ack_closes_without_retry(self):
        for reply in (struct.pack('!4I', 16, 1, 0, 0), struct.pack('!4I', 20, 1, 1, 0) + b'\0' * 4,
                      struct.pack('!4I', 16, 2, 1, 0), struct.pack('!4I', 16, 1, 1, 5)):
            peer = Peer('mulaw', start_reply=reply); device = LoopbackDevice(peer.port)
            session = talk.VoiceTalk(device, _allow_audio_output=True)
            with self.assertRaises(talk.VoiceTalkError):
                session.start()
            peer.done.wait(2); peer.close()
            self.assertEqual(len(peer.requests), 2); self.assertEqual(session.state, 'closed')
            self.assertEqual(device.opened, device.closed)
            with self.assertRaises(talk.VoiceTalkError):
                session.start()

    def test_bad_receive_block_closes_session(self):
        pushes = [bytes.fromhex(VOICE['mulaw_receive_odd']['pushed_blocks_hex'][0])]
        peer = Peer('mulaw', pushes); device = LoopbackDevice(peer.port)
        session = talk.VoiceTalk(device, _allow_audio_output=True).start()
        with self.assertRaises(talk.VoiceTalkError):
            session.receive(1)
        self.assertEqual(session.state, 'closed')
        with self.assertRaises(talk.VoiceTalkError):
            session.send(bytes(160))
        wait_streams(peer); peer.close()
        self.assertEqual(peer.streams, [b''])

    def test_client_volume_is_refused_like_sdk_callback_mode(self):
        self.assertTrue(all(s.get('client_volume_result') is False for s in VOICE.values() if 'client_volume_result' in s))
        peer = Peer('mulaw'); device = LoopbackDevice(peer.port)
        with talk.VoiceTalk(device, _allow_audio_output=True) as session:
            with self.assertRaises(talk.VoiceTalkError):
                session.set_client_volume(0x7FFF)
            with self.assertRaises(talk.VoiceTalkError):
                session.set_client_volume(70000)
            self.assertEqual(session.state, 'active')
        peer.done.wait(2); peer.close()

    def test_deadline_refuses_send_and_closes(self):
        peer = Peer('mulaw'); device = LoopbackDevice(peer.port)
        session = talk.VoiceTalk(device, _allow_audio_output=True, max_seconds=1).start()
        session._deadline = time.monotonic() - 1
        with self.assertRaises(talk.VoiceTalkError):
            session.send(bytes(160))
        self.assertEqual(session.state, 'closed')
        wait_streams(peer); peer.close()
        self.assertEqual(peer.streams, [b''])


if __name__ == '__main__':
    unittest.main()
