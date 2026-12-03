# Copyright (c) 2026 LocalCamHub contributors
# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Pure serializer tests; names/reference data are synthetic, no SDK or network."""
import ast
from pathlib import Path
import unittest
from localcamhub_app.cameras.hikvision import camera_native_download_name as names


class DownloadNameTests(unittest.TestCase):
    def test_sdk_reference_fixture_exact_command_and_payload(self):
        command,tail=names.request(b'fixture01.mp4')
        self.assertEqual(command,0x30101)
        self.assertEqual(tail.hex(),'6669787475726530312e6d7034')
        self.assertEqual(32+len(tail),45)
    def test_sdk_boundary_fixtures_within_current_catalog_subset(self):
        for token,length in ((b'A',1),(b'B'*31,31),(b'C'*32,32)):
            with self.subTest(length=length):
                command,tail=names.request(token)
                self.assertEqual(command,0x30101);self.assertEqual(tail,token)
                self.assertEqual(len(tail),length)
    def test_no_padding_nul_path_or_local_destination_added(self):
        token=b'ch_01-20261024.mp4';_,tail=names.request(token)
        self.assertEqual(tail,token);self.assertNotIn(b'\0',tail)
    def test_longer_sdk_serialized_names_are_explicitly_outside_subset(self):
        for size in (0,33,63,64,1024):
            with self.subTest(size=size),self.assertRaises(names.DownloadNameError):names.request(b'x'*size)
    def test_non_bytes_types_are_not_coerced(self):
        for token in ('fixture.mp4',bytearray(b'fixture'),memoryview(b'fixture'),None,True,1):
            with self.subTest(kind=type(token).__name__),self.assertRaises(names.DownloadNameError):names.request(token)
    def test_opaque_token_rejects_controls_paths_traversal_and_encoding_changes(self):
        for token in (b'\0',b'x\0y',b'../x',b'x..y',b'.hidden',b'a/b',b'a\\b',b'C:file',b'https://x',b'a b',b'a\r\n',b'a\t',b'a\x7f',b'a\xff',b'%2e%2e'):
            with self.subTest(token=token),self.assertRaises(names.DownloadNameError):names.request(token)
    def test_rejected_token_not_in_error(self):
        with self.assertRaises(names.DownloadNameError) as error:names.request(b'PRIVATE-FIXTURE/secret')
        self.assertNotIn('PRIVATE',str(error.exception));self.assertNotIn('secret',str(error.exception))
    def test_no_resume_range_or_destination_parameter_is_accepted(self):
        for kwargs in ({'offset':1},{'resume':True},{'end':1024},{'destination':'fixture.mp4'}):
            with self.subTest(kwargs=kwargs),self.assertRaises(TypeError):names.request(b'fixture',**kwargs)
    def test_module_is_pure_and_has_no_sdk_or_transport_dependency(self):
        source=Path(names.__file__).read_text(encoding='utf-8');tree=ast.parse(source)
        imports=[alias.name for node in ast.walk(tree) if isinstance(node,ast.Import) for alias in node.names]
        self.assertLessEqual(set(imports),{'re','struct'})
        calls=[node.func.id for node in ast.walk(tree) if isinstance(node,ast.Call) and isinstance(node.func,ast.Name)]
        self.assertNotIn('open',calls);self.assertNotIn('exec',calls);self.assertNotIn('eval',calls)


if __name__=='__main__':unittest.main()
