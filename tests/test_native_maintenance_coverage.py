# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""docs/coverage/maintenance.json is complete and consistent with the native tables."""
import json
from pathlib import Path
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'tools'))
import sdk_families as families  # noqa: E402
from localcamhub_app.cameras.hikvision import camera_native_maintenance as maintenance  # noqa: E402
from localcamhub_app.cameras.hikvision import camera_native_maintenance_config as config  # noqa: E402

STATUSES = {'implemented_loopback', 'sdk_compared', 'not_applicable_available_devices', 'client_side_python_equivalent', 'not_done'}
ENTRIES = json.loads((ROOT / 'docs' / 'coverage' / 'maintenance.json').read_text(encoding='utf-8'))


class Coverage(unittest.TestCase):
    def test_every_family_name_exactly_once(self):
        expected = {(kind, name) for kind, name, family, _ in families.assignments(families.load()) if family == 'maintenance'}
        listed = [(item['kind'], item['name']) for item in ENTRIES]
        self.assertEqual(len(listed), len(set(listed)))
        self.assertEqual(set(listed), expected)

    def test_fields_and_statuses(self):
        for item in ENTRIES:
            with self.subTest(name=item['name']):
                self.assertIn(item['status'], STATUSES)
                self.assertTrue(item['evidence'])
                if item['status'] != 'sdk_compared':
                    self.assertTrue(item.get('blocker'))
                self.assertNotIn('physically verified', item['evidence'].lower())

    def test_sdk_compared_commands_are_generated_layouts(self):
        data = families.load()
        numbers = {i['name']: int(i['reference_identifiers'][0]) for i in data['configuration_commands'] if i.get('reference_identifiers')}
        for item in ENTRIES:
            if item['kind'] == 'command' and item['status'] == 'sdk_compared':
                table = config.GETS if '_GET_' in item['name'] else config.SETS
                self.assertIn(numbers[item['name']], table, item['name'])

    def test_sdk_compared_functions_are_measured_controls(self):
        measured = {maintenance.CONTROLS[name]['sdk'] for name in maintenance.MEASURED_CONTROL_WIRE}
        for item in ENTRIES:
            if item['kind'] == 'function' and item['status'] == 'sdk_compared':
                self.assertIn(item['name'], measured)


if __name__ == '__main__':
    unittest.main()
