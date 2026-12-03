# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Native playback serializers/parsers versus requests captured from the original SDK.

test_playback_sdk_fixtures.json was produced by tools/playback_sdk_capture.py on a
loopback fake device with synthetic inputs only. This test never loads the SDK.
It also checks docs/coverage/playback.json against the family list.
"""
import json
from pathlib import Path
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1]
FIXTURE_DIR = Path(__file__).resolve().parent / 'fixtures'
sys.path.insert(0, str(ROOT / 'tools'))
import playback_sdk_capture as capture  # noqa: E402
import sdk_families as families  # noqa: E402
from localcamhub_app.cameras.hikvision import camera_native_playback as wire  # noqa: E402

FIXTURE = FIXTURE_DIR / 'test_playback_sdk_fixtures.json'
COVERAGE = ROOT / 'docs' / 'coverage' / 'playback.json'
EXT_FIXTURE = FIXTURE_DIR / 'test_playback_ext_sdk_fixtures.json'
CONFIG_FIXTURE = FIXTURE_DIR / 'test_playback_config_sdk_fixtures.json'
STATUSES = {'implemented_loopback', 'sdk_compared', 'not_applicable_available_devices', 'client_side_python_equivalent', 'not_done'}


class FixtureComparisonTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.data = json.loads(FIXTURE.read_text(encoding='utf-8'))

    def test_fixture_is_synthetic_and_loopback_only(self):
        self.assertTrue(self.data['synthetic_only']); self.assertTrue(self.data['loopback_peer_only'])
        self.assertTrue(self.data['no_hardware_calls'])

    def test_every_captured_case_matches_native(self):
        self.assertEqual(capture.compare_data(self.data), [])

    def test_fixture_covers_the_compared_apis(self):
        apis = {case['api'] for case in self.data['cases']}
        for api in ('NET_DVR_FindFile_V30', 'NET_DVR_FindFile_V40', 'NET_DVR_FindFile', 'NET_DVR_GetFileByTime_V40', 'NET_DVR_GetFileByTime',
                    'NET_DVR_GetFileByName', 'NET_DVR_PlayBackByTime_V40', 'NET_DVR_PlayBackByTime', 'NET_DVR_PlayBackByName',
                    'NET_DVR_LockFileByName', 'NET_DVR_UnlockFileByName', 'NET_DVR_UpdateRecordIndex'):
            self.assertIn(api, apis)

    def test_comparison_detects_a_changed_tail(self):
        data = json.loads(json.dumps(self.data))
        case = next(c for c in data['cases'] if c['api'] == 'NET_DVR_GetFileByTime_V40' and c['requests'])
        tail = bytearray.fromhex(case['requests'][0]['tail_hex']); tail[53] ^= 1; case['requests'][0]['tail_hex'] = tail.hex()
        self.assertTrue(capture.compare_data(data))


class CoverageFileTests(unittest.TestCase):
    def test_every_family_name_once_with_valid_status(self):
        rows = json.loads(COVERAGE.read_text(encoding='utf-8'))
        expected = {(kind, name) for kind, name, family, _ in families.assignments(families.load()) if family == 'playback'}
        seen = [(row['kind'], row['name']) for row in rows]
        self.assertEqual(len(seen), len(set(seen))); self.assertEqual(set(seen), expected)
        for row in rows:
            with self.subTest(name=row['name']):
                self.assertIn(row['status'], STATUSES); self.assertTrue(row['evidence'])
                if row['status'] != 'sdk_compared':
                    self.assertTrue(row.get('blocker'))

    def test_sdk_compared_rows_are_backed_by_the_fixture(self):
        rows = json.loads(COVERAGE.read_text(encoding='utf-8'))
        captured = {case['api'] for case in json.loads(FIXTURE.read_text(encoding='utf-8'))['cases']}
        captured |= {case['api'] for case in json.loads(EXT_FIXTURE.read_text(encoding='utf-8'))['cases']}
        config = json.loads(CONFIG_FIXTURE.read_text(encoding='utf-8'))
        verified = {row['name'] for table in (config['gets'], config['sets']) for row in table.values() if row['result'] == 'verified'}
        backing = {'NET_DVR_FindNextFile_V30': 'NET_DVR_FindFile_V30', 'NET_DVR_FindNextFile_V40': 'NET_DVR_FindFile_V40',
                   'NET_DVR_FindClose_V30': 'NET_DVR_FindFile_V30', 'NET_DVR_StopGetFile': 'NET_DVR_GetFileByTime_V40',
                   'NET_DVR_GetDownloadPos': 'NET_DVR_GetFileByTime_V40', 'NET_DVR_PlayBackControl_V40': 'NET_DVR_PlayBackByTime_V40',
                   'NET_DVR_StopPlayBack': 'NET_DVR_PlayBackByTime_V40', 'NET_DVR_SetPlayDataCallBack_V40': 'NET_DVR_PlayBackByTime_V40',
                   'NET_DVR_FindNextFile': 'NET_DVR_FindFile', 'NET_DVR_FindClose': 'NET_DVR_FindFile',
                   'NET_DVR_FindNextEvent': 'NET_DVR_FindFileByEvent', 'NET_DVR_FindNextEvent_V40': 'NET_DVR_FindFileByEvent_V40',
                   'NET_DVR_FindNextEvent_V50': 'NET_DVR_FindFileByEvent_V50', 'NET_DVR_FindNextFile_V50': 'NET_DVR_FindFile_V50',
                   'NET_DVR_FindNextPicture': 'NET_DVR_FindPicture', 'NET_DVR_FindNextPicture_V40': 'NET_DVR_FindPicture',
                   'NET_DVR_FindNextPicture_V50': 'NET_DVR_FindPicture', 'NET_DVR_CloseFindPicture': 'NET_DVR_FindPicture',
                   'NET_DVR_FindNextLabel': 'NET_DVR_FindRecordLabel', 'NET_DVR_StopFindLabel': 'NET_DVR_FindRecordLabel',
                   'NET_DVR_StopSearch': 'NET_DVR_SmartSearch'}
        # Later captures of the remaining playback functions (loopback bench, synthetic data).
        captured |= set(json.loads((FIXTURE_DIR / 'test_fn_preview_alarm_sdk_fixtures.json').read_text(encoding='utf-8'))['playback'])
        devfam = json.loads((FIXTURE_DIR / 'test_devfam_sdk_fixtures.json').read_text(encoding='utf-8'))['functions']
        variants = {}
        for name, row in devfam.items():
            variants.setdefault(name.split(':')[0], []).append(row['result'] == 'verified')
        captured |= {name for name, results in variants.items() if all(results)}
        rest = json.loads((FIXTURE_DIR / 'test_rest_functions_sdk_fixtures.json').read_text(encoding='utf-8'))['sections']
        if rest.get('backup_progress'):
            backing.update({'NET_DVR_GetBackupProgress': 'NET_DVR_BackupByTime', 'NET_DVR_StopBackup': 'NET_DVR_BackupByTime'})
        for row in rows:
            if row['status'] == 'sdk_compared':
                with self.subTest(name=row['name']):
                    if row['kind'] == 'command':
                        self.assertIn(row['name'], verified)
                    else:
                        self.assertIn(backing.get(row['name'], row['name']), captured)

    def test_unmeasured_names_are_not_claimed(self):
        rows = {row['name']: row for row in json.loads(COVERAGE.read_text(encoding='utf-8'))}
        for name in wire.UNMEASURED_READS | wire.WRITE_CLASS:
            with self.subTest(name=name):
                self.assertNotIn(rows[name]['status'], ('sdk_compared', 'implemented_loopback'))


if __name__ == '__main__':
    unittest.main()
