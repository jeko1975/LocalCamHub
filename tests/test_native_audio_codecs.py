# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Audio codec tests against fixtures captured from the original SDK.

The fixtures (test_audio_codec_sdk_fixtures.json) were produced by
tools/audio_sdk_capture.py from synthetic inputs only. These tests never load the
DLL, never open audio devices and never contact a camera."""
import json
from pathlib import Path
import struct
import unittest
import audio_codec_test_support as vectors
from localcamhub_app.cameras.hikvision import camera_native_audio as g711
from localcamhub_app.cameras.hikvision import camera_native_g726 as g726
from localcamhub_app.cameras.hikvision import camera_native_voicetalk as talk

FIXTURES = json.loads((Path(__file__).resolve().parent / 'fixtures' / 'test_audio_codec_sdk_fixtures.json').read_text(encoding='utf-8'))


def sdk_overread_model(spec, frames, resets, overread):
    """Reproduce the SDK encoder state over-read: each call encodes ``overread``
    samples of its input buffer (frame + zero tail), reports the first 320."""
    state = g726.G726State()
    samples = vectors.samples(spec, frames * 320)
    out = []
    for index in range(frames):
        if index in resets:
            state.sdk_reset()
        window = samples[index * 320:(index + 1) * 320] + [0] * (overread - 320)
        out.append(g726.pack_codes(g726.encode_samples(state, window)[:320]))
    return out


class G711Fixtures(unittest.TestCase):
    def test_exhaustive_hashes_match_this_capture(self):
        data = FIXTURES['g711']
        self.assertEqual(data['encoder_in_frame_size'], g711.PCM_FRAME_BYTES)
        everything = struct.pack('<65536h', *range(-32768, 32768))
        for law in ('mulaw', 'alaw'):
            entry = data['laws'][law]
            self.assertEqual(entry['encode_out_frame_sizes'], [g711.G711_FRAME_BYTES])
            self.assertEqual(vectors.sha256(g711.encode_pcm16(everything[:65536], law)
                                            + g711.encode_pcm16(everything[65536:], law)), entry['encode_sha256'])
            self.assertEqual(vectors.sha256(g711.decode_pcm16(bytes(range(256)), law)), entry['decode_first_256_sha256'])
            self.assertEqual((entry['decode_in_data_size'], entry['decode_out_frame_size']), (320, 640))


class G726Fixtures(unittest.TestCase):
    def test_measured_frame_sizes(self):
        data = FIXTURES['g726']
        self.assertEqual((data['pcm_frame_bytes'], data['encoded_frame_bytes']),
                         (g726.PCM_FRAME_BYTES, g726.G726_FRAME_BYTES))
        self.assertGreaterEqual(data['overread_samples_this_process'], 320)

    def test_first_frame_of_new_encoder_matches_sdk_byte_for_byte(self):
        captured = {item['name']: item for item in FIXTURES['g726']['encoder']}
        for case in vectors.G726_ENCODER_CASES:
            with self.subTest(case['name']):
                pcm = vectors.pcm(case['spec'], case['frames'] * 320)[:640]
                self.assertEqual(g726.G726Encoder().encode_frame(pcm).hex(), captured[case['name']]['first_frame_hex'])

    def test_multi_frame_state_matches_sdk_including_overread_and_partial_reset(self):
        captured = {item['name']: item for item in FIXTURES['g726']['encoder']}
        overread = FIXTURES['g726']['overread_samples_this_process']
        for case in vectors.G726_ENCODER_CASES:
            with self.subTest(case['name']):
                frames = sdk_overread_model(case['spec'], case['frames'], case['resets'], overread)
                self.assertEqual([vectors.sha256(f) for f in frames], captured[case['name']]['frame_sha256'])
                self.assertEqual(vectors.sha256(b''.join(frames)), captured[case['name']]['frames_sha256'])

    def test_clean_encoder_differs_from_sdk_only_after_first_frame(self):
        # The native encoder covers exactly 320 samples per frame; the SDK over-reads.
        case = vectors.G726_ENCODER_CASES[1]
        captured = {item['name']: item for item in FIXTURES['g726']['encoder']}[case['name']]
        pcm = vectors.pcm(case['spec'], case['frames'] * 320)
        encoder = g726.G726Encoder()
        frames = [encoder.encode_frame(pcm[i * 640:(i + 1) * 640]) for i in range(case['frames'])]
        self.assertEqual(vectors.sha256(frames[0]), captured['frame_sha256'][0])
        self.assertNotEqual(vectors.sha256(frames[1]), captured['frame_sha256'][1])

    def test_decoder_matches_sdk_across_frames_and_resets(self):
        captured = {item['name']: item for item in FIXTURES['g726']['decoder']}
        for case in vectors.G726_DECODER_CASES:
            with self.subTest(case['name']):
                data = vectors.decoder_input(case, 80)
                decoder = g726.G726Decoder()
                frames = [decoder.decode_frame(data[i * 80:(i + 1) * 80], reset=i in case['resets'][1:])
                          for i in range(case['frames'])]
                self.assertEqual(frames[0][:32].hex(), captured[case['name']]['first_frame_head_hex'])
                self.assertEqual(vectors.sha256(b''.join(frames)), captured[case['name']]['frames_sha256'])

    def test_sdk_reset_keeps_zero_predictor_coefficients(self):
        state = g726.G726State()
        g726.encode_samples(state, vectors.samples({'kind': 'noise', 'seed': 5}, 400))
        b = list(state.b)
        self.assertTrue(any(b))
        state.sdk_reset()
        self.assertEqual(state.b, b)
        fresh = g726.G726State(); fresh.b = b
        self.assertEqual(state.snapshot(), fresh.snapshot())

    def test_strict_inputs(self):
        encoder, decoder = g726.G726Encoder(), g726.G726Decoder()
        for bad in (b'', bytes(639), bytes(641), 'pcm', None, [0] * 640):
            with self.assertRaises(g711.AudioCodecError):
                encoder.encode_frame(bad)
        for bad in (b'', bytes(79), bytes(81), None):
            with self.assertRaises(g711.AudioCodecError):
                decoder.decode_frame(bad)
        for bad in (1, 0, None, 'yes'):
            with self.assertRaises(g711.AudioCodecError):
                encoder.encode_frame(bytes(640), reset=bad)
        with self.assertRaises(g711.AudioCodecError):
            g726.pack_codes([0, 1, 2])

    def test_packing_order_first_sample_in_high_bits(self):
        self.assertEqual(g726.pack_codes([3, 0, 1, 2]), bytes([0b11000110]))
        self.assertEqual(g726.unpack_codes(bytes([0b11000110])), [3, 0, 1, 2])


class G722Fixtures(unittest.TestCase):
    def test_sdk_g722_is_a_16kbit_transform_codec_not_sb_adpcm(self):
        data = FIXTURES['g722']
        self.assertEqual(data['encoder_in_frame_size'], 1280)
        for entry in data['encoder']:
            self.assertEqual(entry['out_frame_sizes'], [80])
        for entry in data['decoder']:
            self.assertEqual(entry['proc_and_out_sizes'], [[80, 1280]])
        self.assertEqual(data['decode_short_input'], {'in_data_size': 40, 'ok': False, 'error': 17})
        silence = bytes.fromhex(data['encoder'][0]['first_frame_hex'])
        # Two identical 40-byte (20 ms) frames for silence: 16 kbit/s, not 64 kbit/s G.722.
        self.assertEqual(silence[:40], silence[40:])
        self.assertEqual(talk.PACKET_BYTES['g722'], 80)

    def test_no_native_g722_encoder_is_claimed(self):
        with self.assertRaises(talk.VoiceTalkError):
            talk.encode_pcm_packets('g722', bytes(1280))


if __name__ == '__main__':
    unittest.main()
