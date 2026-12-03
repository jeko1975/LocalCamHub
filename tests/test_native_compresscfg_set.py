# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Pure SDK1041 request fixtures; no transport or SDK imports."""
import hashlib
import json
from pathlib import Path
import struct
import unittest
from localcamhub_app.cameras.hikvision import camera_native_compresscfg_set as target

DATA = (Path(__file__).resolve().parent / 'fixtures' / 'test_compresscfg_sdk_contract_fixtures.json').read_bytes()
if hashlib.sha256(DATA).hexdigest() != '9b93706ecc7111c1b1a0354cdb9ea80b5f2b00e7f7ac92ef2f36f7b7bc13bcd7':
    raise ValueError('Frozen synthetic fixture mismatch.')
CASES = json.loads(DATA)['cases']
RAW = bytes.fromhex(CASES[0]['input_hex'])
HEADER = bytes(range(32))

class CompressionSetPureTests(unittest.TestCase):
    def test_twelve_fixed_SDK_profiles(self):
        for case in CASES:
            with self.subTest(case=case['name']):
                raw = bytes.fromhex(case['input_hex'])
                if case['request'] is None:
                    with self.assertRaises(target.ObservedInputSizeRejected) as caught:
                        target.encode_request(HEADER, case['channel'], raw, case['capacity'])
                    self.assertEqual(caught.exception.observed_SDK_error, case['SDK_error_if_false'])
                    continue
                request = target.encode_request(HEADER, case['channel'], raw, case['capacity'])
                observed = case['request']
                self.assertEqual(request[32:].hex(), observed['tail_hex'])
                self.assertEqual(len(request), observed['request_bytes'])
                self.assertEqual(hex(struct.unpack_from('!I', request, 4)[0]), observed['family'])
                self.assertEqual(hex(struct.unpack_from('!I', request, 12)[0]), observed['command'])
                self.assertEqual(struct.unpack_from('!H', request, 30)[0], observed['header_channel_BE16'])
                self.assertEqual(raw, bytes.fromhex(case['input_hex']))

    def test_capacity_and_unmeasured_size_policies(self):
        self.assertEqual(target.encode_payload(RAW, 115), target.encode_payload(RAW, 116))
        for declared, capacity in ((115,115), (115,999), (99,115), (116,0)):
            raw = bytearray(RAW)
            struct.pack_into('<I', raw, 0, declared)
            with self.subTest(declared=declared, capacity=capacity), self.assertRaises(target.InputPolicyError) as caught:
                target.encode_payload(bytes(raw), capacity)
            self.assertIs(type(caught.exception), target.InputPolicyError)
            self.assertFalse(hasattr(caught.exception, 'observed_SDK_error'))

    def test_reserved_and_role_specific_streams(self):
        boundary = next(c for c in CASES if c['name'] == 'boundaries')
        body = target.encode_payload(bytes.fromhex(boundary['input_hex']))
        self.assertEqual(body[32], 3)
        self.assertEqual(body[33:60], b'\xff' * 27)
        # The event-enabled fixture independently covers high-bit stream types.
        event = next(c for c in CASES if c['name'] == 'event_enabled')
        self.assertEqual(target.encode_payload(bytes.fromhex(event['input_hex'])).hex(), event['request']['tail_hex'][8:])
        unknown = bytearray(RAW)
        unknown[4] = 2
        with self.assertRaises(target.InputPolicyError) as caught:
            target.encode_payload(bytes(unknown))
        self.assertFalse(hasattr(caught.exception, 'observed_SDK_error'))

    def test_header_and_channel_are_local_policy(self):
        for header, channel in ((bytes(31),1), (HEADER,True), (HEADER,0), (HEADER,65)):
            with self.subTest(channel=channel), self.assertRaises(target.InputPolicyError) as caught:
                target.encode_request(header, channel, RAW)
            self.assertFalse(hasattr(caught.exception, 'observed_SDK_error'))

    def test_physical_apply_never_inspects_input(self):
        class Trap:
            def __getattribute__(self, name):
                raise AssertionError('No argument access allowed')
        with self.assertRaises(target.PhysicalWriteBlocked):
            target.apply(Trap(), allow_physical=True)

if __name__ == '__main__':
    unittest.main()
