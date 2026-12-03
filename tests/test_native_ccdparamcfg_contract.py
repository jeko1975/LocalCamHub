# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Pure SET1068 completion subset; no SDK, socket or TestCase cross-imports."""
import hashlib
import json
from pathlib import Path
import struct
import unittest
from localcamhub_app.cameras.hikvision import camera_native_ccdparamcfg_contract as target

DATA = (Path(__file__).resolve().parent / 'fixtures' / 'test_ccdparamcfg_sdk_contract_fixtures.json').read_bytes()
if hashlib.sha256(DATA).hexdigest() != '73a0c9652c8189f324e5903d59828d58a6c34b869a8b262d8855371f79fa1746':
    raise ValueError('Frozen synthetic fixture mismatch.')
CASES = [c for c in json.loads(DATA)['cases'] if c['request'] is not None]


class CCDContractPureTests(unittest.TestCase):
    def test_eleven_observed_SDK_completion_profiles(self):
        self.assertEqual(len(CASES), 11)
        for case in CASES:
            with self.subTest(case=case['name']):
                out = target.normalize_completion(bytes.fromhex(case['received_synthetic_fixture_hex']), case['completion'])
                self.assertEqual(out['observed_SDK_bool'], case['SDK_bool'])
                self.assertEqual(out['observed_SDK_error_if_false'], case['SDK_error_if_false'])
                self.assertFalse(out['physical_application_verified'])
                self.assertFalse(out['full_SDK_contract_verified'])

    def test_second_word_is_opaque_local_policy(self):
        for word in (0, 1, 0x12345678, 0xffffffff):
            self.assertTrue(target.normalize_completion(struct.pack('!4I',16,word,1,0))['observed_SDK_bool'])
        self.assertTrue(target.normalize_completion(struct.pack('!4I',17,0xffffffff,1,99) + b'\x7f')['observed_SDK_bool'])

    def test_SDK9_origins_remain_distinct(self):
        outcomes = {}
        for name in ('status0', 'truncated_ack_eof', 'no_ack_peer_hold2s_then_eof'):
            case = next(c for c in CASES if c['name'] == name)
            out = target.normalize_completion(bytes.fromhex(case['received_synthetic_fixture_hex']), case['completion'])
            self.assertEqual(out['observed_SDK_error_if_false'], 9)
            outcomes[name] = out
        self.assertEqual(len({o['origin'] for o in outcomes.values()}), 3)
        self.assertTrue(outcomes['status0']['complete_reply'])
        self.assertFalse(outcomes['truncated_ack_eof']['complete_reply'])
        self.assertFalse(outcomes['no_ack_peer_hold2s_then_eof']['complete_reply'])

    def test_unobserved_timeout_missing_provenance_and_frames_get_no_SDK_code(self):
        for raw, completion in ((b'', 'timeout'), (b'', 'eof'), (b'partial', 'eof'),
                                (struct.pack('!4I',16,0,3,0), 'frame'),
                                (struct.pack('!4I',17,0,1,99) + b'\x80', 'frame'),
                                (struct.pack('!4I',17,0,1,0), 'frame')):
            with self.subTest(completion=completion), self.assertRaises(target.UnobservedCompletion) as caught:
                target.normalize_completion(raw, completion)
            self.assertFalse(hasattr(caught.exception, 'observed_SDK_error'))

    def test_physical_apply_never_inspects_or_calls_input(self):
        class Trap:
            def __getattribute__(self, name):
                raise AssertionError('Input access forbidden')
        with self.assertRaises(target.PhysicalWriteBlocked):
            target.apply(Trap(), allow_physical=True)


if __name__ == '__main__':
    unittest.main()
