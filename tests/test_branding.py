# Copyright (C) 2026 LocalCamHub contributors; SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Nome/icona con sole immagini e credenziali fittizie, nessun server reale."""
import base64
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from PIL import Image
from localcamhub_app.server import branding_store as branding
import test_remote_admin as fixtures

def png():
    out=io.BytesIO();Image.new('RGB',(600,300),(50,140,90)).save(out,format='PNG');return base64.b64encode(out.getvalue()).decode('ascii')

class Store(unittest.TestCase):
    def setUp(self):self.temp=tempfile.TemporaryDirectory();self.path=Path(self.temp.name)/'branding.json';self.store=branding.Store(self.path)
    def tearDown(self):self.temp.cleanup()
    def save(self,**body):return self.store.update({'revision':self.store.snapshot()['revision'],'name':'Nome dimostrativo',**body})
    def test_icon_is_sanitized_resized_and_persisted_after_protecting_empty_file(self):
        seen=[];self.store.protect=lambda path:seen.append(path.read_bytes());result=self.save(image=png());self.assertEqual(seen,[b'']);self.assertTrue(result['has_icon']);self.assertNotIn('icon',result);self.assertNotIn(str(self.path),json.dumps(result));self.assertTrue(self.store.icon().startswith(b'\x89PNG'))
        with Image.open(io.BytesIO(self.store.icon())) as icon:self.assertEqual(icon.size,(256,128));self.assertEqual(icon.format,'PNG')
        restored=branding.Store(self.path);self.assertFalse(restored.fault);self.assertEqual(restored.snapshot(),result)
    def test_invalid_images_names_stale_versions_and_revoked_actor_do_not_change_file(self):
        self.save();before=self.path.read_bytes();revision=self.store.snapshot()['revision']
        for body in [{'image':base64.b64encode(b'<svg><script/></svg>').decode()},{'image':'?'},{'name':'\ninvalid'},{'name':''},{'image':'x'*700001}]:
            with self.assertRaises(branding.BrandingError):self.save(**body)
            self.assertEqual(self.path.read_bytes(),before)
        with self.assertRaises(branding.BrandingError):self.store.update({'revision':'old','name':'Altro'})
        with self.assertRaises(PermissionError):self.store.update({'revision':revision,'name':'Altro'},lambda:False)
        calls=[]
        def revoked():calls.append(True);return len(calls)==1
        with self.assertRaises(PermissionError):self.store.update({'revision':revision,'name':'Altro'},revoked)
        self.assertEqual(self.path.read_bytes(),before)
    def test_preserve_clear_reset_and_disk_error_are_atomic(self):
        self.save(image=png());before=self.store.icon();self.save(name='Secondo nome');self.assertEqual(self.store.icon(),before)
        data=self.store.snapshot()
        with patch.object(self.store,'protect',side_effect=OSError('fixture')),self.assertRaises(OSError):self.save(name='Mai salvato')
        self.assertEqual(self.store.snapshot(),data);self.save(clear_icon=True);self.assertIsNone(self.store.icon());self.save(reset=True);self.assertEqual(self.store.snapshot()['name'],branding.DEFAULT_NAME)
    def test_corrupt_preferences_fall_back_and_require_explicit_reset(self):
        self.path.write_text('invalid');store=branding.Store(self.path);self.assertTrue(store.snapshot()['unavailable']);self.assertEqual(store.snapshot()['name'],branding.DEFAULT_NAME)
        with self.assertRaises(branding.BrandingError):store.update({'revision':store.snapshot()['revision'],'name':'Altro'})
        store.update({'revision':store.snapshot()['revision'],'reset':True});self.assertFalse(store.fault)

class Routes(unittest.IsolatedAsyncioTestCase):
    asyncSetUp=fixtures.Routes.asyncSetUp
    asyncTearDown=fixtures.Routes.asyncTearDown
    connect=fixtures.Routes.connect
    headers=fixtures.Routes.headers
    change=fixtures.Routes.change
    login_manager=fixtures.Routes.login_manager
    async def test_public_defaults_and_icon_do_not_grant_edit_access(self):
        response=await self.client.get('/api/access/branding');self.assertEqual(response.status,200);data=await response.json();self.assertEqual(data['name'],branding.DEFAULT_NAME);self.assertEqual(data['icon_url'],'/logo.png');self.assertEqual((await self.client.get('/api/access/branding/icon')).status,404)
        self.assertEqual((await self.client.post('/api/access/branding',json={'name':'Altro','revision':data['revision']},headers=self.headers())).status,403)
    async def test_manager_updates_name_icon_and_reset_without_exposing_the_file(self):
        await self.login_manager();data=await (await self.client.get('/api/access/branding')).json();response=await self.client.post('/api/access/branding',json={'revision':data['revision'],'name':'Nome dimostrativo','image':png()},headers=self.headers());self.assertEqual(response.status,200);data=await response.json();self.assertEqual(data['name'],'Nome dimostrativo');response=await self.client.get(data['icon_url']);self.assertEqual(response.status,200);self.assertEqual(response.headers['Content-Type'],'image/png');self.assertEqual(response.headers['X-Content-Type-Options'],'nosniff');self.assertEqual((await self.client.get('/branding_store.json')).status,404)
        response=await self.client.post('/api/access/branding',json={'revision':data['revision'],'reset':True},headers=self.headers());self.assertEqual(response.status,200);self.assertFalse((await response.json())['has_icon'])
    async def test_origin_and_revocation_during_body_read_are_enforced(self):
        await self.login_manager();data=await (await self.client.get('/api/access/branding')).json();body={'revision':data['revision'],'name':'Nuovo nome'}
        self.assertEqual((await self.client.post('/api/access/branding',json=body,headers={'Cookie':self.headers()['Cookie']})).status,403)
        original=self.service.body;session=next(s for s in self.registry.sessions.values() if s['user_id'])
        async def revoked(*args,**kwargs):
            result=await original(*args,**kwargs);self.registry.sessions.pop(session['id']);return result
        with patch.object(self.service,'body',side_effect=revoked):self.assertEqual((await self.client.post('/api/access/branding',json=body,headers=self.headers())).status,403)
        self.assertEqual(self.service.branding.snapshot(),data)

if __name__=='__main__':unittest.main()
