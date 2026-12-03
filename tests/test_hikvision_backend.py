# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Scelta del backend Hikvision: nativo per default, SDK ufficiale solo da server.json/ambiente.

Nessuna DLL caricata: si verificano la validazione, la via delle impostazioni e il fatto che
i campi di una richiesta non possano cambiarla.
"""
import os
import unittest
from unittest.mock import patch

from localcamhub_app.cameras import camera_backend
from localcamhub_app.cameras import camera_control as control


class BackendChoice(unittest.TestCase):
    def test_default_is_native(self):
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop(camera_backend.ENVIRONMENT, None)
            self.assertEqual(camera_backend.hikvision(), 'native')
        for value in (None, ''):
            self.assertEqual(camera_backend.validate(value), 'native')

    def test_only_known_values(self):
        for value in ('SDK', 'dll', 'auto', 1, True, ['sdk']):
            with self.subTest(value=value), self.assertRaises(ValueError):
                camera_backend.validate(value)
        with patch.dict(os.environ, {camera_backend.ENVIRONMENT: 'hcnetsdk'}):
            with self.assertRaises(ValueError):
                camera_backend.hikvision()

    def test_configure_sets_the_environment_for_workers(self):
        with patch.dict(os.environ, {}, clear=False):
            self.assertEqual(camera_backend.configure({'hikvision_backend': 'sdk'}), 'sdk')
            self.assertEqual(os.environ[camera_backend.ENVIRONMENT], 'sdk')
            self.assertEqual(camera_backend.configure({}), 'native')
            self.assertEqual(os.environ[camera_backend.ENVIRONMENT], 'native')


class SettingsPath(unittest.TestCase):
    def test_native_unless_the_server_chose_the_sdk(self):
        for choice, expected in (('native', 'native'), ('sdk', 'sdk')):
            with patch.dict(os.environ, {camera_backend.ENVIRONMENT: choice}):
                self.assertEqual({control.settings_path(key, lens) for key in control.GROUPS for lens in (1, 2, 3, 4)}, {expected})

    def test_private_argument_of_the_test_tools_still_wins(self):
        with patch.dict(os.environ, {camera_backend.ENVIRONMENT: 'sdk'}):
            self.assertEqual(control.settings_path('image', 1, True), 'native')
        with patch.dict(os.environ, {camera_backend.ENVIRONMENT: 'native'}):
            self.assertEqual(control.settings_path('image', 1, False), 'sdk')

    def test_request_fields_cannot_choose_the_backend(self):
        seen = []
        def session(path, row):
            seen.append(path)
            raise control.sd.RecordingError('stop')
        with patch.dict(os.environ, {camera_backend.ENVIRONMENT: 'native'}), patch.object(control, '_settings_session', session):
            with self.assertRaises(control.sd.RecordingError):
                control.run({'host': '127.0.0.1'}, {'action': 'read', 'lens': 1, 'hikvision_backend': 'sdk', 'backend': 'sdk'})
        self.assertEqual(seen, ['native'])


if __name__ == '__main__':
    unittest.main()
