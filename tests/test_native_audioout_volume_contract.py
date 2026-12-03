"""Pure SET3238 completion fixtures; no transport, sockets or SDK."""
from pathlib import Path
import json,struct,unittest
from localcamhub_app.cameras.hikvision import camera_native_audioout_volume_contract as target

CASES=json.loads((Path(__file__).resolve().parent / 'fixtures' / 'test_audioout_sdk_contract_fixtures.json').read_text(encoding='utf-8'))['cases']

class PureCompletionTests(unittest.TestCase):
    def test_ten_actual_SDK_completion_fixtures(self):
        measured=[case for case in CASES if case['request'] is not None]
        self.assertEqual(len(measured),10)
        for case in measured:
            with self.subTest(case=case['name']):
                result=target.normalize_completion(bytes.fromhex(case['received_hex']),case['completion'])
                self.assertEqual(result['observed_SDK_bool'],case['SDK_bool'])
                self.assertEqual(result['observed_SDK_error_if_false'],case['SDK_error_if_false'])
                self.assertFalse(result['physical_application_verified'])

    def test_second_reply_word_opaque_local_policy(self):
        for opaque in (0,1,0x12345678,0xffffffff):
            result=target.normalize_completion(struct.pack('!4I',16,opaque,1,0))
            self.assertTrue(result['observed_SDK_bool'])
            self.assertFalse(result['full_SDK_contract_verified'])

    def test_unmeasured_profiles_fail_without_error_mapping(self):
        for status,returned,payload in ((1,99,b''),(1,3,bytes(8)),(7,0,b'')):
            with self.assertRaises(target.UnobservedCompletion):
                target.normalize_completion(struct.pack('!4I',16+len(payload),0,status,returned)+payload)
        for frame,completion in ((b'','other'),(bytes(15),'frame')):
            with self.assertRaises(target.UnobservedCompletion):target.normalize_completion(frame,completion)

    def test_physical_apply_denied_before_argument_access(self):
        class Trap:
            def __getattribute__(self,name):raise AssertionError('Must not inspect')
        with self.assertRaises(target.PhysicalWriteBlocked):target.apply(Trap(),allow_physical=True)

if __name__=='__main__':unittest.main()
