# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Stable local-server enrollment; fake requests and temporary registries only."""
from copy import deepcopy
import json
from pathlib import Path
from types import SimpleNamespace
import tempfile
import unittest
from aiohttp import web
from localcamhub_app.server import access_routes
access=access_routes.access


class Enrollment(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup)
        self.base=Path(self.temp.name)
        self.service=access_routes.Service({},self.base,{'ip':'192.0.2.10','port':9443},lambda p:None)
        self.registry=self.service.registry
        self.identity=self.service.server_identity()
        self.ident=self.identity['pc_id']
        self.before=deepcopy(self.registry.data['devices'][self.ident])
    def request(self,body=None,remote='192.0.2.10',cookies=None,origin=True):
        async def read():return body or {}
        headers={'Origin':'https://fixture.invalid'} if origin else {}
        return SimpleNamespace(remote=remote,host='fixture.invalid',cookies=cookies or {},headers=headers,
            content_length=100,content_type='application/json',json=read)
    async def connect(self,**kw):
        response=await self.service.connect(self.request(**kw));return response,json.loads(response.text)
    def unchanged_policy(self):
        now=self.registry.data['devices'][self.ident]
        for key in ('id','name','acl','plates_enabled','enabled','require_login','user_id','stream'):
            self.assertEqual(now.get(key),self.before.get(key))
    async def test_new_local_browsers_and_unknown_cookie_reuse_protected_server(self):
        for remote in ('192.0.2.10','127.0.0.1','::1'):
            for cookies in ({},{access.PC_COOKIE:'x'*43}):
                response,value=await self.connect(body={'name':'PC senza nome'},remote=remote,cookies=cookies)
                self.assertEqual(value['pc_id'],self.ident);self.assertEqual(len(self.registry.data['devices']),1)
                self.assertEqual(response.cookies[access.PC_COOKIE].value,self.identity['pc'])
                self.assertTrue(response.cookies[access.PC_COOKIE]['secure']);self.assertTrue(response.cookies[access.PC_COOKIE]['httponly'])
        self.unchanged_policy()
    async def test_required_server_login_is_not_bypassed(self):
        self.registry.data['server_require_login']=True
        _,value=await self.connect()
        self.assertEqual(value['pc_id'],self.ident);self.assertEqual(value['state'],'login_required')
        self.assertFalse(value['admin']);self.assertFalse(value['signed_in']);self.assertFalse(value['plates_enabled'])
    async def test_native_client_on_server_also_uses_the_same_identity(self):
        for _ in range(2):
            response=await self.service.desktop_connect(self.request(body={'name':'Unnamed'},origin=False))
            value=json.loads(response.text)
            self.assertEqual(value['status']['pc_id'],self.ident);self.assertEqual(value['pc'],self.identity['pc'])
            self.assertTrue(value['desktop']);self.assertEqual(len(self.registry.data['devices']),1)
        self.unchanged_policy()
    async def test_remote_name_or_forwarded_address_cannot_claim_server(self):
        request=self.request(body={'name':'SERVER'},remote='192.0.2.11')
        request.headers['X-Forwarded-For']='192.0.2.10'
        response=await self.service.connect(request);value=json.loads(response.text)
        self.assertNotEqual(value['pc_id'],self.ident);self.assertFalse(value['admin'])
        self.assertEqual(len(self.registry.data['devices']),2)
    async def test_existing_authenticated_pc_and_personal_session_are_not_reassigned(self):
        session,pc,token=self.registry.connect(None,None,'Known','192.0.2.10')
        response,value=await self.connect(cookies={access.PC_COOKIE:pc,access.SESSION_COOKIE:token})
        self.assertEqual(value['pc_id'],session['pc_id']);self.assertEqual(response.cookies[access.PC_COOKIE].value,pc)
        self.assertEqual(len(self.registry.data['devices']),2)
    async def test_origin_failure_never_enrolls(self):
        with self.assertRaises(web.HTTPForbidden):await self.service.connect(self.request(origin=False))
        self.assertEqual(len(self.registry.data['devices']),1)
    async def test_corrupt_protected_identity_never_falls_back_to_new_pc(self):
        self.registry.path.with_name('server_browser.json').write_text('{}')
        await self.connect()
        self.assertEqual(len(self.registry.data['devices']),1)
    async def test_lost_identity_file_after_initialization_never_creates_a_substitute(self):
        self.registry.path.with_name('server_browser.json').unlink()
        await self.connect()
        self.assertEqual(len(self.registry.data['devices']),1)
    async def test_disabled_canonical_pc_stays_disabled(self):
        self.registry.data['devices'][self.ident]['enabled']=False
        _,value=await self.connect()
        self.assertEqual(value['pc_id'],self.ident)
        self.assertFalse(self.registry.data['devices'][self.ident]['enabled'])
    async def test_version_one_never_migrates_permissions_during_enrollment(self):
        identity=dict(self.identity,version=1)
        self.registry.path.with_name('server_browser.json').write_text(json.dumps(identity))
        self.registry.data['devices'][self.ident]['acl']={'all':[],'cameras':{}}
        self.registry.data['devices'][self.ident]['key_hash']=access.digest('Y'*43)
        self.registry.data['devices'][self.ident]['key_aliases']=[]
        before=deepcopy(self.registry.data)
        await self.connect()
        self.assertEqual(self.registry.data,before)
        self.assertEqual(len(self.registry.data['devices']),1)
    async def test_native_client_does_not_bypass_required_server_login(self):
        self.registry.administer({'revision':self.registry.data['revision'],'action':'user','name':'Fixture admin','login':'fixture_admin','enabled':True,'password':'Fixture-password1!','access_admin':True,'acl':None})
        self.registry.data['server_require_login']=True
        response=await self.service.desktop_connect(self.request(origin=False))
        value=json.loads(response.text)['status']
        self.assertEqual(value['state'],'login_required');self.assertFalse(value['admin'])


if __name__=='__main__':unittest.main()
