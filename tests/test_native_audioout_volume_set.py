"""Pure SET3238 encoder regression fixtures; no transport, sockets or SDK."""
from pathlib import Path
import json,struct,unittest
from localcamhub_app.cameras.hikvision import camera_native_audioout_volume_set as target

CASES=json.loads((Path(__file__).resolve().parent / 'fixtures' / 'test_audioout_sdk_contract_fixtures.json').read_text(encoding='utf-8'))['cases']
HEADER=bytes.fromhex(next(case['request']['header_hex'] for case in CASES if case['request']))
RAW=struct.pack('<I',68)+bytes([50])+bytes(63)

class PureEncoderTests(unittest.TestCase):
    def test_twelve_actual_SDK_input_and_request_fixtures(self):
        for case in CASES:
            with self.subTest(case=case['name']):
                raw=bytes.fromhex(case['input_hex'])
                if case['request'] is None:
                    with self.assertRaises(target.ObservedInputSizeRejected) as found:
                        target.encode_request(HEADER,case['channel'],raw,capacity=case['capacity'])
                    self.assertEqual(found.exception.observed_SDK_error,case['SDK_error_if_false'])
                else:
                    request=case['request']
                    self.assertEqual(target.encode_request(HEADER,case['channel'],raw),
                        bytes.fromhex(request['header_hex']+request['tail_hex']))
                self.assertTrue(case['input_and_canary_unchanged'])

    def test_three_unmeasured_size_combinations_have_no_SDK_mapping(self):
        for declared,capacity in ((99,67),(67,999),(67,67)):
            with self.subTest(declared=declared,capacity=capacity):
                raw=struct.pack('<I',declared)+bytes([50])+bytes(63)
                with self.assertRaises(target.InputPolicyError) as found:
                    target.encode_request(HEADER,1,raw,capacity=capacity)
                self.assertIs(type(found.exception),target.InputPolicyError)
                self.assertFalse(hasattr(found.exception,'observed_SDK_error'))

    def test_reserved_normalization_unknown_volume_and_input_immutable(self):
        raw=bytearray(struct.pack('<I',68)+bytes([255])+bytes([255])*63);before=raw[:]
        self.assertEqual(target.encode_payload(raw),bytes.fromhex('00440000ff')+bytes(63))
        self.assertEqual(raw,before)

    def test_strict_local_header_channel_and_buffer_policies(self):
        for channel in (0,65,True,'1',None):
            with self.assertRaises(target.InputPolicyError):target.encode_request(HEADER,channel,RAW)
        for header in (bytes(31),bytes(33),bytearray(32),None):
            with self.assertRaises(target.InputPolicyError):target.encode_request(header,1,RAW)
        for raw in (bytes(67),bytes(69),None,[0]*68):
            with self.assertRaises(target.InputPolicyError):target.encode_payload(raw)
        with self.assertRaises(target.InputPolicyError):target.encode_payload(RAW,capacity=999)

    def test_physical_apply_denied_before_argument_access(self):
        class Trap:
            def __getattribute__(self,name):raise AssertionError('Must not inspect')
        with self.assertRaises(target.PhysicalWriteBlocked):target.apply(Trap(),allow_physical=True)

if __name__=='__main__':unittest.main()
