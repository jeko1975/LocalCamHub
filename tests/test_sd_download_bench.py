# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""microSD download, SDK path against native path on the same loopback stream.

test_sd_download_bench_fixtures.json was recorded by tools/sd_download_bench.py: for each
scripted stream, the production SDK download (sd_recordings_sdk.download_raw over the
original HCNetSDK V6.1.9.4) and the production native download (native_recordings.download_raw,
SessionV2) on a loopback fake device. These tests never load the DLL: they re-run the
native side and compare it with what the SDK did (file bytes and outcome).

The SDK model measured there: GetDownloadPos is 100 on the end block (kind 21, also with a
payload) and 200 when the connection ends or stays silent without it (download_raw then
fails); the announced size does not matter; a further 64-byte kind-19 header anywhere in
the stream has its 40-byte IMKH part written into the file; a 16-byte status frame inside
the stream is ignored.
"""
from datetime import datetime, timedelta
import json
from pathlib import Path
import sys
import unittest

from localcamhub_app.cameras.hikvision import camera_native as native

ROOT = Path(__file__).resolve().parents[1]
FIXTURE_DIR = Path(__file__).resolve().parent / 'fixtures'
sys.path.insert(0, str(ROOT / 'tools'))
import sd_download_bench as bench  # noqa: E402

DATA = json.loads((FIXTURE_DIR / 'test_sd_download_bench_fixtures.json').read_text(encoding='utf-8'))
# Same file and success on both sides (long pauses and silences are left to the capture).
SAME_FILE = ('complete', 'announced_double', 'announced_half', 'announced_zero', 'sd_file_short', 'status_frame_mid',
             'end_with_payload', 'second_header_then_end', 'second_header_mid', 'second_header_then_data')
# Both sides fail (the SDK leaves a partial file and raises; the native side removes its file).
BOTH_FAIL = ('no_end_close', 'close_mid', 'second_header_then_close')
# Deliberate native difference: an end block before 1024 bytes is refused (the SDK accepted 40 and 540 bytes).
NATIVE_FLOOR = ('tiny_clip', 'header_only')


class Fixture(unittest.TestCase):
    def test_every_case_was_captured_on_both_sides(self):
        self.assertTrue(DATA['loopback_peer_only'] and DATA['synthetic_only'] and DATA['no_camera_contacted'])
        self.assertEqual(sorted(DATA['cases']), sorted(bench.cases()))
        self.assertEqual(DATA['stream_bytes'], len(bench.expected_bytes()))
        for name, row in DATA['cases'].items():
            for side in ('sdk', 'native'):
                self.assertIn(row[side]['outcome'], ('ok', 'error'), (name, side))

    def test_sdk_model(self):
        cases = DATA['cases']
        for name in SAME_FILE + NATIVE_FLOOR:
            self.assertEqual((cases[name]['sdk']['outcome'], cases[name]['sdk']['positions']['last'][-1]), ('ok', 100), name)
        for name in BOTH_FAIL + ('no_end_silent', 'second_header_then_silent'):
            self.assertEqual((cases[name]['sdk']['outcome'], cases[name]['sdk']['positions']['last'][-1]), ('error', 200), name)
        # The second header's IMKH part (40 bytes) is in the SDK file.
        self.assertEqual(cases['second_header_then_end']['sdk']['file']['size'], len(bench.expected_bytes()) + 40)
        # The production failure before the fix: the native side stopped at the second header.
        before = cases['second_header_then_end']['native']
        if before['outcome'] == 'error':
            self.assertEqual((before['diagnostic']['unexpected_kind'], before['diagnostic']['unexpected_size']), (19, 64))


@unittest.skipUnless(getattr(native, 'SD_SECOND_HEADER_CONTINUES', False), 'camera_native.py SD second-header fix not applied')
class NativeAgainstSdk(unittest.TestCase):
    def run_case(self, name):
        return bench.run_native(bench.cases()[name][0], bench.expected_bytes())

    def test_same_file_as_the_sdk(self):
        for name in SAME_FILE:
            with self.subTest(case=name):
                mine, sdk = self.run_case(name), DATA['cases'][name]['sdk']
                self.assertEqual(mine['outcome'], 'ok')
                self.assertEqual(mine['file'], sdk['file'])

    def test_both_fail(self):
        for name in BOTH_FAIL:
            with self.subTest(case=name):
                self.assertEqual((self.run_case(name)['outcome'], DATA['cases'][name]['sdk']['outcome']), ('error', 'error'))

    def test_native_floor_is_kept(self):
        for name in NATIVE_FLOOR:
            with self.subTest(case=name):
                mine = self.run_case(name)
                self.assertEqual((mine['outcome'], mine['diagnostic']['cause']), ('error', 'invalid_block'))
                self.assertEqual(DATA['cases'][name]['sdk']['outcome'], 'ok')

    def test_second_header_is_counted(self):
        from localcamhub_app.cameras import native_recordings  # noqa: F401  (the production path used by run_native)
        mine = self.run_case('second_header_then_end')
        self.assertEqual(mine['outcome'], 'ok'); self.assertEqual(mine['returned'], len(bench.expected_bytes()) + 40)


class OpenWindow(unittest.TestCase):
    """The OPEN window: the SDK asks for the event end exactly (native_end = end + 3 s in the event)."""

    @staticmethod
    def seconds(window):
        from datetime import datetime
        start, end = (datetime(*w) for w in window)
        return (end - start).total_seconds()

    def test_sdk_requests_the_event_end(self):
        for name, row in DATA['cases'].items():
            with self.subTest(case=name):
                self.assertEqual(self.seconds(row['sdk']['open_window']), 10)

    def test_native_window_follows_the_flag(self):
        from localcamhub_app.cameras import native_recordings
        expected = 10 if getattr(native_recordings, 'REQUEST_END_AS_SDK', False) else 10 + bench.NATIVE_TAIL
        mine = bench.run_native(bench.cases()['complete'][0], bench.expected_bytes())
        self.assertEqual(self.seconds(mine['open_window']), expected)
        if expected == 10:
            # Both sides send the camera time in the PC's own zone. The fixture was captured on a
            # PC at UTC+1 (Rome in November); elsewhere (the CI runs in UTC) shift it by the difference.
            delta = bench.START_TIME.astimezone().utcoffset() - timedelta(hours=1)
            sdk = [list((datetime(*moment) + delta).timetuple()[:6]) for moment in DATA['cases']['complete']['sdk']['open_window']]
            self.assertEqual(mine['open_window'], sdk)

if __name__ == '__main__':
    unittest.main()
