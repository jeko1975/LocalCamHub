# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""SDK "G722" (G.722.1-class) framing tests against black-box SDK fixtures.

test_g7221_sdk_fixtures.json was written by tools/g7221_sdk_capture.py from
synthetic inputs only. These tests never load the DLL, never open audio devices and
never contact a camera. No native G.722.1 encoder/decoder exists yet: the encoder
and decoder hashes in the fixture are the target of a future port."""
import json
from pathlib import Path
import unittest
import audio_codec_test_support as vectors
from localcamhub_app.cameras.hikvision import camera_native_audio as g711
from localcamhub_app.cameras.hikvision import camera_native_g7221 as g7221
from localcamhub_app.cameras.hikvision import camera_native_voicetalk as talk

FIXTURE_DIR = Path(__file__).resolve().parent / 'fixtures'
FIXTURES = json.loads((FIXTURE_DIR / 'test_g7221_sdk_fixtures.json').read_text(encoding='utf-8'))
AUDIO_FIXTURES = json.loads((FIXTURE_DIR / 'test_audio_codec_sdk_fixtures.json').read_text(encoding='utf-8'))


def _bits(data):
    return [(byte >> (7 - bit)) & 1 for byte in data for bit in range(8)]


class CaptureProvenance(unittest.TestCase):
    def test_same_reference_dll_synthetic_inputs_only(self):
        self.assertEqual(FIXTURES['reference_dll_sha256'], AUDIO_FIXTURES['reference_dll_sha256'])
        self.assertIs(FIXTURES['synthetic_inputs_only'], True)
        self.assertIs(FIXTURES['camera_contacted'], False)

    def test_cases_match_the_shared_vector_definitions(self):
        self.assertEqual([(e['name'], e['calls']) for e in FIXTURES['encoder']],
                         [(c['name'], c['calls']) for c in vectors.G7221_ENCODER_CASES])
        self.assertEqual([(e['name'], e['calls']) for e in FIXTURES['decoder']],
                         [(c['name'], c['calls']) for c in vectors.G7221_DECODER_CASES])
        for entry in FIXTURES['encoder'] + FIXTURES['decoder']:
            self.assertEqual(len(entry['decoded_call_sha256_16']), entry['calls'])
        for entry in FIXTURES['encoder']:
            self.assertEqual(len(entry['packet_sha256_16']), entry['calls'])

    def test_earlier_capture_is_reproduced(self):
        # Same signals as the 2026-11 audio capture (other process, other date): identical packets.
        earlier = {item['name']: item['first_frame_hex'] for item in AUDIO_FIXTURES['g722']['encoder']}
        now = {item['name']: item['first_packet_hex'] for item in FIXTURES['encoder']}
        for name in ('silence', 'sine1k', 'noise'):
            self.assertEqual(now[name], earlier[name])


class MeasuredFraming(unittest.TestCase):
    framing = FIXTURES['framing']

    def test_sizes(self):
        self.assertEqual(self.framing['encoder_in_frame_size'], g7221.SDK_PCM_BYTES)
        self.assertEqual((g7221.SDK_PCM_BYTES, g7221.SDK_PACKET_BYTES, g7221.FRAME_BYTES), (1280, 80, 40))
        # 320 bits per 20 ms = 16 kbit/s
        self.assertEqual(g7221.FRAME_BITS * g7221.SAMPLE_RATE_HZ // g7221.FRAME_SAMPLES, 16000)
        for entry in FIXTURES['encoder']:
            self.assertEqual(len(bytes.fromhex(entry['first_packet_hex'])), 80)

    def test_decoder_needs_one_full_packet_and_consumes_exactly_80_bytes(self):
        for entry in self.framing['decoder_in_data_sizes']:
            with self.subTest(entry['in_data_size']):
                if entry['in_data_size'] < 80:
                    self.assertEqual((entry['ok'], entry['error'], entry['bytes_written']), (False, 17, 0))
                else:
                    self.assertEqual((entry['ok'], entry['proc_data_size'], entry['out_frame_size'], entry['bytes_written']),
                                     (True, 80, 1280, 1280))

    def test_one_call_is_two_consecutive_20ms_frames(self):
        # Delaying the input by 320 samples delays every 40-byte frame by one frame,
        # across SDK call boundaries; a fresh encoder has silent history.
        for name, result in self.framing['encoder_320_sample_delay'].items():
            with self.subTest(name):
                self.assertTrue(result['first_frame_is_silence_frame'])
                self.assertEqual(result['delayed_frames_equal_plain_frames'], [True] * 7)

    def test_frame_k_reads_samples_of_frames_k_minus_1_and_k(self):
        for entry in self.framing['encoder_single_sample_perturbation']:
            with self.subTest(entry['sample']):
                block = entry['sample'] // g7221.FRAME_SAMPLES
                self.assertLessEqual(set(entry['changed_frames']), {block, block + 1})
        changed = {e['sample']: e['changed_frames'] for e in self.framing['encoder_single_sample_perturbation']}
        self.assertEqual(changed[100], [0, 1])   # mid-window in both overlapping frames
        self.assertEqual(changed[700], [2, 3])

    def test_handles_are_independent_and_deterministic(self):
        for key in ('encoder_ignores_bytes_after_1280', 'encoder_handles_independent', 'encoder_deterministic_across_handles',
                    'decoder_handles_independent', 'decoder_deterministic_across_handles'):
            self.assertIs(self.framing[key], True, key)

    def test_decoder_output_never_precedes_its_frame(self):
        for entry in self.framing['decoder_single_bit_flip']:
            with self.subTest(entry['byte']):
                frame = entry['byte'] // g7221.FRAME_BYTES
                self.assertTrue(entry['changed_320_sample_blocks'])
                self.assertEqual(min(entry['changed_320_sample_blocks']), frame)

    def test_decoder_state_outlives_the_overlap(self):
        # The first bit of a frame changes all later output, not only the IMLT overlap.
        first = {e['byte']: e['changed_320_sample_blocks'] for e in self.framing['decoder_single_bit_flip']}
        self.assertEqual(first[0], [0, 1, 2, 3, 4, 5])
        self.assertEqual(first[39], [0, 1])

    def test_end_to_end_delay_is_one_frame(self):
        self.assertEqual(self.framing['end_to_end_delay_samples'], g7221.CODEC_DELAY_SAMPLES)
        self.assertTrue(950 <= self.framing['end_to_end_gain_permille'] <= 1050)

    def test_silence_round_trip(self):
        silence = next(e for e in FIXTURES['encoder'] if e['name'] == 'silence')
        packet = bytes.fromhex(silence['first_packet_hex'])
        self.assertEqual(packet[:40], packet[40:])
        self.assertEqual(silence['decoded_head_hex'], '00' * 64)
        # Not digital silence over the whole stream (low-level decoder output).
        self.assertNotEqual(silence['decoded_sha256'], vectors.sha256(bytes(silence['calls'] * 1280)))
        earlier = {item['name']: item['frames_sha256'] for item in AUDIO_FIXTURES['g722']['decoder']}
        self.assertEqual(silence['decoded_sha256'], earlier['silence'])


class BitOrder(unittest.TestCase):
    def test_unused_bits_are_a_tail_of_ones_in_word_swapped_order(self):
        for entry in FIXTURES['bit_sensitivity']:
            with self.subTest(entry['name']):
                frame = bytes.fromhex(entry['packet_hex'])[:40]
                mask = bytes.fromhex(entry['first_frame_sensitive_bits_hex'])
                sensitive = _bits(g7221.sdk_frame_to_transmission_order(mask))
                bits = g7221.frame_bits(frame)
                last = max(i for i, value in enumerate(sensitive) if value)
                self.assertLess(last, 319)
                self.assertEqual(bits[last + 1:], [1] * (319 - last))
                holes = [i for i in range(last) if not sensitive[i]]
                self.assertLessEqual(len(holes), 1)
                # In plain SDK byte order the insensitive bits are not a single tail.
                plain = _bits(mask)
                plain_last = max(i for i, value in enumerate(plain) if value)
                self.assertGreater(len([i for i in range(plain_last) if not plain[i]]), len(holes))

    def test_silence_frame_starts_with_smallest_region0_power_index(self):
        # G.722.1 clause 3.3: first field = rms_index(0), 5 bits, MSB first, 1..31 (0 reserved).
        entry = next(e for e in FIXTURES['bit_sensitivity'] if e['name'] == 'silence')
        frame = bytes.fromhex(entry['packet_hex'])[:40]
        index = int(''.join(map(str, g7221.frame_bits(frame)[:5])), 2)
        self.assertEqual(index, 1)
        self.assertEqual(int(''.join(map(str, _bits(frame)[:5])), 2), 17)  # plain byte order: implausible

    def test_silence_frame_uses_156_bits(self):
        entry = next(e for e in FIXTURES['bit_sensitivity'] if e['name'] == 'silence')
        sensitive = _bits(g7221.sdk_frame_to_transmission_order(bytes.fromhex(entry['first_frame_sensitive_bits_hex'])))
        self.assertEqual(max(i for i, value in enumerate(sensitive) if value), 155)


class FramingHelpers(unittest.TestCase):
    def test_split_join_and_word_swap(self):
        packet = bytes.fromhex(FIXTURES['encoder'][2]['first_packet_hex'])
        first, second = g7221.split_sdk_packet(packet)
        self.assertEqual(g7221.join_sdk_frames(first, second), packet)
        self.assertEqual(g7221.sdk_frame_to_transmission_order(bytes(range(40)))[:4], bytes([1, 0, 3, 2]))
        self.assertEqual(g7221.transmission_order_to_sdk_frame(g7221.sdk_frame_to_transmission_order(first)), first)
        self.assertEqual(len(g7221.frame_bits(first)), 320)

    def test_strict_inputs(self):
        for bad in (b'', bytes(40), bytes(79), bytes(81), None, 'x' * 80, [0] * 80):
            with self.assertRaises(g711.AudioCodecError):
                g7221.split_sdk_packet(bad)
        for bad in (b'', bytes(39), bytes(41), None):
            with self.assertRaises(g711.AudioCodecError):
                g7221.sdk_frame_to_transmission_order(bad)
            with self.assertRaises(g711.AudioCodecError):
                g7221.join_sdk_frames(bytes(40), bad)

    def test_voice_talk_still_refuses_g722_pcm(self):
        self.assertEqual(talk.PACKET_BYTES['g722'], g7221.SDK_PACKET_BYTES)
        with self.assertRaises(talk.VoiceTalkError):
            talk.encode_pcm_packets('g722', bytes(g7221.SDK_PCM_BYTES))


if __name__ == '__main__':
    unittest.main()
