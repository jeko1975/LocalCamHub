# Copyright (C) 2026 LocalCamHub contributors; SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Desktop continuity must never replace PC/user policy or ordinary web login."""
import json
from pathlib import Path
import sys
import unittest
from unittest.mock import patch
import test_remote_admin as fixtures
from localcamhub_app.server import access_registry as access
sys.path.append(str(Path(__file__).resolve().parents[1]))
from localcamhub_app.client import client_auth as native

class Desktop(unittest.IsolatedAsyncioTestCase):
    asyncSetUp=fixtures.Routes.asyncSetUp
    asyncTearDown=fixtures.Routes.asyncTearDown
    connect=fixtures.Routes.connect
    headers=fixtures.Routes.headers
    change=fixtures.Routes.change
    login_manager=fixtures.Routes.login_manager
    async def enroll(self):
        response=await self.client.post('/api/client/enroll',json={'name':'Desktop fixture','pc':self.cookies[access.PC_COOKIE],'session':self.cookies[access.SESSION_COOKIE]})
        self.assertEqual(response.status,200);self.assertEqual(response.headers.get('Cache-Control'),'no-store');data=await response.json();self.assertFalse(data['status']['can_manage_access']);self.cookies.update({access.PC_COOKIE:data['pc'],access.SESSION_COOKIE:data['session'],access.DESKTOP_COOKIE:data['desktop']});self.client.session.cookie_jar.clear();return data
    async def reconnect(self):
        response=await self.client.post('/api/access/connect',json={'name':'Desktop fixture'},headers=self.headers());self.cookies.update({k:v.value for k,v in response.cookies.items()});self.client.session.cookie_jar.clear();return await response.json()
    async def test_native_cookie_survives_registry_reload_without_duplicate_pc_or_password(self):
        self.registry.data['web_require_login']=True;data=await self.enroll();self.assertEqual(data['status']['state'],'allowed')
        text=self.registry.path.read_text('utf-8');self.assertNotIn(data['desktop'],text);self.assertNotIn('desktop_keys',json.dumps(self.registry.snapshot()))
        before=self.registry.snapshot()['devices'];self.service.registry=access.Registry(self.registry.path);self.registry=self.service.registry
        value=await self.reconnect();self.assertEqual(value['state'],'allowed');self.assertFalse(value['web_login_required']);self.assertEqual(len(self.registry.data['devices']),1)
        self.assertEqual(self.registry.snapshot()['devices'][0]['id'],before[0]['id']);self.assertEqual((await self.client.get('/api/streams',headers=self.headers())).status,200)
    async def test_ordinary_browser_or_wrong_ticket_still_requires_web_password(self):
        self.registry.data['web_require_login']=True;data=await self.enroll();self.registry.sessions.clear();self.cookies.pop(access.DESKTOP_COOKIE)
        self.assertEqual((await self.reconnect())['state'],'login_required')
        self.cookies[access.DESKTOP_COOKIE]='x'*43;self.registry.sessions.clear();self.assertEqual((await self.reconnect())['state'],'login_required')
        self.cookies[access.DESKTOP_COOKIE]=data['desktop'];self.registry.sessions.clear();self.assertEqual((await self.reconnect())['state'],'allowed')
        self.assertEqual((await self.client.post('/api/client/enroll',json={'name':'Browser'},headers=self.origin)).status,403)
        self.assertEqual((await self.client.post('/api/client/enroll',json={'name':'Browser'},headers={'Sec-Fetch-Site':'same-origin'})).status,403)
    async def test_ticket_is_bound_to_pc_and_does_not_override_login_acl_or_disabled_state(self):
        self.registry.data['web_require_login']=True;data=await self.enroll();first_pc=self.cookies[access.PC_COOKIE]
        other,other_pc,other_session=self.registry.connect(None,None,'Other fixture','192.168.50.78');self.cookies={access.PC_COOKIE:other_pc,access.SESSION_COOKIE:other_session,access.DESKTOP_COOKIE:data['desktop']}
        self.assertEqual((await self.reconnect())['state'],'login_required')
        self.cookies={access.PC_COOKIE:first_pc,access.DESKTOP_COOKIE:data['desktop']};self.registry.sessions.clear();self.change(action='settings',mode='automatic',require_login=True,acl=access.DEFAULT_ACL)
        self.assertEqual((await self.reconnect())['state'],'login_required')
        self.change(action='settings',mode='automatic',require_login=False,acl={'all':[],'cameras':{}});self.assertEqual((await self.reconnect())['state'],'allowed')
        self.assertFalse(self.service.allowed(type('Request',(),{'remote':'192.168.50.77','cookies':self.cookies})(),'ip:test'))
        device=self.registry.device(first_pc);self.change(action='pc',id=device['id'],name=device['name'],enabled=False,require_login=False,user_id='',acl=None)
        self.assertEqual((await self.reconnect())['state'],'blocked')
    async def test_manual_approval_and_explicit_pc_login_still_apply_to_desktop(self):
        self.registry.data['web_require_login']=True;await self.enroll();device=self.registry.device(self.cookies[access.PC_COOKIE])
        self.change(action='pc',id=device['id'],name=device['name'],enabled=True,require_login=True,user_id='',acl=None);self.assertEqual((await self.reconnect())['state'],'login_required')
        self.change(action='pc',id=device['id'],name=device['name'],enabled=True,require_login=False,user_id='',acl=None);self.change(action='settings',mode='manual',require_login=False,acl=access.DEFAULT_ACL);self.registry.sessions.clear()
        self.assertEqual((await self.reconnect())['state'],'pending')
    async def test_login_and_logout_retain_native_transport_but_browser_logout_requires_password(self):
        self.registry.data['web_require_login']=True;await self.enroll();await self.login_manager()
        response=await self.client.post('/api/access/logout',json={},headers=self.headers());value=await response.json();self.assertEqual(value['state'],'allowed');self.assertFalse(value['signed_in']);self.assertFalse(value['web_login_required'])
        self.cookies.update({k:v.value for k,v in response.cookies.items()});self.client.session.cookie_jar.clear();self.cookies.pop(access.DESKTOP_COOKIE);self.registry.sessions.clear();await self.reconnect()
        response=await self.client.post('/api/access/login',json={'login':'fixture_admin','password':'Fixture-password1!'},headers=self.headers());self.assertEqual(response.status,200);self.cookies.update({k:v.value for k,v in response.cookies.items()});self.client.session.cookie_jar.clear()
        response=await self.client.post('/api/access/logout',json={},headers=self.headers());self.assertEqual((await response.json())['state'],'login_required')
    async def test_new_cookie_hash_validation_and_storage_failure_are_closed(self):
        data=await self.enroll();before=json.loads(self.registry.path.read_text());device=self.registry.device(self.cookies[access.PC_COOKIE]);device['desktop_keys']={'wrong':'bad'}
        with self.assertRaises(access.AccessError):self.registry.validate(self.registry.data)
        self.registry.data=before
        with patch.object(self.registry,'save',side_effect=OSError('fixture disk error')):
            response=await self.client.post('/api/client/enroll',json={'name':'fixture','pc':self.cookies[access.PC_COOKIE],'session':self.cookies[access.SESSION_COOKIE]});self.assertEqual(response.status,400)
        self.assertNotIn(data['desktop'],await response.text())
    async def test_manual_merge_preserves_both_native_aliases_without_exposing_hashes(self):
        first=await self.enroll();pc_one=self.cookies[access.PC_COOKIE];keep=self.registry.device(pc_one)['id']
        session,pc_two,_=self.registry.connect(None,None,'Duplicate fixture','192.168.50.78');ticket_two=self.registry.desktop_identity(session,pc_two,issue=True);duplicate=self.registry.device(pc_two)['id']
        self.change(action='pc_merge',keep=keep,duplicate=duplicate,sources={key:keep for key in ('name','permissions','access','view')})
        self.registry.sessions.clear()
        for pc,ticket in [(pc_one,first['desktop']),(pc_two,ticket_two)]:
            session,_,_=self.registry.connect(pc,None,'Fixture','192.168.50.77');self.assertTrue(self.registry.desktop_identity(session,pc,ticket));self.assertEqual(session['pc_id'],keep)
        self.assertEqual(len(self.registry.data['devices']),1);self.assertNotIn('desktop_keys',json.dumps(self.registry.snapshot()))

class Driver(unittest.TestCase):
    def response(self,desktop=True):
        value={'pc':'p'*43,'session':'s'*43,'cookies':{'pc':native.PC_COOKIE,'session':native.SESSION_COOKIE},'status':{'state':'allowed'}}
        if desktop:value['desktop']='d'*43
        return value
    def driver(self):
        class Driver:
            def __init__(self):self.added=[]
            def get_cookies(self):return []
            def add_cookie(self,cookie):self.added.append(cookie)
        return Driver()
    def test_ticket_is_secure_httponly_host_only_and_old_servers_remain_supported(self):
        for desktop in (True,False):
            driver=self.driver()
            with patch.object(native,'request',return_value=json.dumps(self.response(desktop)).encode()):native.enroll(driver,'https://fixture.invalid',None,'Fixture')
            self.assertEqual(len(driver.added),3 if desktop else 2)
            for cookie in driver.added:self.assertTrue(cookie['secure']);self.assertTrue(cookie['httpOnly']);self.assertEqual(cookie['sameSite'],'Strict');self.assertNotIn('domain',cookie)
            if desktop:self.assertIn('expiry',driver.added[-1]);self.assertEqual(driver.added[-1]['name'],native.DESKTOP_COOKIE)
    def test_invalid_ticket_cannot_partially_replace_existing_cookies(self):
        response=self.response();response['desktop']='invalid';driver=self.driver()
        with patch.object(native,'request',return_value=json.dumps(response).encode()),self.assertRaises(ValueError):native.enroll(driver,'https://fixture.invalid',None,'Fixture')
        self.assertEqual(driver.added,[])

if __name__=='__main__':unittest.main()
