# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Get/SetAlarmSubscribe answers against the SDK capture (section 'alarm_subscribe_status' of
test_rest_functions_sdk_fixtures.json, recorded by tools/rest_functions_sdk_capture.py from
HCNetSDK V6.1.9.4 on a loopback fake device with synthetic data, 2026-12-01): which kind-166
block ends the call with which SDK error, and which ones the SDK keeps waiting past. The
success form was never found, so the functions themselves stay not done."""
import json
from pathlib import Path
import struct
import sys
import unittest

from localcamhub_app.cameras.hikvision import camera_native_fn_device as device_fn

ROOT = Path(__file__).resolve().parents[1]
FIXTURE_DIR = Path(__file__).resolve().parent / 'fixtures'
sys.path.insert(0, str(ROOT / 'tools'))
import rest_functions_sdk_capture as capture  # noqa: E402

SECTION = json.loads((FIXTURE_DIR / 'test_rest_functions_sdk_fixtures.json').read_text(encoding='utf-8'))['sections']['alarm_subscribe_status']


def payload(status, length):
    import fn_maintenance_sdk_capture as fm
    return (struct.pack('!3I', 0, 0, status) + fm.SUBSCRIBE_XML * 2)[:length]


class AlarmSubscribeAnswers(unittest.TestCase):
    def test_every_status_maps_like_the_sdk(self):
        self.assertTrue(SECTION['handle_ok'])
        expected = [s for s in capture.SUBSCRIBE_STATUSES if s != 1]
        self.assertEqual(sorted(SECTION['get'], key=int), [str(s) for s in sorted(expected)])
        for api, rows, command in (('get', SECTION['get'], 0x117000), ('set', SECTION['set'], 0x117001)):
            for status, (ok, error, waited, requests) in rows.items():
                with self.subTest(api=api, status=status):
                    self.assertEqual((ok, waited, requests), (0, False, [command]))
                    self.assertEqual(device_fn.alarm_subscribe_error(166, payload(int(status), 64)), error)

    def test_short_payloads_and_status_1_are_not_answers(self):
        for length, rows in SECTION['lengths'].items():
            for status, (ok, error, waited, _requests) in rows.items():
                with self.subTest(length=length, status=status):
                    data = payload(int(status), int(length))
                    if waited:
                        self.assertEqual(error, 10)  # the SDK kept waiting until its receive timeout
                        with self.assertRaises(device_fn.NotMeasuredDevice):
                            device_fn.alarm_subscribe_error(166, data)
                    else:
                        self.assertEqual(device_fn.alarm_subscribe_error(166, data), error)
        self.assertTrue(SECTION['lengths']['27']['7'][2]); self.assertFalse(SECTION['lengths']['28']['7'][2])
        with self.assertRaises(device_fn.NotMeasuredDevice):
            device_fn.alarm_subscribe_error(165, payload(7, 64))


if __name__ == '__main__':
    unittest.main()
