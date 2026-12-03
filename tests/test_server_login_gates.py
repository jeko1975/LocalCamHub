# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Login reply bits versus the SDK calls the server uses (no DLL, no network).

test_server_login_gates_fixtures.json was written by tools/server_login_gates_capture.py: every
bit of the second login reply set alone on the synthetic body, the original HCNetSDK on a
loopback fake device, every call of docs/SERVER_SDK_SURFACE.md recorded (requests and results).
A bit that changes one of those calls is a login gate: the native production code must handle
it (send the same thing, or refuse before any I/O). Every (bit, call) pair of the fixture must be
either handled (HANDLED: a check on the native code) or listed in PENDING_DIFF, the gates whose
production fix was handed over as a diff (production modules are not changed here). When the
diff lands, the PENDING_DIFF entry must move to HANDLED: the test says so.
"""
import importlib
import json
from pathlib import Path
import struct
import unittest

FIXTURE = Path(__file__).resolve().parent / 'fixtures' / 'test_server_login_gates_fixtures.json'
DATA = json.loads(FIXTURE.read_text(encoding='utf-8'))

# The calls of docs/SERVER_SDK_SURFACE.md exercised by the capture.
SERVER_CALLS = {'GET1067_ch1', 'GET1067_ch2', 'SET1068_ch1', 'SET1068_ch2', 'GET1002_ch1', 'SET1003_ch1', 'GET1040_ch1',
                'SET1041_ch1', 'GET3237_ch1', 'SET3238_ch1', 'GET1004_ch1', 'SET1005_ch1', 'ability1', 'ability8', 'ability9',
                'ability14', 'GET_DEVICECFG_V40', 'GET_HDCFG_V40', 'stdxml_services', 'FindFile_V30', 'FindFile_V40',
                'GetFileByTime_V40'}
IMAGE_CALLS = ('GET1067_ch1', 'GET1067_ch2', 'SET1068_ch1', 'SET1068_ch2')
# Production gates: call -> (module, constant, expected (byte, mask)) the native code must declare.
PRODUCTION_GATES = {**{call: ('camera_native_ccdparamcfg', 'IMAGE_LOGIN_GATE', (65, 0x08)) for call in IMAGE_CALLS},
                    'GET_HDCFG_V40': ('camera_native_diagnostics', 'DISKS_LOGIN_GATE', (64, 0x10)),
                    'stdxml_services': ('camera_native_stdxml', 'STDXML_LOGIN_GATE', (79, 0x01))}
# Gates handed over as a diff and not yet applied (none left).
PENDING_DIFF = set()


def device_info_ignores_login_cells(bit):
    """GET_DEVICECFG_V40: the SDK writes login bytes 63/64 into structure bytes 133/137; the native
    device_info() must not depend on those reply bytes (it does not report those fields)."""
    from localcamhub_app.cameras.hikvision import camera_native_diagnostics as diagnostics
    body = bytearray(180); struct.pack_into('!I', body, 0, 180); body[140:145] = b'BENCH'
    base = diagnostics.device_info(bytes(body))
    for offset in (133, 137):
        changed = bytearray(body); changed[offset] = 0xA5
        if diagnostics.device_info(bytes(changed)) != base:
            return False
    return bit.split('.')[0] in ('63', '64')


def image_form_equals_the_sdk(bit, call):
    """65.3: the native image GET/SET requests under that login equal the SDK's (command,
    family, size, header channel, tail digest), on the capture's structure and channel."""
    import hashlib
    import sys
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'tools'))
    import server_login_gates_capture as capture
    from localcamhub_app.cameras.hikvision import camera_native_ccdparamcfg as reader
    from localcamhub_app.cameras.hikvision import camera_native_ccdparamcfg_set as writer
    from localcamhub_app.cameras.hikvision import camera_native_settings as settings
    login = bytearray(DATA['login_body_size']); login[65] |= 0x08

    class Device:
        login_info = bytes(login); first = 1

        def command(self, number, tail=b''):
            return struct.pack('!4I', 32 + len(tail), 0x63000000, 0, number) + bytes(16) + tail
    channel = int(call.split('_ch')[1])
    if call.startswith('GET'):
        packet = reader.request_packet(Device(), channel)
    else:
        abi = settings.view('image', capture.panel_body('image'))
        packet = writer.encode_request(Device().command(writer.WIRE_SET)[:32], channel, abi, writer.SIZE,
                                       channel_tail=reader.channel_tail_form(Device()))
    native = [[struct.unpack_from('!I', packet, 12)[0], struct.unpack_from('!I', packet, 4)[0], len(packet),
               struct.unpack_from('!H', packet, 30)[0], hashlib.sha256(packet[32:]).hexdigest()]]
    return native == DATA['changed_bits'][bit]['result'][call]['requests']


def disks_form_equals_the_sdk(bit, call):
    """64.4: the native disk GET under that login equals the SDK's request (lChannel 0xFFFFFFFF)."""
    import hashlib
    from localcamhub_app.cameras.hikvision import camera_native_diagnostics as diagnostics
    login = bytearray(DATA['login_body_size']); login[64] |= 0x10

    class Device:
        login_info = bytes(login)

        def command(self, number, tail=b''):
            return struct.pack('!4I', 32 + len(tail), 0x63000000, 0, number) + bytes(16) + tail
    packet = diagnostics.disks_request(Device())
    native = [[struct.unpack_from('!I', packet, 12)[0], struct.unpack_from('!I', packet, 4)[0], len(packet),
               struct.unpack_from('!H', packet, 30)[0], hashlib.sha256(packet[32:]).hexdigest()]]
    return native == DATA['changed_bits'][bit]['result'][call]['requests']


def declared(call):
    module, name, expected = PRODUCTION_GATES[call]
    return getattr(importlib.import_module(f'localcamhub_app.cameras.hikvision.{module}'), name, None) == expected


class ServerLoginGates(unittest.TestCase):
    def test_every_server_call_was_measured_and_succeeded(self):
        self.assertEqual(set(DATA['calls']), SERVER_CALLS)
        for name, row in DATA['reference'].items():
            with self.subTest(call=name):
                self.assertTrue(row.get('ok', row.get('handle_valid')), row)
                self.assertTrue(row['requests'])
        self.assertTrue(DATA['loopback_peer_only'] and DATA['synthetic_only'])
        self.assertEqual(DATA['login_body_size'], 252)
        self.assertEqual(DATA['login_refused_bits'], [[73, 6]])

    def test_every_measured_gate_is_handled_natively_or_pending(self):
        unhandled, now_handled = [], []
        for bit, row in sorted(DATA['changed_bits'].items()):
            for call in row['calls']:
                if call == 'GET_DEVICECFG_V40' and device_info_ignores_login_cells(bit):
                    continue
                if call in IMAGE_CALLS and bit == '65.3' and declared(call) and image_form_equals_the_sdk(bit, call):
                    continue
                if call == 'GET_HDCFG_V40' and bit == '64.4' and declared(call) and disks_form_equals_the_sdk(bit, call):
                    continue
                handled = call in PRODUCTION_GATES and PRODUCTION_GATES[call][2][0] == int(bit.split('.')[0]) \
                    and PRODUCTION_GATES[call][2][1] == 1 << int(bit.split('.')[1]) and declared(call)
                if handled and (bit, call) in PENDING_DIFF:
                    now_handled.append((bit, call))
                elif not handled and (bit, call) not in PENDING_DIFF:
                    unhandled.append((bit, call))
        self.assertEqual(unhandled, [], 'login bits that change a server SDK call without a native handling')
        self.assertEqual(now_handled, [], 'gate fixed natively: remove it from PENDING_DIFF')

    def test_pending_entries_are_measured(self):
        measured = {(bit, call) for bit, row in DATA['changed_bits'].items() for call in row['calls']}
        self.assertLessEqual(PENDING_DIFF, measured)


if __name__ == '__main__':
    unittest.main()
