from pathlib import Path
import json
import struct
import unittest
from localcamhub_app.cameras.hikvision import camera_native_audio_input_contract as target
from localcamhub_app.cameras.hikvision import camera_native_audio_input_set as encoder

FIXTURES=json.loads((Path(__file__).resolve().parent / 'fixtures' / 'test_audioinput_sdk_contract_fixtures.json').read_text(encoding='utf-8'))['cases']
def frame(status=1,returned=0,payload=b'',opaque=0):
    return struct.pack('!4I',16+len(payload),opaque,status,returned)+payload

class SDKContractTests(unittest.TestCase):
    def test_fixed_actual_SDK_matrix_outputs(self):
        for case in FIXTURES:
            with self.subTest(case=case['case']):
                result=target.normalize_completion(bytes.fromhex(case['received_hex']),case['completion'])
                self.assertEqual(result['observed_SDK_bool'],case['SDK_bool'])
                self.assertEqual(result['observed_SDK_error_if_false'],case['SDK_error_if_false'])
                self.assertFalse(result['physical_application_verified'])
    def test_request_matches_pinned_SDK_observations(self):
        packet=encoder.encode_request(bytes(32),1,bytes.fromhex('0032010000000000'))
        for case in FIXTURES:
            with self.subTest(case=case['case']):
                evidence=case['request']
                self.assertEqual(len(packet),evidence['request_bytes'])
                self.assertEqual(hex(struct.unpack_from('!I',packet,4)[0]),evidence['family'])
                self.assertEqual(hex(struct.unpack_from('!I',packet,12)[0]),evidence['command'])
                self.assertEqual(struct.unpack_from('!H',packet,30)[0],evidence['header_channel'])
                self.assertEqual(packet[32:].hex(),evidence['tail_hex'])
    def test_opaque_second_word_never_checksum_enforced(self):
        expected=target.normalize_completion(frame())
        for opaque in (0,1,7,0x12345678,0xffffffff):
            self.assertEqual(target.normalize_completion(frame(opaque=opaque)),expected)
    def test_SDK9_does_not_prove_negative_complete_ACK(self):
        cases=[target.normalize_completion(frame(status=0)),target.normalize_completion(b'','eof'),
            target.normalize_completion(bytes.fromhex('0000001800000000000000010000000000320100'),'eof')]
        self.assertEqual({r['observed_SDK_error_if_false'] for r in cases},{9})
        self.assertEqual([r['complete_reply'] for r in cases],[True,False,False])
        self.assertEqual({r['failure_origin'] for r in cases},{'negative_ACK_status0','no_ACK_eof','truncated_ACK_eof'})
    def test_timeout_is_not_eof_or_positive_ACK(self):
        result=target.normalize_completion(b'','timeout')
        self.assertEqual(result['observed_SDK_error_if_false'],10)
        self.assertFalse(result['complete_reply']);self.assertFalse(result['positive_ACK'])
    def test_unknown_combinations_do_not_get_invented_error_mapping(self):
        for raw in (frame(status=3),frame(status=2,returned=3),frame(returned=99,payload=b'X'),frame(payload=b'XX')):
            with self.subTest(raw=raw.hex()),self.assertRaises(target.UnobservedContract) as error:target.normalize_completion(raw)
            self.assertFalse(hasattr(error.exception,'sdk_error'))
    def test_partial_frame_never_normalized_as_positive(self):
        for raw,event in ((b'','frame'),(bytes(8),'frame'),(frame()[:-1],'frame'),(frame()+b'X','frame'),(frame()[:15],'eof'),(frame(),'timeout')):
            with self.subTest(event=event,size=len(raw)),self.assertRaises(target.UnobservedContract):target.normalize_completion(raw,event)
    def test_exact_types_and_completion_labels(self):
        class Trap:
            def __getattribute__(self,name):raise AssertionError('No callback allowed')
        for raw,event in ((Trap(),'frame'),(bytearray(frame()),'frame'),(frame(),Trap()),(frame(),'unknown')):
            with self.assertRaises(target.UnobservedContract):target.normalize_completion(raw,event)
    def test_apply_is_unconditionally_blocked_before_argument_access(self):
        class Trap:
            def __getattribute__(self,name):raise AssertionError('No physical interaction')
        with self.assertRaises(target.PhysicalWriteBlocked):target.apply(Trap(),allow_physical=True)

if __name__=='__main__':unittest.main()
