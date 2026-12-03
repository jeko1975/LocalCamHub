# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""tools/sd_pyezvizapi_check.py: read-only SQLite URI for local, mapped-drive and UNC paths."""
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'tools'))
import sd_pyezvizapi_check as tool  # noqa: E402


class ReadonlyUri(unittest.TestCase):
    @unittest.skipUnless(os.name == 'nt', 'Windows paths')
    def test_mapped_drive_keeps_the_letter(self):
        self.assertEqual(tool.readonly_uri('X:\\data\\camera_archive.sqlite3'),
                         'file:///X:/data/camera_archive.sqlite3?mode=ro')

    @unittest.skipUnless(os.name == 'nt', 'Windows paths')
    def test_unc_path_has_an_empty_authority(self):
        uri = tool.readonly_uri('\\\\192.0.2.10\\share\\a b#.sqlite3')
        self.assertEqual(uri, 'file:////192.0.2.10/share/a%20b%23.sqlite3?mode=ro')

    def test_opens_read_only_and_reads_replay_failures(self):
        with tempfile.TemporaryDirectory() as folder:
            database = os.path.join(folder, 'a #b.sqlite3')
            db = sqlite3.connect(database)
            with db:
                db.execute('CREATE TABLE replay_failures (id TEXT, reason TEXT)')
                db.execute("INSERT INTO replay_failures VALUES ('x', 'incomplete_transfer')")
            db.close()
            self.assertEqual(tool.failed_ids(database), {'x'})
            db = sqlite3.connect(tool.readonly_uri(database), uri=True)
            try:
                with self.assertRaises(sqlite3.OperationalError):
                    db.execute("INSERT INTO replay_failures VALUES ('y', 'z')")
            finally:
                db.close()


if __name__ == '__main__':
    unittest.main()
