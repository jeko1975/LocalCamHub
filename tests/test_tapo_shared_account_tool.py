# Copyright (C) 2026 LocalCamHub contributors; SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Strumento da terminale per l'Account Tapo comune: server finto, nessuna rete."""
import contextlib
import io
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'tools'))
import tapo_shared_account as tool  # noqa: E402

ITEMS = [{'id': 'a', 'label': 'Ingresso', 'host': '192.0.2.11', 'provider': 'tapo'},
         {'id': 'b', 'label': 'Cortile', 'host': '192.0.2.12', 'provider': 'tapo'},
         {'id': 'h', 'label': 'Magazzino', 'host': '192.0.2.13', 'provider': 'hikvision'},
         {'id': 'x', 'label': 'Senza IP', 'host': '', 'provider': 'tapo'}]
REPORT = {'saved': 1, 'message': 'Account salvato su 1 telecamere su 2.', 'items': [
    {'id': 'a', 'label': 'Ingresso', 'status': 'ok_enabled', 'message': 'Accesso confermato.'},
    {'id': 'b', 'label': 'Cortile', 'status': 'closed', 'message': 'Porta RTSP chiusa.'}]}


class FakeServer:
    instances = []
    def __init__(self, data, timeout):
        self.calls = []; FakeServer.instances.append(self)
    def call(self, method, path, body=None):
        self.calls.append((method, path, body))
        return {'items': ITEMS} if method == 'GET' else REPORT


def run(inputs, passwords, argv=()):
    FakeServer.instances = []; out = io.StringIO()
    with patch.object(tool, 'Server', FakeServer), patch('builtins.input', side_effect=inputs), \
            patch.object(tool.getpass, 'getpass', side_effect=passwords), contextlib.redirect_stdout(out):
        code = tool.main(['--data-dir', 'data', *argv])
    return code, out.getvalue(), FakeServer.instances[0].calls


class Tool(unittest.TestCase):
    def test_targets_are_only_tapo_cameras_with_an_address(self):
        self.assertEqual([i['id'] for i in tool.tapo_targets(ITEMS)], ['a', 'b'])
        self.assertEqual([i['id'] for i in tool.tapo_targets(ITEMS, ['b'])], ['b'])
        with self.assertRaises(ValueError):
            tool.tapo_targets(ITEMS, ['h'])

    def test_applies_to_all_tapo_cameras_and_never_prints_the_password(self):
        code, out, calls = run(['fixture-local'], ['fixture-secret', 'fixture-secret'])
        self.assertEqual(code, 0)
        self.assertEqual(calls[1], ('POST', '/api/ip-cameras/shared-account',
                                    {'username': 'fixture-local', 'password': 'fixture-secret', 'ids': ['a', 'b'], 'enable': True}))
        self.assertNotIn('fixture-secret', out); self.assertIn('✓ Ingresso', out); self.assertIn('✗ Cortile', out)

    def test_mismatched_passwords_or_email_user_contact_no_camera(self):
        for inputs, passwords in ((['fixture-local'], ['one', 'two']), (['someone@example.invalid'], [])):
            code, out, calls = run(inputs, passwords)
            self.assertEqual(code, 2); self.assertEqual([c[0] for c in calls], ['GET'])

    def test_credentials_file_skips_prompts_and_is_never_printed(self):
        import tempfile
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / 'tapo.txt'; path.write_bytes(b'fixture-local\r\nfixture-secret\r\n')
            code, out, calls = run([], [], ['--credentials-file', str(path)])
            self.assertEqual(code, 0); self.assertEqual(calls[1][2]['username'], 'fixture-local'); self.assertEqual(calls[1][2]['password'], 'fixture-secret')
            self.assertNotIn('fixture-secret', out)
            path.write_bytes(b'solo-utente\n')
            code, out, calls = run([], [], ['--credentials-file', str(path)])
            self.assertEqual(code, 2); self.assertEqual([c[0] for c in calls], ['GET'])

    def test_no_enable_and_selected_ids(self):
        code, out, calls = run(['fixture-local'], ['p', 'p'], ['--ids', 'b', '--no-enable'])
        self.assertEqual(calls[1][2]['ids'], ['b']); self.assertIs(calls[1][2]['enable'], False)


if __name__ == '__main__':
    unittest.main()
