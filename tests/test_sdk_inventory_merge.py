# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""tools/sdk_inventory_merge.load_coverage: which coverage entry wins for one name."""
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'tools'))
import sdk_inventory_merge as merge  # noqa: E402


def entry(status, blocker=''):
    return {'kind': 'command', 'name': 'NET_DVR_GET_X', 'status': status, 'evidence': status, 'blocker': blocker}


class LoadCoverage(unittest.TestCase):
    def load(self, files):
        with tempfile.TemporaryDirectory() as folder:
            for name, items in files.items():
                (Path(folder) / name).write_text(json.dumps(items), encoding='utf-8')
            with mock.patch.object(merge, 'COVERAGE_DIR', Path(folder)):
                return merge.load_coverage()[('command', 'NET_DVR_GET_X')]

    def test_stronger_class_wins_whatever_the_file(self):
        got = self.load({'alarm.json': [entry('sdk_compared')], 'zz_round.json': [entry('not_done', 'b')]})
        self.assertEqual(got['source'], 'alarm.json')

    def test_later_round_replaces_first_round_at_equal_class(self):
        got = self.load({'alarm.json': [entry('not_done', 'old generic')], 'bulk_config.json': [entry('not_done', 'measured')]})
        self.assertEqual((got['source'], got['blocker']), ('bulk_config.json', 'measured'))

    def test_between_later_round_files_the_first_stays(self):
        got = self.load({'bulk_config.json': [entry('not_done', 'a')], 'fn_maintenance_getset.json': [entry('not_done', 'b')]})
        self.assertEqual(got['source'], 'bulk_config.json')

    def test_first_round_never_replaces_a_later_round_entry(self):
        got = self.load({'bulk_config.json': [entry('not_done', 'measured')], 'ptz.json': [entry('not_done', 'old')]})
        self.assertEqual(got['source'], 'bulk_config.json')


if __name__ == '__main__':
    unittest.main()
