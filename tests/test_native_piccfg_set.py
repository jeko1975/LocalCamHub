# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Pure independent fixed-SDK1003 fixtures; no socket/SDK/camera imports."""
import hashlib
import json
from pathlib import Path
import struct
import unittest
from localcamhub_app.cameras.hikvision import camera_native_piccfg_set as encoder
from localcamhub_app.cameras.hikvision import camera_native_piccfg_contract as contract

DATA=(Path(__file__).resolve().parent / 'fixtures' / 'test_piccfg_sdk_contract_fixtures.json').read_bytes()
if hashlib.sha256(DATA).hexdigest()!='e608bef3d30639086c73a73c7a1610197c99fef65d6d999adf375a9ce22234fa':raise ValueError('Synthetic fixture mismatch.')
FIXTURE=json.loads(DATA)
CASES=FIXTURE['cases']
RAW=bytes.fromhex(CASES[0]['input_hex'])
HEADER=bytes(range(32))

class PictureSetContractTests(unittest.TestCase):
    def test_twelve_independent_SDK_requests(self):
        self.assertEqual(len(CASES),12)
        for case in CASES:
            with self.subTest(case=case['name']):
                raw=bytes.fromhex(case['input_hex'])
                if case['request'] is None:
                    with self.assertRaises(encoder.ObservedInputSizeRejected) as caught:
                        encoder.encode_request(HEADER,case['channel'],raw,case['capacity'])
                    self.assertEqual(caught.exception.observed_SDK_error,case['SDK_error_if_false'])
                    continue
                result=encoder.encode_request(HEADER,case['channel'],raw,case['capacity'])
                expected=case['request']
                self.assertEqual(result[32:].hex(),expected['tail_hex'])
                self.assertEqual(len(result),expected['request_bytes'])
                self.assertEqual(hex(struct.unpack_from('!I',result,4)[0]),expected['family'])
                self.assertEqual(hex(struct.unpack_from('!I',result,12)[0]),expected['command'])
                self.assertEqual(struct.unpack_from('!H',result,30)[0],expected['header_channel_BE16'])

    def test_only_exact_measured_size_rejection_has_SDK_error(self):
        for declared,capacity in ((7751,7751),(7751,9999),(99,7751),(7752,0)):
            raw=bytearray(RAW);struct.pack_into('<I',raw,0,declared)
            with self.subTest(declared=declared,capacity=capacity),self.assertRaises(encoder.InputPolicyError) as caught:
                encoder.encode_payload(bytes(raw),capacity)
            self.assertIs(type(caught.exception),encoder.InputPolicyError)
            self.assertFalse(hasattr(caught.exception,'observed_SDK_error'))

    def test_observed_capacity_does_not_reduce_required_actual_input(self):
        self.assertEqual(encoder.encode_payload(RAW,7751),encoder.encode_payload(RAW,7752))
        with self.assertRaises(encoder.InputPolicyError):encoder.encode_payload(RAW[:-1],7751)

    def test_sparse_regions_and_channel_policy_are_explicit(self):
        raw=bytearray(RAW);raw[220]=1
        with self.assertRaises(encoder.InputPolicyError):encoder.encode_payload(bytes(raw))
        raw=bytearray(RAW);raw[768]=2
        with self.assertRaises(encoder.InputPolicyError):encoder.encode_payload(bytes(raw))
        for channel in (True,0,3,64):
            with self.subTest(channel=channel),self.assertRaises(encoder.InputPolicyError):
                encoder.encode_request(HEADER,channel,RAW)

    def test_measured_grid_boundaries_and_linkage_bits(self):
        grid=next(c for c in CASES if c['name']=='motion_grid')
        out=encoder.encode_payload(bytes.fromhex(grid['input_hex']))
        self.assertEqual(out[608:610],b'\x81\x01')
        self.assertEqual(out[620],1)
        self.assertEqual(out[1375],128)
        linkage=next(c for c in CASES if c['name']=='linkages_schedule')
        out=encoder.encode_payload(bytes.fromhex(linkage['input_hex']))
        self.assertEqual(out[120:132],bytes.fromhex('810100000000000000000080'))
        self.assertEqual(out[1624:1632],bytes.fromhex('8101000000000080'))

    def test_only_measured_OSD_pair_transformation(self):
        case=next(c for c in CASES if c['name']=='osd_privacy')
        raw=bytes.fromhex(case['input_hex'])
        self.assertEqual(struct.unpack_from('<HH',raw,7680),(837,1110))
        self.assertEqual(struct.unpack_from('!HH',encoder.encode_payload(raw),1936),(704,576))
        unknown=bytearray(RAW);struct.pack_into('<HH',unknown,7680,838,1110)
        with self.assertRaises(encoder.InputPolicyError) as caught:encoder.encode_payload(bytes(unknown))
        self.assertFalse(hasattr(caught.exception,'observed_SDK_error'))

    def test_reserved_markers_preserved_or_dropped_as_observed(self):
        case=next(c for c in CASES if c['name']=='reserved')
        out=encoder.encode_payload(bytes.fromhex(case['input_hex']))
        self.assertEqual(out[40:104],b'\xff'*64)
        self.assertEqual(out[360:364],b'\xa5\0\0\0')
        self.assertEqual(out[368:380],b'\xff'*12)
        self.assertEqual(out[384:608],b'\xa5'*224)
        self.assertEqual(out[1960:],bytes(8))

    def test_candidate_immutable_input_is_not_SDK_mutation_contract(self):
        with self.assertRaises(encoder.InputPolicyError):encoder.encode_payload(bytearray(RAW))
        for status in (encoder.verification_scope(),FIXTURE):
            self.assertFalse(status['SDK_input_mutation_contract_verified'])
            self.assertFalse(status['SDK_canary_integrity_verified_for_all_profiles'])
        case=next(c for c in CASES if c['name']=='osd_privacy')
        self.assertFalse(case['input_and_canary_unchanged'])
        self.assertFalse(encoder.verification_scope()['full_SDK_contract_verified'])

    def test_eleven_observed_peer_reply_outcomes(self):
        cases=[c for c in CASES if c['peer_sent_event']]
        self.assertEqual(len(cases),11)
        for case in cases:
            with self.subTest(case=case['name']):
                event=case['peer_sent_event']
                result=contract.normalize_completion(bytes.fromhex(event['sent_hex']),event['delivery'])
                self.assertEqual(result['observed_SDK_bool'],case['SDK_bool'])
                self.assertEqual(result['observed_SDK_error_if_false'],case['SDK_error_if_false'])
                self.assertFalse(result['physical_application_verified'])
                self.assertFalse(result['SDK_input_mutation_contract_verified'])

    def test_unknown_replies_and_timeout_have_no_SDK_error(self):
        for frame,completion in ((b'','eof'),(b'','timeout'),
                (struct.pack('!4I',16,0,3,0),'frame'),
                (struct.pack('!4I',17,0,1,0),'frame'),
                (struct.pack('!4I',17,0,1,99)+b'\x80','frame'),
                (struct.pack('!4I',24,0,1,0)+b'\0\0\0\1','eof')):
            with self.subTest(completion=completion),self.assertRaises(contract.UnobservedCompletion) as caught:
                contract.normalize_completion(frame,completion)
            self.assertFalse(hasattr(caught.exception,'observed_SDK_error'))

    def test_second_word_opaque_and_SDK9_origins_distinct(self):
        for word in (0,1,0x12345678,0xffffffff):
            self.assertTrue(contract.normalize_completion(struct.pack('!4I',16,word,1,0))['observed_SDK_bool'])
        negative=contract.normalize_completion(struct.pack('!4I',16,0,0,0))
        truncated=contract.normalize_completion(struct.pack('!4I',24,0,1,0)+bytes(4),'eof')
        self.assertEqual(negative['observed_SDK_error_if_false'],9)
        self.assertEqual(truncated['observed_SDK_error_if_false'],9)
        self.assertNotEqual(negative['origin'],truncated['origin'])
        self.assertTrue(negative['complete_reply']);self.assertFalse(truncated['complete_reply'])

    def test_apply_denied_before_argument_inspection(self):
        class Trap:
            def __getattribute__(self,name):raise AssertionError('Argument access forbidden')
        for module in (encoder,contract):
            with self.assertRaises(encoder.PhysicalWriteBlocked):module.apply(Trap(),allow_physical=True)

if __name__=='__main__':unittest.main()
