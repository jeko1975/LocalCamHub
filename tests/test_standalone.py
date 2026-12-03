# Copyright (C) 2026 LocalCamHub contributors; SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Standalone configuration and identity tests, using only temporary fake data."""
from pathlib import Path
from copy import deepcopy
import json,tempfile,unittest
from localcamhub_app.server import localcamhub
from localcamhub_app.client import client
from localcamhub_app.server import access_registry
class Standalone(unittest.TestCase):
    def test_network_requires_explicit_private_subnet_and_rejects_other_hosts(self):
        self.assertEqual(localcamhub.validate_network('127.0.0.1'),('127.0.0.1','127.0.0.0/8'))
        for host,network in [('192.168.50.2',None),('8.8.8.8','8.8.8.0/24'),('192.168.50.2','10.0.0.0/24'),('0.0.0.0','0.0.0.0/0')]:
            with self.assertRaises(ValueError):localcamhub.validate_network(host,network)
    def test_init_produces_separate_private_data_and_manual_admission(self):
        with tempfile.TemporaryDirectory() as temp:
            base=Path(temp);config=localcamhub.initialize(base,'127.0.0.1',port=9543,rtc_port=8289)
            self.assertEqual(config['port'],9543);self.assertEqual(config['rtc_port'],8289)
            self.assertIn('127.0.0.1:8289',(base/'mediamtx.yml').read_text())
            self.assertEqual(access_registry.Registry(base/'access_registry.json').data['mode'],'manual')
            self.assertFalse((base/'site').exists());self.assertFalse((base/'client-export').exists())
            original=(base/'server.key').read_bytes();localcamhub.initialize(base,'127.0.0.1',port=9543,rtc_port=8289)
            self.assertEqual((base/'server.key').read_bytes(),original)
    def test_missing_config_does_not_overwrite_existing_tls_key(self):
        with tempfile.TemporaryDirectory() as temp:
            base=Path(temp);(base/'server.key').write_bytes(b'keep-this-key')
            with self.assertRaises(ValueError):localcamhub.initialize(base,'127.0.0.1')
            self.assertEqual((base/'server.key').read_bytes(),b'keep-this-key')
    def test_client_url_is_https_and_encodes_the_station_label(self):
        self.assertEqual(client.client_url('https://127.0.0.1:9443','Demo PC'),'https://127.0.0.1:9443/video.html?name=Demo+PC&mode=camera')
        for url in ['http://127.0.0.1','https://user:secret@example.invalid','https://example.invalid/path','https://example.invalid?x=y']:
            with self.assertRaises(ValueError):client.client_url(url,'Demo')
    def test_pc_rename_keeps_identity_and_permissions_on_reconnect(self):
        with tempfile.TemporaryDirectory() as temp:
            r=access_registry.Registry(Path(temp)/'registry.json');session,pc,cookie=r.connect(None,None,'Demo PC','127.0.0.1')
            d=r.subject(session)[0];before=deepcopy(d)
            r.administer({'revision':r.data['revision'],'action':'pc','id':d['id'],'name':'Renamed PC','enabled':True,'require_login':False,'user_id':'','acl':d['acl']})
            second,newpc,_=r.connect(pc,cookie,'Old Windows name','127.0.0.1');after=r.subject(second)[0]
            self.assertIsNone(newpc);self.assertEqual(after['name'],'Renamed PC')
            for key in ['id','stream','key_hash','acl']:self.assertEqual(before[key],after[key])
