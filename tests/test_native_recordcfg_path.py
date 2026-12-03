# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Server recording save path (GET1004 -> SET1005) against the original SDK.

The fixture was recorded by tools/recordcfg_path_capture.py from HCNetSDK V6.1.9.4 on a
loopback fake peer with synthetic data: the SDK read a camera-shaped GET1004 reply, the
same change was made on its structure and NET_DVR_SetDVRConfig(1005) sent the request.
The native request is what camera_native_recordcfg_set.apply sends (prepare +
encode_request). These tests never load the DLL and never contact a camera.
"""
import json
from pathlib import Path
import sys
import unittest
from localcamhub_app.cameras.hikvision import camera_native_recordcfg_set as target
from localcamhub_app.cameras.hikvision import camera_native_recordcfg_contract as contract

ROOT = Path(__file__).resolve().parents[1]
FIXTURE_DIR = Path(__file__).resolve().parent / 'fixtures'
sys.path.insert(0, str(ROOT / 'tools'))
import recordcfg_path_capture as capture  # noqa: E402

DATA = json.loads((FIXTURE_DIR / 'test_recordcfg_path_sdk_fixtures.json').read_text(encoding='utf-8'))
TAIL = 4  # BE32 channel before the body


def native_tail(case):
    abi, _wire, _changed = target.prepare(capture.camera_wire(case['wire']), case['changes'])
    return target.encode_request(bytes(32), case['channel'], abi)[32:]


def differing(case):
    sdk = bytes.fromhex(case['SDK_tail_hex']); native = native_tail(case)
    return {k - TAIL for k in range(len(sdk)) if native[k] != sdk[k]}


class RecordingPath(unittest.TestCase):
    def test_capture_was_synthetic_and_loopback_only(self):
        self.assertTrue(DATA['loopback_peer_only']); self.assertTrue(DATA['synthetic_only']); self.assertTrue(DATA['no_camera_contacted'])
        self.assertEqual(len([c for c in DATA['cases'] if 'SDK_tail_hex' in c]), 120)

    def test_camera_shaped_replies_give_the_sdk_request_byte_for_byte(self):
        # Reserved bytes zero and the intelligent type as wire 9, as the camera samples.
        cases = [c for c in DATA['cases'] if c['wire'] == 'plain']
        self.assertEqual(len(cases), 40)
        for case in cases:
            with self.subTest(changes=case['changes'], channel=case['channel']):
                self.assertTrue(case['SDK_get_ok'] and case['SDK_set_ok'])
                self.assertEqual(case['SDK_family_command_channel'], [target.FAMILY, target.WIRE_SET, case['channel']])
                self.assertEqual(native_tail(case).hex(), case['SDK_tail_hex'])

    def test_known_differences_are_exactly_reserved_bytes_and_type6(self):
        # apply passes the wire through (owner decision 2026-11-27, exact restoration); the
        # SDK zeroes the reserved bytes and sends type 6 as the wire alias 9.
        for case in DATA['cases']:
            if case['wire'] == 'reserved':
                with self.subTest(case=case['changes']):
                    self.assertTrue(differing(case) <= set(target.RESERVED_OFFSETS))
                    self.assertTrue(differing(case))
            elif case['wire'] == 'type6':
                with self.subTest(case=case['changes']):
                    wire = capture.camera_wire('type6')
                    sixes = {k for k in target.TYPE_OFFSETS if wire[k] == target.SDK_INTELLIGENT_TYPE}
                    self.assertTrue(differing(case) <= sixes)

    def test_the_measured_ack_is_accepted_by_both(self):
        for case in DATA['cases']:
            if 'SDK_set_ok' in case:
                self.assertTrue(case['SDK_set_ok'])
        self.assertTrue(contract.normalize_completion(capture.ACK)['accepted'])


if __name__ == '__main__':
    unittest.main()
