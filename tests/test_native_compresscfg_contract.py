# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Pure observed SDK1041 completion fixtures; no socket or SDK dependency."""
import hashlib
import json
from pathlib import Path
import struct
import unittest
from localcamhub_app.cameras.hikvision import camera_native_compresscfg_contract as target

DATA = (Path(__file__).resolve().parent / 'fixtures' / 'test_compresscfg_sdk_contract_fixtures.json').read_bytes()
if hashlib.sha256(DATA).hexdigest() != '9b93706ecc7111c1b1a0354cdb9ea80b5f2b00e7f7ac92ef2f36f7b7bc13bcd7':
    raise ValueError('Frozen synthetic fixture mismatch.')
CASES = [c for c in json.loads(DATA)['cases'] if c['request'] is not None]

class CompressionContractPureTests(unittest.TestCase):
    def test_eleven_observed_completion_profiles(self):
        self.assertEqual(len(CASES), 11)
        for case in CASES:
            with self.subTest(case=case['name']):
                outcome = target.normalize_completion(bytes.fromhex(case['received_hex']), case['completion'])
                self.assertEqual(outcome['observed_SDK_bool'], case['SDK_bool'])
                self.assertEqual(outcome['observed_SDK_error_if_false'], case['SDK_error_if_false'])
                self.assertFalse(outcome['physical_application_verified'])
                self.assertFalse(outcome['full_SDK_contract_verified'])

    def test_second_word_is_opaque(self):
        for word in (0, 1, 0x12345678, 0xffffffff):
            frame = struct.pack('!4I', 16, word, 1, 0)
            self.assertTrue(target.normalize_completion(frame)['observed_SDK_bool'])

    def test_SDK9_keeps_distinct_observed_origins(self):
        outcomes = {}
        for name in ('status0', 'truncated_ack_eof', 'no_ack_timeout'):
            case = next(c for c in CASES if c['name'] == name)
            outcome = target.normalize_completion(bytes.fromhex(case['received_hex']), case['completion'])
            self.assertEqual(outcome['observed_SDK_error_if_false'], 9)
            outcomes[name] = outcome
        self.assertEqual(len({r['origin'] for r in outcomes.values()}), 3)
        self.assertTrue(outcomes['status0']['complete_reply'])
        self.assertFalse(outcomes['truncated_ack_eof']['complete_reply'])
        self.assertIn('observed_after_peer_2s_hold', outcomes['no_ack_timeout']['origin'])
        self.assertFalse(outcomes['no_ack_timeout']['complete_reply'])

    def test_unobserved_timeout_and_frames_have_no_SDK_error(self):
        for frame, completion in ((b'', 'timeout'), (struct.pack('!4I',16,0,3,0),'frame'),
                                  (struct.pack('!4I',17,0,1,0),'frame'), (b'partial','eof')):
            with self.subTest(completion=completion), self.assertRaises(target.UnobservedCompletion) as caught:
                target.normalize_completion(frame, completion)
            self.assertFalse(hasattr(caught.exception, 'observed_SDK_error'))

    def test_physical_apply_never_inspects_input(self):
        class Trap:
            def __getattribute__(self, name):
                raise AssertionError('No argument access allowed')
        with self.assertRaises(target.PhysicalWriteBlocked):
            target.apply(Trap(), allow_physical=True)

if __name__ == '__main__':
    unittest.main()
