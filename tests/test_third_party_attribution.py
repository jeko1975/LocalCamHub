# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Apache-2.0 attribution of the pyEzvizApi-derived modules stays consistent across the
module headers, third_party/pyezvizapi/NOTICE and THIRD_PARTY.md."""
from pathlib import Path
import re
import unittest
from runtime_test_support import runtime_source

HERE = Path(__file__).resolve().parents[1]
NOTICE = (HERE / 'third_party' / 'pyezvizapi' / 'NOTICE').read_text(encoding='utf-8')
THIRD_PARTY = (HERE / 'THIRD_PARTY.md').read_text(encoding='utf-8')
MODULES = {'camera_native_auth.py': '605e5bad78b073984cf466b9f2ca6d9e5beb7ba8',
           'camera_native_auth_sdk.py': '06d7783509da10ced86cd04c1ae842a996b08070'}


def section(name):
    """THIRD_PARTY.md text from the first heading or paragraph naming ``name`` to the next heading."""
    match = re.search(r'(?ms)^(?:###? [^\n]*`%s`[^\n]*\n|`%s`)(.*?)(?=^## |\Z)' % (re.escape(name), re.escape(name)), THIRD_PARTY)
    return match.group(0) if match else ''


class PyEzvizApiAttribution(unittest.TestCase):
    def test_module_headers_keep_the_apache_licence_and_point_to_the_notice(self):
        for name, revision in MODULES.items():
            with self.subTest(module=name):
                head = runtime_source(name).read_text(encoding='utf-8')[:1200]
                self.assertTrue(head.startswith('# SPDX-License-Identifier: Apache-2.0'))
                self.assertIn(revision[:8], head)
                self.assertIn('third_party/pyezvizapi/NOTICE', head)

    def test_notice_names_each_module_and_its_revision(self):
        for name, revision in MODULES.items():
            with self.subTest(module=name):
                self.assertIn(name, NOTICE); self.assertIn(revision, NOTICE)
        self.assertIn('Apache License, Version 2.0', NOTICE)
        self.assertTrue((HERE / 'third_party' / 'pyezvizapi' / 'LICENSE').is_file())

    def test_third_party_md_attributes_auth_sdk_completely(self):
        text = section('camera_native_auth_sdk.py')
        self.assertTrue(text, 'no THIRD_PARTY.md entry for camera_native_auth_sdk.py')
        for required in (MODULES['camera_native_auth_sdk.py'], 'Apache License, Version 2.0', 'pyEzvizApi',
                         'third_party/pyezvizapi/NOTICE', 'third_party/pyezvizapi/LICENSE',
                         '_hcnetsdk_command_port_auth_mask', '2026-11-27'):
            with self.subTest(required=required):
                self.assertIn(required, text)


if __name__ == '__main__':
    unittest.main()
