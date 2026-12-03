# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""docs/SERVER_SDK_SURFACE.md matches the production code: what the server reaches, which
module loads HCNetSDK and which SDK functions the production code names. No DLL, no camera."""
import ast
from pathlib import Path
import re
import unittest

ROOT = Path(__file__).resolve().parents[1]
DOC = (ROOT / 'docs' / 'SERVER_SDK_SURFACE.md').read_text(encoding='utf-8')
ENTRY_POINTS = ('localcamhub', 'video_server', 'client', 'avvia_vid', 'avvia_vid_update', 'localcamhub_mcp',
                'plate_worker', 'plate_worker_alt')
MODULES = {path.stem: path for path in ROOT.glob('*.py')}


def imports(path):
    found = set()
    for node in ast.walk(ast.parse(path.read_text(encoding='utf-8'))):
        if isinstance(node, ast.Import):
            found.update(alias.name.split('.')[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
            found.add(node.module.split('.')[0])
    return {name for name in found if name in MODULES}


def reachable():
    seen, stack = set(), [name for name in ENTRY_POINTS if name in MODULES]
    while stack:
        name = stack.pop()
        if name not in seen:
            seen.add(name); stack.extend(imports(MODULES[name]) - seen)
    return seen


def sdk_names(module):
    return set(re.findall(r'\bNET_DVR_[A-Za-z0-9_]+\b', MODULES[module].read_text(encoding='utf-8')))


class ServerSdkSurface(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.reached = reachable()
        cls.documented = set(re.findall(r'^\| (NET_DVR_[A-Za-z0-9_]+) \|', DOC, re.M))

    def test_only_sd_recordings_sdk_loads_the_dll(self):
        loaders = {name for name in self.reached
                   if re.search(r"HCNetSDK\.dll|['\"]HCNetSDK['\"]", MODULES[name].read_text(encoding='utf-8'))}
        self.assertEqual(loaders, {'sd_recordings_sdk'})

    def test_production_sdk_calls_are_the_documented_table(self):
        # camera_native_* modules only name SDK functions in comments and tables (they never load
        # the DLL, see the test above); every other reached module is production code.
        named = set().union(*(sdk_names(name) for name in self.reached if not name.startswith('camera_native')))
        self.assertEqual(named, self.documented)
        self.assertEqual(len(self.documented), 19)

    def test_sd_search_is_native_and_the_download_follows_the_documented_flag(self):
        import sd_recordings
        for name in ('recording_routes', 'stream_recordings', 'camera_archive', 'motion_recording', 'camera_routes'):
            self.assertNotIn('sd_recordings_sdk', imports(MODULES[name]), name)
        text = MODULES['sd_recordings'].read_text(encoding='utf-8')
        self.assertIn('native_recordings.list_events', text)
        self.assertIn('native_recordings.download_raw', text)  # native download kept behind the flag
        self.assertIn('sd_recordings_sdk.download_raw', text)
        # Production switch (owner, 2026-11-30): native download by default, SDK only as the way back.
        self.assertIs(sd_recordings.WORKER_DOWNLOAD_SDK, False)
        self.assertIn('**nativo in produzione** (`WORKER_DOWNLOAD_SDK = False`)', DOC)

    def test_settings_paths_are_as_documented(self):
        import camera_control as control
        self.assertEqual(control.NATIVE_DEFAULT_GROUPS, frozenset(control.GROUPS))
        for key in control.GROUPS:
            for lens in (1, 2, 3, 4):
                self.assertEqual(control.settings_path(key, lens), 'native', (key, lens))
        for key, (get, put, _, _) in control.GROUPS.items():
            self.assertIn(f'| {get} / {put} |', DOC, key)

    def test_no_default_path_loads_the_sdk(self):
        # After the production switch the only routes to sd_recordings_sdk are the two documented ways
        # back: _native_settings=False (Python-only argument of camera_control.run) and
        # WORKER_DOWNLOAD_SDK=True. Every other reached module leaves the adapter alone.
        import camera_control as control
        import sd_recordings
        self.assertFalse(sd_recordings.WORKER_DOWNLOAD_SDK)
        self.assertEqual({control.settings_path(key, lens) for key in control.GROUPS for lens in (1, 2, 3, 4)}, {'native'})
        sdk_session_callers = {name for name in self.reached
                               if re.search(r'\bsd\.session\(', MODULES[name].read_text(encoding='utf-8'))}
        self.assertEqual(sdk_session_callers, {'camera_control'})
        self.assertIn("settings_session(row) if path=='native' else sd.session(row)", MODULES['camera_control'].read_text(encoding='utf-8'))
        self.assertIn('nessuna via\npredefinita del server carica la DLL', DOC)

    def test_ptz_and_snapshot_use_onvif(self):
        self.assertIn('camera_onvif', imports(MODULES['camera_control']))
        self.assertIn('camera_onvif', imports(MODULES['camera_snapshot']))
        self.assertNotIn('sd_recordings_sdk', imports(MODULES['camera_snapshot']))


if __name__ == '__main__':
    unittest.main()
