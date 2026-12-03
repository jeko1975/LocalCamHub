# Copyright (c) 2026 LocalCamHub contributors
# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Synthetic G.711 reference vectors, bounds and framing; no SDK, LAN or sound."""
import ast
from pathlib import Path
import hashlib
import struct
import unittest
from localcamhub_app.cameras.hikvision import camera_native_audio as audio

# Digests of synthetic reference outputs from HCNetSDK Windows x64. No DLL,
# captured speech, camera credentials or vendor source is required by tests.
ENCODE_HASHES = {
    'mulaw': '90c29de505fb68e766118303bd552a16005dcf810873698bee1d8f3b247ce28c',
    'alaw': '38488f6fd710f4686360edc4d38639f96c491595ef93f8eb8d62d5e07ca6ce7b',
}
DECODE_HASHES = {
    'mulaw': '3dab54339e520bb2c924826e3b72a917a2b612e9fd12fc867500f1d983a75827',
    'alaw': 'e04788d110e58ff8c70c93b8480190d973e3b67876b6119abbaec766cc75c174',
}


class Codec(unittest.TestCase):
    def test_all_pcm16_values_match_reference_encoder_digests(self):
        for law, expected in ENCODE_HASHES.items():
            result = bytearray()
            for first in range(-32768, 32768, 8192):
                pcm = b''.join(struct.pack('<h', n) for n in range(first, first + 8192))
                result.extend(audio.encode_pcm16(pcm, law))
            self.assertEqual(len(result), 65536)
            self.assertEqual(hashlib.sha256(result).hexdigest(), expected, law)

    def test_all_codewords_match_reference_decoder_digests(self):
        for law, expected in DECODE_HASHES.items():
            decoded = audio.decode_pcm16(bytes(range(256)), law)
            self.assertEqual(len(decoded), 512)
            self.assertEqual(hashlib.sha256(decoded).hexdigest(), expected, law)

    def test_negative_mulaw_boundaries_and_signed_little_endian(self):
        pcm = struct.pack('<6h', -31612, -30588, -1, 0, 1, 32767)
        self.assertEqual(audio.encode_pcm16(pcm), bytes([1, 2, 127, 255, 255, 128]))
        self.assertEqual(audio.decode_pcm16(bytes([0, 127, 128, 255])),
                         struct.pack('<4h', -32124, 0, 32124, 0))

    def test_alaw_signs_zero_and_extrema(self):
        self.assertEqual(audio.encode_pcm16(struct.pack('<4h', -32768, -1, 0, 32767), 'alaw'),
                         bytes([42, 85, 213, 170]))
        self.assertEqual(audio.decode_pcm16(bytes([42, 85, 213, 170]), 'alaw'),
                         struct.pack('<4h', -32256, -8, 8, 32256))

    def test_frames_match_measured_x64_sizes(self):
        for law in ENCODE_HASHES:
            encoded = audio.encode_frame(b'\0' * 640, law)
            self.assertEqual(len(encoded), 320)
            self.assertEqual(len(audio.decode_frame(encoded, law)), 640)
        for size in (0, 1, 319, 320, 639, 641, 1280):
            with self.assertRaises(audio.AudioCodecError): audio.encode_frame(b'\0' * size)
        for size in (0, 1, 159, 160, 319, 321, 640):
            with self.assertRaises(audio.AudioCodecError): audio.decode_frame(b'\0' * size)

    def test_odd_pcm_is_rejected_and_empty_complete_samples_are_valid(self):
        for size in (1, 3, 639):
            with self.assertRaises(audio.AudioCodecError): audio.encode_pcm16(b'\0' * size)
        self.assertEqual(audio.encode_pcm16(b''), b'')
        self.assertEqual(audio.decode_pcm16(b''), b'')

    def test_unknown_laws_are_not_silently_mapped(self):
        for law in ('', 'g722', 'G711', 'MuLaw', 0, 1, True, None, ['mulaw']):
            for function in (audio.encode_pcm16, audio.decode_pcm16,
                             audio.encode_frame, audio.decode_frame):
                with self.assertRaises(audio.AudioCodecError): function(b'', law)
            with self.assertRaises(audio.AudioCodecError): audio.G711Frames(law)

    def test_input_types_views_and_size_are_bounded(self):
        for function in (audio.encode_pcm16, audio.decode_pcm16):
            for bad in (None, 'private-audio-fixture', 0, 3, [1, 2], {'a': 2}):
                with self.assertRaises(audio.AudioCodecError) as error: function(bad)
                self.assertNotIn('private-audio-fixture', str(error.exception))
            for value in (bytearray(b'\0' * 4), memoryview(b'\0' * 4)):
                self.assertEqual(function(value), function(b'\0' * 4))
            with self.assertRaises(audio.AudioCodecError): function(b'\0' * 65537)
            with self.assertRaises(audio.AudioCodecError): function(memoryview(b'\0' * 8)[::2])
            with self.assertRaises(audio.AudioCodecError): function(memoryview(bytearray(8)).cast('H'))
            self.assertIsInstance(function(b'\0' * 65536), bytes)

    def test_module_has_no_camera_sdk_network_or_audio_device_dependency(self):
        tree = ast.parse(Path(audio.__file__).read_text(encoding='utf-8'))
        imports = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import): imports.update(item.name for item in node.names)
            if isinstance(node, ast.ImportFrom): imports.add(node.module)
        self.assertEqual(imports, {'struct'})
        for name in ('start', 'send', 'receive', 'stop', 'session', 'library', 'run'):
            self.assertFalse(hasattr(audio, name))


class Framing(unittest.TestCase):
    def test_encoding_fragments_produce_identical_complete_frames(self):
        pcm = b''.join(struct.pack('<h', (i * 997) % 65536 - 32768) for i in range(320 * 7))
        for law in ENCODE_HASHES:
            expected = [audio.encode_frame(pcm[i:i + 640], law) for i in range(0, len(pcm), 640)]
            for step in (1, 2, 3, 319, 320, 321, 639, 640, 4096):
                instance = audio.G711Frames(law);frames = []
                for offset in range(0, len(pcm), step):
                    frames.extend(instance.feed(pcm[offset:offset + step]))
                    self.assertLess(instance.pending_bytes, 640)
                instance.finish()
                self.assertEqual(frames, expected, (law, step))
                self.assertTrue(instance.closed)

    def test_decoding_fragments_produce_identical_complete_frames(self):
        encoded = (bytes(range(256)) * 5)[:320 * 4]
        for law in ENCODE_HASHES:
            expected = [audio.decode_frame(encoded[i:i + 320], law) for i in range(0, len(encoded), 320)]
            for step in (1, 3, 159, 160, 319, 320, 321, 700):
                instance = audio.G711Frames(law, decode=True);frames = []
                for offset in range(0, len(encoded), step):
                    frames.extend(instance.feed(encoded[offset:offset + step]))
                    self.assertLess(instance.pending_bytes, 320)
                instance.finish();self.assertEqual(frames, expected, (law, step))

    def test_rejected_chunks_leave_pending_data_unchanged(self):
        instance = audio.G711Frames();instance.feed(b'\0')
        for bad in (b'\0' * 65537, 640, 'private-fixture'):
            with self.assertRaises(audio.AudioCodecError): instance.feed(bad)
            self.assertEqual(instance.pending_bytes, 1)
        self.assertEqual(instance.feed(b'\0' * 639), [b'\xff' * 320])
        instance.finish()

    def test_finish_rejects_truncation_clears_and_closes_without_padding(self):
        for decode, count in ((False, 1), (False, 639), (True, 319)):
            instance = audio.G711Frames(decode=decode)
            self.assertEqual(instance.feed(b'\0' * count), [])
            with self.assertRaises(audio.AudioCodecError): instance.finish()
            self.assertTrue(instance.closed);self.assertEqual(instance.pending_bytes, 0)
            for call in (lambda: instance.feed(b''), instance.finish, instance.__enter__):
                with self.assertRaises(audio.AudioCodecError): call()
            instance.close();instance.close()

    def test_context_manager_enforces_complete_finish_and_cleans_on_error(self):
        with audio.G711Frames() as instance:
            self.assertEqual(instance.feed(b'\0' * 640), [b'\xff' * 320])
        self.assertTrue(instance.closed)
        with self.assertRaises(audio.AudioCodecError):
            with audio.G711Frames() as incomplete: incomplete.feed(b'\0')
        self.assertTrue(incomplete.closed);self.assertEqual(incomplete.pending_bytes, 0)
        with self.assertRaisesRegex(RuntimeError, 'caller failed'):
            with audio.G711Frames() as aborted:
                aborted.feed(b'\0');raise RuntimeError('caller failed')
        self.assertTrue(aborted.closed);self.assertEqual(aborted.pending_bytes, 0)

    def test_instances_do_not_share_audio_or_direction(self):
        first=audio.G711Frames();second=audio.G711Frames('alaw', decode=True)
        first.feed(b'\0')
        self.assertEqual(second.pending_bytes, 0)
        self.assertEqual(second.feed(b'\xd5' * 320), [struct.pack('<h', 8) * 320])
        second.finish();self.assertFalse(first.closed);first.close()
        for invalid in (None, 0, 1, 'decode'):
            with self.assertRaises(audio.AudioCodecError): audio.G711Frames(decode=invalid)


if __name__ == '__main__':
    unittest.main()
