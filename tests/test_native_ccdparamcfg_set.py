# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Pure SET1068 request fixtures captured independently from the original DLL."""
import hashlib
import json
from pathlib import Path
import struct
import unittest
from localcamhub_app.cameras.hikvision import camera_native_ccdparamcfg_set as target

DATA = (Path(__file__).resolve().parent / 'fixtures' / 'test_ccdparamcfg_sdk_contract_fixtures.json').read_bytes()
if hashlib.sha256(DATA).hexdigest() != '73a0c9652c8189f324e5903d59828d58a6c34b869a8b262d8855371f79fa1746':
    raise ValueError('Frozen synthetic fixture mismatch.')
CASES = json.loads(DATA)['cases']
RAW = bytes.fromhex(CASES[0]['input_hex'])


class CCDSetPureTests(unittest.TestCase):
    def test_twelve_original_SDK_request_profiles(self):
        self.assertEqual(len(CASES), 12)
        for case in CASES:
            with self.subTest(case=case['name']):
                raw = bytes.fromhex(case['input_hex'])
                request = case['request']
                if request is None:
                    with self.assertRaises(target.ObservedInputSizeRejected) as caught:
                        target.encode_request(bytes(32), case['channel'], raw, case['capacity'])
                    self.assertEqual(caught.exception.observed_SDK_error, case['SDK_error_if_false'])
                else:
                    header = bytes.fromhex(request['header_hex'])
                    expected = header + bytes.fromhex(request['tail_hex'])
                    self.assertEqual(target.encode_request(header, case['channel'], raw, case['capacity']), expected)

    def test_reserved_and_endian_independent_fixture(self):
        expected = bytes.fromhex(CASES[0]['request']['tail_hex'])
        self.assertEqual(target.encode_payload(RAW), expected)
        self.assertEqual(expected[16:20], bytes.fromhex('caa5805b'))
        self.assertEqual(expected[40:44], bytes.fromhex('421df8d3'))
        self.assertEqual(expected[14:16] + expected[30:32] + expected[86:88] + expected[104:108], bytes(10))
        boundary = next(c for c in CASES if c['name'] == 'all_boundary_and_reservedFF')
        self.assertEqual(target.encode_payload(bytes.fromhex(boundary['input_hex'])).hex(), boundary['request']['tail_hex'])
        self.assertEqual(target.encode_payload(bytes.fromhex(boundary['input_hex']))[144:152], b'\xff' * 8)

    def test_capacity151_is_not_allocation151_and_unknown_profiles_are_local(self):
        self.assertEqual(target.encode_payload(RAW, 151), target.encode_payload(RAW, 152))
        for declared, capacity in ((151,151), (151,999), (99,151), (152,0)):
            raw = bytearray(RAW)
            struct.pack_into('<I', raw, 0, declared)
            with self.subTest(declared=declared, capacity=capacity), self.assertRaises(target.InputPolicyError) as caught:
                target.encode_payload(raw, capacity)
            self.assertIs(type(caught.exception), target.InputPolicyError)
            self.assertFalse(hasattr(caught.exception, 'observed_SDK_error'))
        for raw, capacity in ((RAW[:-1], 151), (RAW, True), (None, 152)):
            with self.assertRaises(target.InputPolicyError):
                target.encode_payload(raw, capacity)

    def test_channel_header_and_input_preservation(self):
        for channel in (-1, 0, 1, 64):
            raw = bytearray(RAW)
            header = bytearray(range(32))
            before = (bytes(raw), bytes(header))
            packet = target.encode_request(header, channel, raw)
            self.assertEqual(len(packet), 184)
            self.assertEqual(struct.unpack_from('!H', packet, 30)[0], channel & 0xffff)
            self.assertEqual((bytes(raw), bytes(header)), before)
        for header, channel in ((bytes(31),1), (bytes(32),True), (bytes(32),65), (bytes(32),65535)):
            with self.assertRaises(target.InputPolicyError) as caught:
                target.encode_request(header, channel, RAW)
            self.assertFalse(hasattr(caught.exception, 'observed_SDK_error'))

    def test_physical_apply_rejects_before_argument_access(self):
        class Trap:
            def __getattribute__(self, name):
                raise AssertionError('Input access forbidden')
        with self.assertRaises(target.PhysicalWriteBlocked):
            target.apply(Trap(), allow_physical=True)


if __name__ == '__main__':
    unittest.main()
