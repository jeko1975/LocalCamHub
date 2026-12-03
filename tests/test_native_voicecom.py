# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Sound-card voice functions replaced by a pluggable AudioDevice (loopback only).

Compared with test_voicecom_sdk_fixtures.json (tools/voicecom_sdk_capture.py: original
SDK, loopback fake device, microphone data measured and discarded). No DLL, no
camera, no sound card.
"""
import json
import math
from pathlib import Path
import struct
import tempfile
import time
import unittest
import wave
from localcamhub_app.cameras.hikvision import camera_native_audio as g711
from localcamhub_app.cameras.hikvision import camera_native_voicecom as voicecom
from localcamhub_app.cameras.hikvision import camera_native_voicetalk as talk
from test_native_voicetalk import LoopbackDevice, Peer, wait_streams

FIXTURE = json.loads((Path(__file__).resolve().parent / 'fixtures' / 'test_voicecom_sdk_fixtures.json').read_text(encoding='utf-8'))
TONE = struct.pack('<320h', *[round(48 * math.sin(2 * math.pi * 500 * n / 8000)) for n in range(320)])


def scenario(codec, v30=True, raw=False, channel=1, set_callback=None):
    for row in FIXTURE['voicecom']:
        if (row['codec'], row['function'].endswith('_V30'), bool(row.get('bNeedCBNoEncData')), row.get('channel') or 1,
                (row.get('set_callback') or {}).get('bNeedCBNoEncData')) == (codec, v30, raw, channel, set_callback):
            return row
    raise AssertionError('scenario missing')


def block(payload):
    return struct.pack('!2I', 8 + len(payload), 1) + payload


def packets(stream):
    out, offset = [], 0
    while offset < len(stream):
        assert struct.unpack_from('!I', stream, offset)[0] == 1
        out.append(stream[offset + 4:offset + 164]); offset += 164
    return out


class Capture(unittest.TestCase):
    def test_fixture_holds_no_audio_content(self):
        self.assertFalse(FIXTURE['audio_content_stored']); self.assertFalse(FIXTURE['camera_contacted'])
        text = json.dumps(FIXTURE)
        self.assertNotIn('_hex"', text.replace('"tail_hex"', ''))

    def test_sound_card_start_uses_the_callback_mode_wire(self):
        for row in FIXTURE['voicecom']:
            with self.subTest(codec=row['codec'], function=row['function']):
                get, start = row['requests']
                self.assertEqual(get['command'], '0x110044')
                if row['function'] == 'NET_DVR_StartVoiceCom':
                    self.assertEqual(get['tail_hex'], talk.compression_request(1).hex())
                    self.assertEqual((start['command'], start['tail_hex']), ('0x30500', talk.legacy_start_request().hex()))
                else:
                    self.assertEqual(get['tail_hex'], talk.compression_request(row['channel']).hex())
                    self.assertEqual((start['command'], start['tail_hex']), ('0x111030', talk.start_request(row['channel']).hex()))

    def test_measured_send_shapes(self):
        for codec in ('mulaw', 'alaw'):
            send = scenario(codec)['send']
            self.assertEqual((send['sizes'], send['prefixes']), ([164], [1]))
            self.assertTrue(7800 <= send['bytes_per_second'] <= 8800)
        aac = scenario('aac')['send']
        self.assertEqual(aac['adts_headers'], [{'channels': 1, 'id_protection': 1, 'object_type': 2, 'raw_blocks': 0, 'sample_index': 8}])
        self.assertTrue(3000 <= aac['bytes_per_second'] <= 5000)
        g726 = scenario('g726')
        self.assertEqual((g726['handle_ok'], g726['start_error']), (False, voicecom.SDK_G726_REFUSED))

    def test_measured_callback_shapes(self):
        plain = scenario('mulaw')['callback']
        self.assertEqual((plain['0']['sizes'], plain['1']['sizes'], plain['1']['equals_pushed_audio']), ([160], [160], ['True']))
        raw = scenario('mulaw', raw=True)['callback']
        self.assertEqual((raw['1']['sizes'], raw['1']['equals_pushed_audio']), ([640], ['equals_native_g711_decode']))
        changed = scenario('mulaw', set_callback=1)
        self.assertTrue(changed['set_callback']['result'])
        self.assertEqual(changed['callback_after_set']['1']['sizes'], [640])
        self.assertEqual(FIXTURE['set_callback_invalid_handle'], {'error': 12, 'result': False})
        for row in FIXTURE['mr_set_callback']:
            self.assertTrue(row['result']); self.assertEqual(row['callback_after']['1']['equals_pushed_audio'], ['True'])
        self.assertEqual(scenario('mulaw')['client_volume'], {'error': 0, 'result': True})
        client = FIXTURE['client_audio']
        self.assertEqual(client['stop_before_start'], {'error': 12, 'result': False})
        self.assertTrue(client['start_v30']['result']); self.assertTrue(client['start_v30_again']['result'])


def talk_session(codec, pcm, pushes=(), need_pcm=False, seconds=.6, set_callback_after=None, **peer):
    server = Peer(codec, pushes, **peer)
    audio = voicecom.MemoryAudioDevice(pcm)
    events = []
    session = voicecom.VoiceCom(LoopbackDevice(server.port), 1, audio=audio, callback=lambda f, d: events.append((f, d)),
                                need_pcm_callback=need_pcm, _allow_audio_output=True, max_seconds=5)
    session.start()
    if set_callback_after is not None:
        later = []
        session.set_data_callback(lambda f, d: later.append((f, d)), set_callback_after)
        events = later
    summary = session.run(seconds)
    wait_streams(server)
    server.close()
    return server, audio, events, summary


class NativeTalk(unittest.TestCase):
    def test_g711_sends_measured_packets_and_plays_decoded_device_audio(self):
        silence_codes = g711.encode_frame(TONE, 'mulaw')
        pcm = TONE * 4
        server, audio, events, summary = talk_session('mulaw', pcm, [block(silence_codes[:160]), block(silence_codes[160:])])
        sent = packets(server.streams[0])
        self.assertEqual(b''.join(sent), b''.join(g711.encode_frame(pcm[i:i + 640], 'mulaw') for i in range(0, len(pcm), 640)))
        self.assertEqual(bytes(audio.output), g711.decode_frame(silence_codes, 'mulaw'))
        self.assertEqual([len(d) for f, d in events if f == 0], [160] * len(sent))
        self.assertEqual([d for f, d in events if f == 1], [silence_codes[:160], silence_codes[160:]])
        self.assertTrue(summary['input_ended']); self.assertEqual(summary['received_blocks'], 2)
        self.assertTrue(audio.closed)

    def test_pcm_callback_mode_matches_the_sdk_shapes(self):
        codes = g711.encode_frame(TONE, 'alaw')
        server, audio, events, _ = talk_session('alaw', TONE * 2, [block(codes[:160]), block(codes[160:])], need_pcm=True)
        self.assertEqual([d for f, d in events if f == 1], [g711.decode_frame(codes, 'alaw')])
        self.assertTrue(all(len(d) == 640 for f, d in events if f == 0))

    def test_set_data_callback_switches_callback_and_mode(self):
        codes = g711.encode_frame(TONE, 'mulaw')
        server, audio, events, _ = talk_session('mulaw', TONE, [block(codes[:160]), block(codes[160:])], set_callback_after=True)
        self.assertEqual([d for f, d in events if f == 1], [g711.decode_frame(codes, 'mulaw')])

    def test_g726_and_g722_are_refused_like_or_beyond_the_sdk(self):
        for codec, error in (('g726', voicecom.SDK_G726_REFUSED), ('g722', None)):
            server = Peer(codec)
            audio = voicecom.MemoryAudioDevice(b'')
            session = voicecom.VoiceCom(LoopbackDevice(server.port), audio=audio, _allow_audio_output=True)
            with self.subTest(codec=codec), self.assertRaises(voicecom.VoiceComError) as caught:
                session.start()
            self.assertEqual(caught.exception.sdk_error, error); self.assertEqual(session.state, 'closed')
            server.close()

    def test_aac_needs_streaming_codecs(self):
        server = Peer('aac')
        session = voicecom.VoiceCom(LoopbackDevice(server.port), audio=voicecom.MemoryAudioDevice(b''), _allow_audio_output=True)
        with self.assertRaises(voicecom.VoiceComError):
            session.start()
        server.close()

    def test_aac_path_uses_the_stream_objects(self):
        frame = bytes([255, 241, 0x60, 0x40, (38 >> 3) & 255, ((38 & 7) << 5) | 31, 252]) + b'\1' * 31

        class Encoder:
            def __init__(self): self.pcm = b''; self.closed = False
            def write_pcm(self, pcm): self.pcm += pcm
            def drain(self): return [frame]
            def close(self): self.closed = True

        class Decoder:
            def __init__(self): self.frames = []; self.closed = False
            def write_frame(self, data): self.frames.append(data)
            def drain(self): return [b'\0\1' * 1024]
            def close(self): self.closed = True
        encoder, decoder = Encoder(), Decoder()
        server = Peer('aac', [block(frame)])
        audio = voicecom.MemoryAudioDevice(b'\0' * 4096)
        session = voicecom.VoiceCom(LoopbackDevice(server.port), audio=audio, aac_encoder=encoder, aac_decoder=decoder,
                                    _allow_audio_output=True)
        session.start(); self.assertEqual(audio.sample_rate, 16000)
        session.run(.5); wait_streams(server); server.close()
        self.assertEqual(server.streams[0], (struct.pack('!I', len(frame)) + frame) * 2)
        self.assertEqual(decoder.frames, [frame]); self.assertEqual(bytes(audio.output), b'\0\1' * 1024)
        self.assertTrue(encoder.closed and decoder.closed)

    def test_client_volume_goes_to_the_audio_device(self):
        server = Peer('mulaw')
        audio = voicecom.MemoryAudioDevice(TONE)
        session = voicecom.VoiceCom(LoopbackDevice(server.port), audio=audio, _allow_audio_output=True).start()
        self.assertTrue(session.set_client_volume(0x7FFF)); self.assertEqual(audio.volume, 0x7FFF)
        with self.assertRaises(voicecom.VoiceComError):
            session.set_client_volume(70000)
        session.stop(); server.close()
        with self.assertRaises(voicecom.VoiceComError) as caught:
            session.set_data_callback(None, False)
        self.assertEqual(caught.exception.sdk_error, 12)

    def test_legacy_start_sends_but_does_not_play(self):
        server = Peer('mulaw', [block(b'\xff' * 160)])
        audio = voicecom.MemoryAudioDevice(TONE)
        session = voicecom.VoiceCom(LoopbackDevice(server.port), legacy=True, audio=audio, _allow_audio_output=True)
        session.start(); session.run(.3); wait_streams(server); server.close()
        self.assertEqual(struct.unpack_from('!I', server.requests[1], 12)[0], talk.START_LEGACY)
        self.assertEqual(len(packets(server.streams[0])), 2); self.assertEqual(bytes(audio.output), b'')

    def test_gate_is_checked_before_any_argument(self):
        for value in (False, 1, None, 'yes'):
            with self.subTest(value=value), self.assertRaises(voicecom.VoiceComError):
                voicecom.VoiceCom(object(), 'bad', audio=None, _allow_audio_output=value)


class LocalCapture(unittest.TestCase):
    def test_client_audio_start_stop_semantics(self):
        client = voicecom.ClientAudio()
        self.assertFalse(client.stop()); self.assertEqual(client.last_error, 12)
        frames = []
        audio = voicecom.MemoryAudioDevice(TONE * 3)
        self.assertTrue(client.start(audio, frames.append))
        self.assertTrue(client.start(audio, frames.append))  # already started: TRUE, no restart
        deadline = time.monotonic() + 2
        while len(frames) < 3 and time.monotonic() < deadline:
            time.sleep(.01)
        self.assertTrue(client.stop()); self.assertTrue(audio.closed)
        self.assertEqual(b''.join(frames), TONE * 3)

    def test_wave_file_device(self):
        with tempfile.TemporaryDirectory() as folder:
            source, target = Path(folder) / 'in.wav', Path(folder) / 'out.wav'
            source.write_bytes(voicecom.wave_bytes(TONE * 2, 8000))
            device = voicecom.WaveFileAudioDevice(source, target)
            device.open(8000)
            self.assertEqual(device.read_pcm(640), TONE); device.write_pcm(b'\1\0' * 10)
            device.close()
            with wave.open(str(target), 'rb') as handle:
                self.assertEqual((handle.getframerate(), handle.readframes(100)), (8000, b'\1\0' * 10))
            with self.assertRaises(voicecom.VoiceComError):
                voicecom.WaveFileAudioDevice(source).open(16000)



class SetCallbackOnCallbackModeSession(unittest.TestCase):
    def test_mr_session_keeps_encoded_payloads_after_set(self):
        server = Peer('mulaw', [block(b'\x11' * 160)])
        got = []
        session = talk.VoiceTalk(LoopbackDevice(server.port), 1, _allow_audio_output=True).start()
        self.assertTrue(voicecom.set_voice_data_callback(session, True, lambda f, d: got.append((f, d))))
        session.receive(1); session.close(); server.close()
        self.assertEqual(got, [(1, b'\x11' * 160)])
        with self.assertRaises(voicecom.VoiceComError) as caught:
            voicecom.set_voice_data_callback(session, False, None)
        self.assertEqual(caught.exception.sdk_error, 12)


if __name__ == '__main__':
    unittest.main()
