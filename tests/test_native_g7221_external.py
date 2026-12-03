# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""External G.722.1 pipe wrapper tests with a FAKE codec program.

The fake (FAKE_PROGRAM, written to a temporary folder and run by this Python
interpreter) implements the pipe protocol with a dummy hash transform; it is not
a codec. No real G.722.1 program, DLL, audio device, camera or network is used."""
import json
from pathlib import Path
import sys
import tempfile
import time
import unittest
from localcamhub_app.cameras.hikvision import camera_native_g7221 as framing
from localcamhub_app.cameras.hikvision import camera_native_g7221_external as ext
from localcamhub_app.cameras.hikvision import camera_native_voicetalk as talk

HERE = Path(__file__).resolve().parents[1]
FIXTURE_DIR = Path(__file__).resolve().parent / 'fixtures'
FIXTURE_PATH = FIXTURE_DIR / 'test_g7221_sdk_fixtures.json'
FIXTURES = json.loads(FIXTURE_PATH.read_text(encoding='utf-8'))

FAKE_PROGRAM = r'''
import hashlib, struct, sys, time

def encode(prev, pcm):
    return hashlib.shake_128(b'E' + prev + pcm).digest(40)

def decode(prev, frame):
    return hashlib.shake_128(b'D' + prev + frame).digest(640)

def main(mode, extra):
    rin, rout = sys.stdin.buffer, sys.stdout.buffer
    enc_prev, dec_prev, count = bytes(640), bytes(40), 0
    def reply(op, payload=b'', status=0):
        rout.write(struct.pack('!BcH', status, op, len(payload)) + payload); rout.flush()
    while True:
        head = rin.read(4)
        if len(head) < 4:
            return
        op, rate, length = struct.unpack('!cBH', head)
        payload = rin.read(length)
        if op == b'Q':
            return
        if op == b'H':
            reply(op, b'NOTPIPE' if mode == 'bad_hello' else b'G7221PIPE1 fake'); continue
        count += 1
        if mode == 'crash_on' and count == int(extra):
            sys.exit(3)
        if mode == 'crash_once' and count == 2:   # second frame of the first call, first process only
            import os
            if not os.path.exists(extra):
                open(extra, 'w').close()
                sys.exit(3)
        if mode == 'hang_on' and count == int(extra):
            time.sleep(30)
        if rate != 16:
            reply(op, status=1); continue
        if op == b'E' and length == 640:
            if mode == 'silence' and payload == bytes(640):
                out = bytes.fromhex(extra)
            else:
                out = encode(enc_prev, payload)
            enc_prev = payload
            if mode == 'bad_size':
                out = out[:39]
            if mode == 'bad_status':
                reply(op, status=2); continue
            reply(op, out)
            if mode == 'flood':
                rout.write(b'x' * 10); rout.flush()
        elif op == b'D' and length == 40:
            out = decode(dec_prev, payload); dec_prev = payload; reply(op, out)
        elif op == b'R' and length == 0:
            enc_prev, dec_prev = bytes(640), bytes(40); reply(op)
        else:
            reply(op, status=1)

if __name__ == '__main__':
    main(sys.argv[1] if len(sys.argv) > 1 else 'normal', sys.argv[2] if len(sys.argv) > 2 else '')
'''

_namespace = {}
exec(compile(FAKE_PROGRAM, 'fake_g7221', 'exec'), _namespace)
fake_encode, fake_decode = _namespace['encode'], _namespace['decode']
PYTHON = Path(sys.executable).resolve()
PYTHON_OUTSIDE = not (PYTHON == ext.ROOT or ext.ROOT in PYTHON.parents)


def swap(frame):
    return framing.transmission_order_to_sdk_frame(frame)


@unittest.skipUnless(PYTHON_OUTSIDE, 'The interpreter lives inside the source tree.')
class FakeProgramCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.folder = tempfile.TemporaryDirectory()
        cls.script = str(Path(cls.folder.name) / 'fake_g7221.py')
        Path(cls.script).write_text(FAKE_PROGRAM, encoding='utf-8')

    @classmethod
    def tearDownClass(cls):
        cls.folder.cleanup()

    def encoder(self, *mode, timeout=2.0):
        codec = ext.G7221ExternalEncoder(PYTHON, arguments=[self.script, *mode], timeout=timeout)
        self.addCleanup(codec.close)
        return codec

    def decoder(self, *mode, timeout=2.0):
        codec = ext.G7221ExternalDecoder(PYTHON, arguments=[self.script, *mode], timeout=timeout)
        self.addCleanup(codec.close)
        return codec


class Protocol(FakeProgramCase):
    def test_encode_call_is_two_frames_word_swapped_with_state(self):
        pcm = bytes(range(256)) * 5
        second = bytes(reversed(pcm))
        encoder = self.encoder()
        out1, out2 = encoder.encode_call(pcm), encoder.encode_call(second)
        f1 = fake_encode(bytes(640), pcm[:640]); f2 = fake_encode(pcm[:640], pcm[640:])
        f3 = fake_encode(pcm[640:], second[:640]); f4 = fake_encode(second[:640], second[640:])
        self.assertEqual(out1, swap(f1) + swap(f2))
        self.assertEqual(out2, swap(f3) + swap(f4))
        self.assertEqual(encoder.program_id, 'G7221PIPE1 fake')
        self.assertEqual(encoder.restarts, 0)

    def test_reset_returns_to_start_state(self):
        pcm = bytes(range(256)) * 5
        encoder = self.encoder()
        first = encoder.encode_call(pcm)
        encoder.encode_call(pcm[::-1])
        encoder.reset()
        self.assertEqual(encoder.encode_call(pcm), first)

    def test_decoder_consumes_exactly_80_bytes_and_returns_1280(self):
        data = bytes(range(120))
        decoder = self.decoder()
        pcm = decoder.decode_call(data)
        t1 = framing.sdk_frame_to_transmission_order(data[:40]); t2 = framing.sdk_frame_to_transmission_order(data[40:80])
        self.assertEqual(pcm, fake_decode(bytes(40), t1) + fake_decode(t1, t2))
        self.assertEqual(len(pcm), framing.SDK_PCM_BYTES)

    def test_sdk_size_errors_send_nothing(self):
        decoder = self.decoder('crash_on', '1')
        for bad in (b'', bytes(40), bytes(79)):
            with self.assertRaises(ext.G7221ExternalError) as caught:
                decoder.decode_call(bad)
            self.assertEqual(caught.exception.sdk_error, 17)
        self.assertIsNone(decoder._program)   # never started
        encoder = self.encoder()
        for bad in (bytes(640), bytes(1279), bytes(1281)):
            with self.assertRaises(ext.G7221ExternalError) as caught:
                encoder.encode_call(bad)
            self.assertEqual(caught.exception.sdk_error, 17)
        with self.assertRaises(ext.AudioCodecError):
            encoder.encode_call('pcm')

    def test_context_manager_quits_the_program(self):
        with self.encoder() as encoder:
            encoder.encode_call(bytes(1280))
            process = encoder._program.process
        self.assertIsNotNone(process.wait(timeout=5))
        with self.assertRaises(ext.G7221ExternalError):
            encoder.encode_call(bytes(1280))


class Failures(FakeProgramCase):
    def test_crash_mid_call_raises_without_retry_then_restarts_fresh(self):
        marker = str(Path(self.folder.name) / 'crashed-once')
        encoder = self.encoder('crash_once', marker)   # dies on the second frame of the first call
        pcm = bytes(range(256)) * 5
        with self.assertRaises(ext.G7221ExternalError) as caught:
            encoder.encode_call(pcm)
        self.assertIsNone(caught.exception.sdk_error)
        self.assertIsNone(encoder._program)
        # Next call: restarted before anything is sent, from the start state.
        self.assertEqual(encoder.encode_call(pcm),
                         swap(fake_encode(bytes(640), pcm[:640])) + swap(fake_encode(pcm[:640], pcm[640:])))
        self.assertEqual(encoder.restarts, 1)

    def test_timeout_stops_the_program(self):
        encoder = self.encoder('hang_on', '1', timeout=0.5)
        started = time.monotonic()
        with self.assertRaises(ext.G7221ExternalError):
            encoder.encode_call(bytes(1280))
        self.assertLess(time.monotonic() - started, 5)
        self.assertIsNone(encoder._program)

    def test_wrong_size_status_and_surplus_are_refused(self):
        for mode in ('bad_size', 'bad_status', 'flood', 'bad_hello'):
            with self.subTest(mode):
                encoder = self.encoder(mode, timeout=0.5)
                with self.assertRaises(ext.G7221ExternalError):
                    encoder.encode_call(bytes(1280))
                self.assertIsNone(encoder._program)

    def test_program_that_exits_at_once(self):
        encoder = ext.G7221ExternalEncoder(PYTHON, arguments=['-c', 'pass'], timeout=0.5)
        self.addCleanup(encoder.close)
        with self.assertRaises(ext.G7221ExternalError):
            encoder.encode_call(bytes(1280))


class Paths(unittest.TestCase):
    def test_unsafe_paths_are_refused(self):
        for bad in (None, '', 'g7221.exe', Path('relative/g7221.exe'), 42,
                    str(HERE / 'missing-g7221.exe'), str(HERE),
                    str(Path(ext.__file__))):   # exists, but inside the tree
            with self.subTest(bad=bad), self.assertRaises(ext.G7221ExternalError):
                ext.G7221ExternalEncoder(bad)

    def test_arguments_and_timeouts_are_checked(self):
        if not PYTHON_OUTSIDE:
            self.skipTest('The interpreter lives inside the source tree.')
        for kwargs in ({'arguments': 'x'}, {'arguments': [1]}, {'timeout': 0}, {'timeout': 61}, {'timeout': True}):
            with self.subTest(kwargs), self.assertRaises(ext.G7221ExternalError):
                ext.G7221ExternalEncoder(PYTHON, **kwargs)

    def test_configuration_file(self):
        if not PYTHON_OUTSIDE:
            self.skipTest('The interpreter lives inside the source tree.')
        with tempfile.TemporaryDirectory() as folder:
            config = Path(folder) / 'g7221_codec.json'
            config.write_text(json.dumps({'g7221_executable': str(PYTHON)}), encoding='utf-8')
            self.assertEqual(ext.executable_from_config(config), PYTHON)
            for content in ('{}', '[]', '{"g7221_executable": 5}', 'not json',
                            json.dumps({'g7221_executable': 'relative.exe'})):
                config.write_text(content, encoding='utf-8')
                with self.subTest(content), self.assertRaises(ext.G7221ExternalError):
                    ext.executable_from_config(config)
            with self.assertRaises(ext.G7221ExternalError):
                ext.executable_from_config('g7221_codec.json')
        with self.assertRaises(ext.G7221ExternalError):
            ext.executable_from_config(FIXTURE_DIR / 'test_g7221_sdk_fixtures.json')   # inside the tree


class VoiceTalkWiring(FakeProgramCase):
    def test_g722_packets_only_with_configured_external_encoder(self):
        with self.assertRaises(talk.VoiceTalkError):
            talk.encode_pcm_packets('g722', bytes(1280))
        encoder = self.encoder()
        packets = talk.encode_pcm_packets('g722', bytes(1280), encoder)
        self.assertEqual([len(p) for p in packets], [talk.PACKET_BYTES['g722']])
        self.assertEqual(len(talk.data_packet('g722', packets[0])), 84)
        with self.assertRaises(talk.VoiceTalkError):
            talk.encode_pcm_packets('g722', bytes(640), encoder)


class SelfTest(FakeProgramCase):
    def test_report_against_dll_fixtures(self):
        report = ext.verify_against_sdk_fixtures(PYTHON, FIXTURE_PATH, arguments=[self.script])
        self.assertEqual(len(report['encoder']), len(FIXTURES['encoder']))
        self.assertEqual(len(report['decoder']), len(FIXTURES['decoder']))
        self.assertFalse(report['bit_exact'])
        self.assertEqual(report['matched'], 0)
        self.assertEqual(report['checked'], 2 * len(FIXTURES['encoder']) + len(FIXTURES['decoder']))
        self.assertEqual(report['program_id'], 'G7221PIPE1 fake')

    def test_silence_replay_matches_proving_the_bit_order_conversion(self):
        # A fake that returns the DLL silence frame (converted to transmission order)
        # for silent input reproduces the DLL silence stream bit for bit.
        silence = bytes.fromhex(FIXTURES['encoder'][0]['first_packet_hex'])[:40]
        replay = framing.sdk_frame_to_transmission_order(silence).hex()
        report = ext.verify_against_sdk_fixtures(PYTHON, FIXTURE_PATH, arguments=[self.script, 'silence', replay])
        matched = {item['name']: item['match'] for item in report['encoder']}
        self.assertTrue(matched['silence'])
        self.assertEqual(sum(matched.values()), 1)
        decoded = {item['name']: item for item in report['decoder_of_encoded']}
        self.assertFalse(decoded['silence']['match'])   # dummy decoder
        self.assertIsNone(decoded['sine1k']['match'])

    def test_fixture_path_is_explicit(self):
        with self.assertRaises(TypeError):
            ext.verify_against_sdk_fixtures(PYTHON, arguments=[self.script])
        with self.assertRaises(ext.G7221ExternalError):
            ext.verify_against_sdk_fixtures(PYTHON, None, arguments=[self.script])

    def test_runs_without_the_test_only_vectors_module(self):
        # As from an installed package: audio_codec_test_support is not importable.
        script = (
            'import sys, json\n'
            'sys.modules["audio_codec_test_support"] = None\n'
            'from localcamhub_app.cameras.hikvision import camera_native_g7221_external as ext\n'
            'report = ext.verify_against_sdk_fixtures(sys.argv[1], sys.argv[2], arguments=[sys.argv[3]])\n'
            'print("REPORT " + json.dumps({"checked": report["checked"], "encoder": len(report["encoder"])}))\n')
        import subprocess
        done = subprocess.run([str(PYTHON), '-c', script, str(PYTHON), str(FIXTURE_PATH), str(self.script)],
                              cwd=str(HERE), capture_output=True, text=True, timeout=120)
        line = next((l for l in done.stdout.splitlines() if l.startswith('REPORT ')), None)
        self.assertIsNotNone(line, done.stderr[-2000:])
        result = json.loads(line[7:])
        self.assertEqual(result['encoder'], len(FIXTURES['encoder']))
        self.assertEqual(result['checked'], 2 * len(FIXTURES['encoder']) + len(FIXTURES['decoder']))

    def test_vectors_are_the_ones_the_test_support_exports(self):
        import audio_codec_test_support as vectors
        self.assertIs(vectors.G7221_ENCODER_CASES, ext.G7221_ENCODER_CASES)
        self.assertEqual(vectors.pcm({'kind': 'noise', 'seed': 31337}, 64), ext.vector_pcm({'kind': 'noise', 'seed': 31337}, 64))
        self.assertEqual(vectors.decoder_input({'seed': 7, 'frames': 2}, 80), ext.vector_code_bytes(7, 160))


if __name__ == '__main__':
    unittest.main()
