# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Bench capture tools: argument parsers, --sdk-log-dir honoured, nonzero exit and no write
when the bench login fails, atomic fixture writes, temp-folder cleanup, PC audio opt-in.

The original SDK is never loaded: ``sdk_oracle.Sdk.load`` is replaced by a fake. Fake
devices listen on 127.0.0.1 only; no camera is contacted."""
from contextlib import contextmanager
import importlib
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

TOOLS = Path(__file__).resolve().parents[1] / 'tools'
if str(TOOLS) not in sys.path:
    sys.path.insert(0, str(TOOLS))
import capture_io as cio  # noqa: E402
import sdk_oracle  # noqa: E402

# tool -> argv prefix (subcommand) used for a capture run
TOOLS_UNDER_TEST = {
    'audio_sdk_capture': [], 'audio_transfer_sdk_capture': [], 'voicecom_sdk_capture': [],
    'audio_config_sdk_capture': ['capture'], 'g7221_sdk_capture': [], 'playback_sdk_capture': ['capture'],
    'playback_ext_sdk_capture': ['capture'], 'playback_config_sdk_capture': ['capture'], 'preview_sdk_capture': [],
    'alarm_sdk_capture': [], 'serial_sdk_capture': [], 'maintenance_sdk_capture': ['capture'],
    'runtime_sdk_capture': [], 'session_sdk_capture': [], 'ability_sdk_capture': [], 'stdxml_sdk_capture': [],
    'session_lifetime_bench': [], 'recordcfg_sdk_capture': ['capture'], 'ptz_sdk_capture': [],
    'ptz_sdk_capture_extended': ['capture'],
}
OUT_FLAG = {name: '--output' for name in ('alarm_sdk_capture', 'serial_sdk_capture', 'runtime_sdk_capture', 'session_sdk_capture',
                                          'ability_sdk_capture', 'stdxml_sdk_capture', 'session_lifetime_bench')}


class Loaded(Exception):
    pass


class FakeSdk:
    """Stands in for the original SDK: every bench login is refused."""
    dll_sha256 = '0' * 64

    def __init__(self, *args, **kwargs):
        self.kwargs = kwargs

    @contextmanager
    def login(self, device, **kwargs):
        raise sdk_oracle.LoginUnavailable('synthetic refusal')
        yield  # pragma: no cover

    def fn(self, name, argtypes, restype):
        return lambda *args: -1 if 'Login' in name else 0

    def last_error(self):
        return 7

    def cleanup(self):
        pass


def tool(name):
    return importlib.import_module(name)


class Parsers(unittest.TestCase):
    def setUp(self):
        for name in ('stdout', 'stderr'):
            quiet = patch.object(sys, name, io.StringIO()); quiet.start(); self.addCleanup(quiet.stop)

    def test_every_tool_exposes_its_parser_and_main_argv(self):
        for name, prefix in TOOLS_UNDER_TEST.items():
            with self.subTest(tool=name):
                module = tool(name)
                parser = module.build_parser()
                args = parser.parse_args(prefix + ['--sdk-dir', 'C:/outside-repo/sdk'])
                self.assertEqual(args.sdk_dir, 'C:/outside-repo/sdk')
                self.assertIn('argv', module.main.__code__.co_varnames[:module.main.__code__.co_argcount])

    def test_sdk_log_dir_is_honoured_wherever_it_is_accepted(self):
        accepted = []
        for name, prefix in TOOLS_UNDER_TEST.items():
            module = tool(name)
            try:
                module.build_parser().parse_args(prefix + ['--sdk-dir', 'x', '--sdk-log-dir', 'y'])
            except SystemExit:
                continue  # not accepted: nothing to honour
            accepted.append(name)
            if name == 'ptz_sdk_capture_extended':
                continue  # checked below: its capture runs children
            calls = []

            def load(folder, **kwargs):
                calls.append(kwargs); raise Loaded()
            with self.subTest(tool=name), tempfile.TemporaryDirectory() as folder, \
                    patch.object(sdk_oracle.Sdk, 'load', side_effect=load):
                with self.assertRaises(Loaded):
                    module.main(prefix + ['--sdk-dir', folder, '--sdk-log-dir', str(Path(folder) / 'log')])
                self.assertEqual(calls[0].get('log_dir'), str(Path(folder) / 'log'))
        self.assertTrue({'audio_sdk_capture', 'audio_transfer_sdk_capture', 'voicecom_sdk_capture', 'ptz_sdk_capture'} <= set(accepted))

    def test_extended_ptz_capture_forwards_the_log_dir_to_its_children(self):
        module = tool('ptz_sdk_capture_extended')
        seen = []

        def run(command, **kwargs):
            seen.append(command)
            raise module.subprocess.TimeoutExpired(command, 1)
        args = module.build_parser().parse_args(['capture', '--sdk-dir', 'x', '--sdk-log-dir', 'logs'])
        with patch.object(module.subprocess, 'run', side_effect=run):
            module._child(args, 'std')
        self.assertEqual(seen[0][-2:], ['--sdk-log-dir', 'logs'])
        calls = []
        with patch.object(sdk_oracle.Sdk, 'load', side_effect=lambda folder, **kw: calls.append(kw) or (_ for _ in ()).throw(Loaded())):
            with self.assertRaises(Loaded):
                module.capture_handles(module.build_parser().parse_args(['one', '--sdk-dir', 'x', '--sdk-log-dir', 'logs', '--item', 'handles']))
        self.assertEqual(calls[0]['log_dir'], 'logs')


class LoginFailure(unittest.TestCase):
    def setUp(self):
        for name in ('stdout', 'stderr'):
            quiet = patch.object(sys, name, io.StringIO()); quiet.start(); self.addCleanup(quiet.stop)

    def run_tool(self, name, extra=(), **patches):
        module = tool(name)
        with tempfile.TemporaryDirectory() as folder:
            out = Path(folder) / 'fixture.json'
            out.write_text('{"previous": true}\n', encoding='utf-8')
            argv = TOOLS_UNDER_TEST[name] + ['--sdk-dir', folder, OUT_FLAG.get(name, '--out'), str(out), *extra]
            with patch.object(sdk_oracle.Sdk, 'load', FakeSdk), patch.multiple(module, **patches) if patches else _nothing():
                try:
                    code = module.main(argv)
                except SystemExit as exit_:
                    code = exit_.code
            self.assertEqual(out.read_text(encoding='utf-8'), '{"previous": true}\n', 'fixture overwritten')
            self.assertEqual(sorted(p.name for p in Path(folder).iterdir()), ['fixture.json'], 'temporary file left')
        return code

    def test_bench_tools_exit_nonzero_and_keep_the_fixture(self):
        for name in ('playback_sdk_capture', 'playback_ext_sdk_capture', 'ptz_sdk_capture', 'ability_sdk_capture',
                     'stdxml_sdk_capture', 'preview_sdk_capture', 'alarm_sdk_capture', 'serial_sdk_capture',
                     'audio_transfer_sdk_capture', 'voicecom_sdk_capture'):
            with self.subTest(tool=name):
                self.assertEqual(self.run_tool(name), cio.LOGIN_FAILED)

    def test_child_process_tools_exit_nonzero_and_keep_the_fixture(self):
        refused = lambda *args, **kwargs: {'login_unavailable': 'synthetic refusal'}  # noqa: E731
        for name in ('audio_config_sdk_capture', 'playback_config_sdk_capture', 'maintenance_sdk_capture', 'ptz_sdk_capture_extended'):
            with self.subTest(tool=name):
                self.assertEqual(self.run_tool(name, _child=refused), cio.LOGIN_FAILED)

    def test_wrapped_tools_turn_a_refused_login_into_the_exit_code(self):
        def refuse(argv=None):
            raise sdk_oracle.LoginUnavailable('synthetic refusal')
        for name in ('runtime_sdk_capture', 'session_sdk_capture', 'session_lifetime_bench', 'ability_sdk_capture', 'stdxml_sdk_capture'):
            with self.subTest(tool=name), patch.object(tool(name), '_capture_main', refuse):
                self.assertEqual(tool(name).main([]), cio.LOGIN_FAILED)

    def test_recordcfg_login_refusal_exits_with_the_login_code(self):
        module = tool('recordcfg_sdk_capture')

        class Lib:
            def NET_DVR_Login_V40(self, *args):
                return -1

            def NET_DVR_GetLastError(self):
                return 7

            def NET_DVR_Cleanup(self):
                return 1
        from localcamhub_app.cameras import sd_recordings as sd
        self.assertEqual(self.run_tool('recordcfg_sdk_capture', load_sdk=lambda folder: (Lib(), sd, '0' * 64)), cio.LOGIN_FAILED)
        self.assertTrue(module)


@contextmanager
def _nothing():
    yield


class AtomicWrites(unittest.TestCase):
    def setUp(self):
        for name in ('stdout', 'stderr'):
            quiet = patch.object(sys, name, io.StringIO()); quiet.start(); self.addCleanup(quiet.stop)

    def test_replace_and_failed_serialisation_keep_the_old_file(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'f.json'
            cio.write_json_atomic(path, {'a': 1}, indent=1)
            self.assertEqual(path.read_bytes(), b'{\n "a": 1\n}\n')
            with self.assertRaises(TypeError):
                cio.write_json_atomic(path, {'a': object()})
            self.assertEqual(json.loads(path.read_text(encoding='utf-8')), {'a': 1})
            with patch.object(cio.os, 'replace', side_effect=OSError('disk')), self.assertRaises(OSError):
                cio.write_text_atomic(path, 'new')
            self.assertEqual(json.loads(path.read_text(encoding='utf-8')), {'a': 1})
            self.assertEqual([p.name for p in Path(folder).iterdir()], ['f.json'])

    def test_partial_capture_never_replaces_an_existing_fixture(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'f.json'; path.write_text('old', encoding='utf-8')
            self.assertFalse(cio.write_partial_json(path, {'x': 1}, 'test'))
            self.assertEqual(path.read_text(encoding='utf-8'), 'old')
            fresh = Path(folder) / 'new.json'
            self.assertTrue(cio.write_partial_json(fresh, {'x': 1}, 'test'))


class AudioTransferScratch(unittest.TestCase):
    def setUp(self):
        for name in ('stdout', 'stderr'):
            quiet = patch.object(sys, name, io.StringIO()); quiet.start(); self.addCleanup(quiet.stop)

    def test_scenario_folders_are_removed(self):
        module = tool('audio_transfer_sdk_capture')
        with tempfile.TemporaryDirectory() as temp:
            with patch.object(tempfile, 'tempdir', temp):
                for _ in range(3):
                    with self.assertRaises(sdk_oracle.LoginUnavailable):
                        module.run(FakeSdk(), 'upload', [], b'RIFF')
            self.assertEqual([p for p in Path(temp).iterdir() if p.name.startswith('lch-audio-transfer-')], [])


class VoicePcAudioOptIn(unittest.TestCase):
    def run_main(self, out, *extra):
        module = tool('voicecom_sdk_capture')
        calls = []

        def guarded(name):
            def call(*args, **kwargs):
                calls.append(name)
                return {'send': {}, 'callback': {}} if name == 'voicecom' else {}
            return call
        with patch.object(sdk_oracle.Sdk, 'load', FakeSdk), \
                patch.multiple(module, voicecom=guarded('voicecom'), client_audio=guarded('client_audio'),
                               mr_set_callback=guarded('mr_set_callback')):
            code = module.main(['--sdk-dir', 'x', '--out', str(out), *extra])
        return code, calls

    def test_pc_audio_is_skipped_by_default_and_said(self):
        with tempfile.TemporaryDirectory() as folder:
            out = Path(folder) / 'voice.json'
            with patch('sys.stdout') as stdout:
                code, calls = self.run_main(out)
            self.assertEqual(code, 0)
            self.assertNotIn('voicecom', calls); self.assertNotIn('client_audio', calls); self.assertIn('mr_set_callback', calls)
            printed = ''.join(str(c.args[0]) for c in stdout.write.call_args_list if c.args)
            self.assertIn('--allow-pc-audio', printed)
            data = json.loads(out.read_text(encoding='utf-8'))
            self.assertFalse(data['pc_audio_opened']); self.assertFalse(data['voicecom']['captured'])
            self.assertFalse(data['client_audio']['captured']); self.assertFalse(data['audio_content_stored'])
            out.write_text('full fixture', encoding='utf-8')
            with patch('sys.stdout'), patch('sys.stderr'):
                self.run_main(out)
            self.assertEqual(out.read_text(encoding='utf-8'), 'full fixture')  # partial never replaces it

    def test_pc_audio_runs_only_with_the_flag(self):
        with tempfile.TemporaryDirectory() as folder:
            out = Path(folder) / 'voice.json'
            with patch('sys.stdout'):
                code, calls = self.run_main(out, '--allow-pc-audio')
            self.assertEqual(code, 0)
            self.assertIn('voicecom', calls); self.assertIn('client_audio', calls)
            self.assertTrue(json.loads(out.read_text(encoding='utf-8'))['pc_audio_opened'])


if __name__ == '__main__':
    unittest.main()
