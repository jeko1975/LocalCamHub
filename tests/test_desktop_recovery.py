# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""One-time operator recovery: fake PC records, IPs and temporary grants only."""
from copy import deepcopy
import json
import time
import unittest
from unittest.mock import patch
from localcamhub_app.server import access_registry as access
import test_remote_admin as fixtures

class Recovery(unittest.IsolatedAsyncioTestCase):
    asyncSetUp=fixtures.Routes.asyncSetUp
    asyncTearDown=fixtures.Routes.asyncTearDown
    connect=fixtures.Routes.connect
    headers=fixtures.Routes.headers
    change=fixtures.Routes.change
    def grant(self,**changes):
        device=next(iter(self.registry.data['devices'].values()))
        now=time.time();data={'schema':1,'pc_id':device['id'],'address':'192.168.1.77','created_at':now-1,'expires_at':now+600}
        data.update(changes);self.path=self.registry.path.with_name('desktop_recovery.json');self.path.write_text(json.dumps(data),encoding='utf-8')
        self.registry.data['web_require_login']=True
    async def status(self,**extra):
        return await self.client.get('/api/access/self',headers={**self.headers(),**extra})
    async def test_exact_pc_and_address_get_one_secure_identity_without_changing_permissions(self):
        self.grant();before=deepcopy(self.registry.data['devices']);response=await self.status();value=await response.json()
        self.assertEqual(value['state'],'allowed');self.assertFalse(value['web_login_required']);self.assertFalse(value['can_manage_access'])
        self.assertFalse(self.path.exists());self.assertIn(access.DESKTOP_COOKIE,response.cookies)
        cookie=response.cookies[access.DESKTOP_COOKIE];self.assertTrue(cookie['secure']);self.assertTrue(cookie['httponly']);self.assertEqual(cookie['samesite'],'Strict')
        for key,old in before.items():
            self.assertEqual({k:v for k,v in self.registry.data['devices'][key].items() if k!='desktop_keys'},old)
        self.assertEqual(len(self.registry.data['devices']),1)
        response=await self.status();self.assertNotIn(access.DESKTOP_COOKIE,response.cookies)
    async def test_issued_identity_survives_a_new_server_session(self):
        self.grant();response=await self.status();self.cookies[access.DESKTOP_COOKIE]=response.cookies[access.DESKTOP_COOKIE].value
        self.registry.sessions.clear();self.cookies.pop(access.SESSION_COOKIE)
        response=await self.client.post('/api/access/connect',json={'name':'Same PC'},headers=self.headers())
        self.assertEqual((await response.json())['state'],'allowed');self.assertNotIn(access.DESKTOP_COOKIE,response.cookies);self.assertEqual(len(self.registry.data['devices']),1)
    async def test_ip_mismatch_cannot_be_spoofed_by_forwarded_headers(self):
        self.grant(address='192.168.1.78');response=await self.status(**{'X-Forwarded-For':'192.168.1.78'})
        self.assertEqual((await response.json())['state'],'login_required');self.assertNotIn(access.DESKTOP_COOKIE,response.cookies);self.assertTrue(self.path.exists())
    async def test_different_browser_at_same_ip_does_not_claim_the_existing_pc(self):
        self.grant();response=await self.client.post('/api/access/connect',json={'name':'Same display name'},headers=self.origin)
        self.assertEqual((await response.json())['state'],'login_required');self.assertNotIn(access.DESKTOP_COOKIE,response.cookies);self.assertTrue(self.path.exists())
    async def test_blocked_pending_and_personal_login_required_are_never_bypassed(self):
        self.grant();device=next(iter(self.registry.data['devices'].values()))
        for state in ['blocked','pending','login_required']:
            device['enabled']=state!='blocked';device['require_login']=state=='login_required';session=next(iter(self.registry.sessions.values()));session['approval']='pending' if state=='pending' else 'approved'
            response=await self.status();self.assertNotIn(access.DESKTOP_COOKIE,response.cookies);self.assertTrue(self.path.exists());self.assertNotEqual((await response.json())['state'],'allowed')
    async def test_expired_future_excessive_and_nonfinite_grants_fail_closed(self):
        now=time.time()
        for times in [(now-60,now-1),(now+60,now+100),(now-1,now+2000),(float('nan'),now+600),(now-1,float('inf'))]:
            self.grant(created_at=times[0],expires_at=times[1]);response=await self.status();self.assertNotIn(access.DESKTOP_COOKIE,response.cookies);self.assertEqual((await response.json())['state'],'login_required');self.assertTrue(self.path.exists())
    async def test_cross_origin_read_and_invalid_private_grant_never_issue_identity(self):
        self.grant();response=await self.status(Origin='https://other.invalid');self.assertNotIn(access.DESKTOP_COOKIE,response.cookies);self.assertTrue(self.path.exists())
        for raw in ['{}','[]','not-json',json.dumps({'schema':1,'pc_id':'other','address':'127.0.0.1','created_at':0,'expires_at':1}),' '*5000]:
            self.path.write_text(raw);response=await self.status();self.assertNotIn(access.DESKTOP_COOKIE,response.cookies);self.assertEqual((await response.json())['state'],'login_required')
    async def test_failed_persistence_grants_no_desktop_session_and_consumes_the_authorization(self):
        self.grant()
        with patch.object(self.registry,'save',side_effect=OSError('fixture')):response=await self.status()
        self.assertEqual((await response.json())['state'],'login_required');self.assertNotIn(access.DESKTOP_COOKIE,response.cookies);self.assertFalse(self.path.exists());self.assertFalse(next(iter(self.registry.sessions.values())).get('desktop'))
    async def test_connect_can_recover_an_existing_pc_after_session_loss(self):
        self.grant();self.registry.sessions.clear();self.cookies.pop(access.SESSION_COOKIE)
        response=await self.client.post('/api/access/connect',json={'name':'Same PC'},headers=self.headers())
        self.assertEqual((await response.json())['state'],'allowed');self.assertIn(access.DESKTOP_COOKIE,response.cookies);self.assertFalse(self.path.exists());self.assertEqual(len(self.registry.data['devices']),1)
