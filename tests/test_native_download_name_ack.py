# Copyright (c) 2026 LocalCamHub contributors
# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Exact synthetic SDK OPEN ACK/START fixtures; no DLL/network/file activity."""
import struct
import unittest
from localcamhub_app.cameras.hikvision import camera_native_download_name as names

POS=bytes.fromhex('00000010290000000000000100000000')
NEG=struct.pack('!4I',44,0x3a000000,18,0)+b'\0'*24+struct.pack('!I',40)


class AckTests(unittest.TestCase):
    def test_exact_positive_sdk_handle_fixture(self):self.assertIs(names.parse_open_ack(POS),True)
    def test_exact_negative_fixture_is_rejection_not_success(self):
        with self.assertRaises(names.DownloadNameRejected):names.parse_open_ack(NEG)
    def test_positive_header_each_word_and_lengths_are_closed(self):
        words=list(struct.unpack('!4I',POS))
        for index in range(4):
            for value in (0,1,16,44,0xffffffff):
                if value==words[index]:continue
                changed=list(words);changed[index]=value
                with self.subTest(index=index,value=value),self.assertRaises(names.DownloadNameError):
                    names.parse_open_ack(struct.pack('!4I',*changed))
        for frame in (POS[:-1],POS+b'\0',POS+b'\0'*28,b'',b'\0'*44):
            with self.assertRaises(names.DownloadNameError):names.parse_open_ack(frame)
    def test_negative_profile_mutations_are_unmapped_not_reclassified(self):
        for offset in range(len(NEG)):
            changed=bytearray(NEG);changed[offset]^=1
            with self.subTest(offset=offset),self.assertRaises(names.DownloadNameError) as error:
                names.parse_open_ack(bytes(changed))
            self.assertNotIsInstance(error.exception,names.DownloadNameRejected)
    def test_no_binary_coercion_or_arbitrary_payload_exposure(self):
        for value in (bytearray(POS),memoryview(POS),POS.hex(),None,False):
            with self.assertRaises(names.DownloadNameError):names.parse_open_ack(value)
        with self.assertRaises(names.DownloadNameError) as error:names.parse_open_ack(b'PRIVATE-FIXTURE-RAW')
        self.assertNotIn('PRIVATE',str(error.exception))
    def test_start_matches_sdk_exact_tail_no_offset_or_stop_inference(self):
        self.assertEqual(names.start_request(),(0x30103,b'\0'*4))
        for kwargs in ({'offset':1},{'resume':True},{'handle':1}):
            with self.assertRaises(TypeError):names.start_request(**kwargs)
        self.assertFalse(hasattr(names,'stop_request'))


if __name__=='__main__':unittest.main()
