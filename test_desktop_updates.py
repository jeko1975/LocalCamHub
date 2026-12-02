# Copyright (C) 2026 LocalCamHub contributors; SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Aggiornamenti desktop verificati: nessun avvio di programmi o modifica reale al PC."""
import hashlib
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

if (Path(__file__).resolve().parent.parent/'avvia_vid.py').is_file():sys.path.insert(0,str(Path(__file__).resolve().parent.parent))
import avvia_vid_update as updater
import client_auth
import client_updates
import test_recordings as fixtures
import video_server as video


class Desktop(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.base=Path(self.temp.name)
        with patch.object(video,'protect_private_key'):video.init_config('192.168.1.200',self.base)
        (self.base/'client-binary').mkdir();(self.base/'client-binary'/'avvia_vid.exe').write_bytes(b'MZ-fixture-client')
        self.distribution=client_updates.Distribution(self.base,{'ip':'192.168.1.200','port':9443},lambda p:None);self.distribution.prepare()
    def tearDown(self):self.temp.cleanup()
    def test_https_downloads_use_server_hashes_and_keep_the_current_installation_on_mismatch(self):
        def response(url,cert,path,body=None,limit=0):
            if path=='/api/client-update':return json.dumps(self.distribution.public()).encode()
            return (self.distribution.folder/path.rsplit('/',1)[1]).read_bytes()
        with patch.object(client_auth,'request',side_effect=response),patch.object(updater,'local_root',return_value=self.base/'local'):
            target=updater.prepare_update('https://fixture',self.base/'video-server.crt')
            self.assertTrue((target/'avvia_vid.exe').is_file())
            original=target/'avvia_vid.exe';before=original.read_bytes()
            (self.distribution.folder/'avvia_vid.exe').write_bytes(b'tampered')
            manifest=self.distribution.current();manifest['version']='another-release';(self.distribution.folder/client_updates.MANIFEST).write_text(json.dumps(manifest))
            with self.assertRaises(ValueError):updater.prepare_update('https://fixture',self.base/'video-server.crt')
            self.assertEqual(original.read_bytes(),before)
    def test_server_can_disable_automatic_updates(self):
        self.distribution.settings['enabled']=False
        with patch.object(client_auth,'request',return_value=json.dumps(self.distribution.public()).encode()),patch.object(updater,'prepare') as prepare:
            self.assertIsNone(updater.prepare_update('https://fixture',self.base/'video-server.crt'));prepare.assert_not_called()
    def test_native_enrollment_reuses_the_pc_cookie_and_rejects_unexpected_cookie_names(self):
        class Driver:
            def __init__(self):self.added=[]
            def get_cookies(self):return [{'name':client_auth.PC_COOKIE,'value':'a'*43}]
            def add_cookie(self,value):self.added.append(value)
        driver=Driver();data={'pc':'a'*43,'session':'b'*43,'cookies':{'pc':client_auth.PC_COOKIE,'session':client_auth.SESSION_COOKIE},'status':{'state':'allowed'}}
        with patch.object(client_auth,'request',return_value=json.dumps(data).encode()) as request:
            client_auth.enroll(driver,'https://fixture',Path('fixture.crt'),'PC prova')
            self.assertEqual(request.call_args.args[3]['pc'],'a'*43);self.assertEqual(len(driver.added),2);self.assertTrue(all(c['secure'] and c['httpOnly'] for c in driver.added))
            data['cookies']['pc']='other'
            request.return_value=json.dumps(data).encode()
            with self.assertRaises(ValueError):client_auth.enroll(driver,'https://fixture',Path('fixture.crt'),'PC prova')
