# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""GET_HDCFG_V40 under both login forms against the SDK (no DLL, no network).

test_disks_login_form_fixtures.json was written by tools/server_login_gates_capture.py
--disks-form: with bit 4 of login reply byte 64 clear (0x111050) and set (0x116119), the request
for lChannel 0xFFFFFFFF/0/1/2 and the structure the SDK returns for six synthetic replies.
"""
import json
from pathlib import Path
import struct
import sys
import unittest

from localcamhub_app.cameras.hikvision import camera_native_diagnostics as diagnostics

ROOT = Path(__file__).resolve().parents[1]
FIXTURE_DIR = Path(__file__).resolve().parent / 'fixtures'
sys.path.insert(0, str(ROOT / 'tools'))
import server_login_gates_capture as capture  # noqa: E402

DATA = json.loads((FIXTURE_DIR / 'test_disks_login_form_fixtures.json').read_text(encoding='utf-8'))


def device(gated):
    login = bytearray(252)
    if gated:
        login[64] |= 0x10

    class Device:
        login_info = bytes(login)

        def command(self, number, tail=b''):
            return struct.pack('!4I', 32 + len(tail), 0x63000000, 0, number) + bytes(16) + tail
    return Device()


def fields(packet):
    return [struct.unpack_from('!I', packet, 12)[0], struct.unpack_from('!I', packet, 4)[0], len(packet),
            struct.unpack_from('!H', packet, 30)[0], packet[32:].hex()]


class DisksLoginForm(unittest.TestCase):
    def test_the_gate_is_the_measured_bit(self):
        self.assertEqual(list(diagnostics.DISKS_LOGIN_GATE), DATA['login_gate'])
        self.assertFalse(diagnostics.disks_gated(device(False)))
        self.assertTrue(diagnostics.disks_gated(device(True)))

    def test_native_request_equals_the_sdk_for_the_probe_channel(self):
        for label, gated in (('plain', False), ('gated', True)):
            rows = [row for row in DATA['rows'][label] if row['channel'] == diagnostics.DISKS_GATED_CHANNEL]
            self.assertEqual(len(rows), 6)
            for row in rows:
                with self.subTest(form=label, body=row['body']):
                    self.assertTrue(row['ok'])
                    self.assertEqual([fields(diagnostics.disks_request(device(gated)))], row['requests'])

    def test_same_reply_and_same_structure_in_both_forms(self):
        self.assertEqual(DATA['rows']['gated_accepted_lengths'], [[4760, 'be32']])
        plain, gated = DATA['rows']['plain'], DATA['rows']['gated']
        self.assertEqual(len(plain), len(gated))
        for a, b in zip(plain, gated):
            self.assertEqual((a['body'], a['channel'], a['returned']), (b['body'], b['channel'], b['returned']))
            self.assertEqual(a['sdk_structure_sha256'], b['sdk_structure_sha256'])
        import hashlib
        self.assertEqual([hashlib.sha256(body).hexdigest() for body in capture.disks_bodies()], DATA['bodies_sha256'])

    def test_disks_reads_one_reply_in_either_form(self):
        body = capture.disks_bodies()[3]
        for gated in (False, True):
            dev = device(gated); sent = []

            class Wire:
                def __enter__(self):return self

                def __exit__(self, *exc):return False

                def send(self, data):sent.append(bytes(data))

                def frame(self):return (0, 1, 0, body)
            dev.wire = lambda: Wire()
            result = diagnostics.Diagnostics(dev).disks()
            self.assertEqual(result, diagnostics.disk_info(body))
            self.assertEqual(sent, [diagnostics.disks_request(dev)])


if __name__ == '__main__':
    unittest.main()
