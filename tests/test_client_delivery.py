# Copyright (C) 2026 LocalCamHub contributors; SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Distribuzione e accesso web/desktop: soltanto server e credenziali fittizi."""
import hashlib
import io
import json
from pathlib import Path
import tempfile
import unittest
import zipfile
from unittest.mock import patch
from localcamhub_app.client import client_updates
from localcamhub_app.server import access_registry as access
import test_remote_admin as fixtures
from localcamhub_app.server import video_server as video


class Passwords(unittest.TestCase):
    def test_nine_characters_need_all_four_categories(self):
        self.assertTrue(access.password_matches('Abcdef1!X',access.password_hash('Abcdef1!X')))
        for value in ('Abcd1!X','abcdefgh1!','ABCDEFGH1!','Abcdefghi!','Abcdefgh12'):
            with self.assertRaises(access.AccessError):access.password_hash(value)


class Gate(unittest.IsolatedAsyncioTestCase):
    asyncSetUp=fixtures.Routes.asyncSetUp
    asyncTearDown=fixtures.Routes.asyncTearDown
    connect=fixtures.Routes.connect
    headers=fixtures.Routes.headers
    change=fixtures.Routes.change
    login_manager=fixtures.Routes.login_manager
    async def test_browser_mode_camera_cannot_skip_login_but_native_enrollment_follows_pc_rules(self):
        self.registry.data['web_require_login']=True
        r=await self.client.post('/api/access/connect?mode=camera',json={'name':'Browser','desktop':True},headers=self.headers())
        self.assertEqual((await r.json())['state'],'login_required')
        self.assertEqual((await self.client.get('/api/streams',headers=self.headers())).status,403)
        body={'name':'Desktop','pc':self.cookies[access.PC_COOKIE],'session':self.cookies[access.SESSION_COOKIE]}
        self.assertEqual((await self.client.post('/api/client/enroll',json=body,headers=self.origin)).status,403)
        r=await self.client.post('/api/client/enroll',json=body);data=await r.json()
        self.assertEqual(r.status,200);self.assertEqual(data['status']['state'],'allowed');self.assertEqual(len(self.registry.data['devices']),1)
        self.cookies={access.PC_COOKIE:data['pc'],access.SESSION_COOKIE:data['session']}
        self.assertEqual((await self.client.get('/api/streams',headers=self.headers())).status,200)
        self.change(action='settings',mode='automatic',require_login=True,acl=access.DEFAULT_ACL)
        self.assertEqual((await (await self.client.get('/api/access/self',headers=self.headers())).json())['state'],'login_required')
    async def test_local_server_protection_needs_an_enabled_admin_and_cannot_remove_the_last_one(self):
        with self.assertRaises(access.AccessError):self.change(action='settings',mode='automatic',require_login=False,server_require_login=True,acl=access.DEFAULT_ACL)
        self.assertEqual((await self.client.get('/api/access/manage',headers=self.headers(True))).status,200)
        await self.login_manager();user=next(iter(self.registry.data['users'].values()))
        self.change(action='settings',mode='automatic',require_login=False,server_require_login=True,acl=access.DEFAULT_ACL)
        # A fresh local browser has no session, hence no administrative bypass.
        self.assertEqual((await self.client.get('/api/access/manage',headers={**self.origin,'X-Fixture-Admin':'yes'})).status,403)
        with self.assertRaises(access.AccessError):self.change(action='user',id=user['id'],name=user['name'],login=user['login'],enabled=False,password='',access_admin=True,acl=None)
        # A real manager login on the server restores local administrative functions.
        headers={**self.headers(),'X-Fixture-Admin':'yes'}
        self.assertEqual((await self.client.get('/api/access/manage',headers=headers)).status,200)
    async def test_package_is_downloadable_without_login_and_contains_only_public_connection_material(self):
        self.registry.data['web_require_login']=True
        distribution=self.app['client_distribution'];base=distribution.base
        with patch.object(video,'protect_private_key'):
            video.init_config('192.168.1.200',base)
        (base/'client-binary').mkdir();(base/'client-binary'/'avvia_vid.exe').write_bytes(b'MZ-fixture-client')
        distribution.config.update(ip='192.168.1.200',port=14443)
        distribution.prepare()
        response=await self.client.get('/api/client-package.zip');self.assertEqual(response.status,200)
        with zipfile.ZipFile(io.BytesIO(await response.read())) as archive:
            names=archive.namelist();self.assertNotIn('video-server.key',names)
            self.assertIn('Installa.cmd',names);ini=archive.read('avvia_vid.ini').decode('utf-8-sig');self.assertIn(':14443',ini);self.assertNotIn('password',ini)
            data=client_updates.manifest(archive.read(client_updates.MANIFEST))
            for name in client_updates.FILES:self.assertEqual(hashlib.sha256(archive.read(name)).hexdigest(),data['files'][name])
        formats=await (await self.client.get('/api/client-update')).json()
        self.assertIn('zip',formats['formats'])
        if __import__('os').name=='nt':
            self.assertIn('msi',formats['formats']);msi=await self.client.get('/api/client-package.msi')
            self.assertEqual(msi.status,200);self.assertEqual((await msi.read())[:8],bytes.fromhex('d0cf11e0a1b11ae1'))
        self.assertEqual((await self.client.get('/api/client-updates')).status,403)
        self.assertEqual((await self.client.get('/api/client-package/../video-server.key')).status,404)


class Folder(unittest.TestCase):
    def test_cloud_prefixes_are_resolved_on_each_machine_and_unknown_paths_fail(self):
        with tempfile.TemporaryDirectory() as folder:
            base=Path(folder);(base/'Dropbox').mkdir();(base/'Dropbox'/'info.json').write_text(json.dumps({'personal':{'path':str(base/'cloud')}}))
            with patch.dict('os.environ',{'LOCALAPPDATA':str(base)}):
                self.assertEqual(client_updates.resolve_folder('{Dropbox}/Client'),base/'cloud'/'Client')
                self.assertEqual(client_updates.resolve_folder('{dropbox}/Client'),base/'cloud'/'Client')
                with self.assertRaises(ValueError):client_updates.resolve_folder('{Dropbox}/../outside')
