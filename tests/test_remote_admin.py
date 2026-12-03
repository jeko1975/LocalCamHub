# Copyright (C) 2026 LocalCamHub contributors; SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Amministratore remoto e prima attivazione: solo credenziali e server dimostrativi."""
import asyncio
from copy import deepcopy
import json
from pathlib import Path
import re
import tempfile
import unittest
from unittest.mock import patch
from aiohttp import web
from aiohttp.test_utils import TestClient,TestServer
from localcamhub_app.server import access_routes
from localcamhub_app.server import access_registry as access
from localcamhub_app.server import video_server as video
import test_access as fixtures

def code(registry):
    return re.search(r'(?m)^[A-Za-z0-9_-]{43}$',registry.path.with_name('admin_setup.txt').read_text('utf-8')).group()

class Registry(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.now=[1000.0];self.registry=access.Registry(Path(self.temp.name)/'access.json',clock=lambda:self.now[0]);self.session,self.pc,self.cookie=self.registry.connect(None,None,'PC prova','192.168.1.77')
    def tearDown(self):self.temp.cleanup()
    def change(self,**body):self.registry.administer({'revision':self.registry.data['revision'],**body})
    def manager(self):
        self.change(action='user',name='Gestore prova',login='fixture_admin',enabled=True,password='Fixture-password1!',access_admin=True,acl=None)
        return self.registry.login(self.session,'fixture_admin','Fixture-password1!','192.168.1.77')[1]
    def test_assigned_admin_profile_never_grants_administration_without_login(self):
        self.manager();d=self.registry.subject(self.session)[0];u=next(iter(self.registry.data['users']))
        self.change(action='pc',id=d['id'],name=d['name'],enabled=True,require_login=False,user_id=u,acl=None)
        _,s=self.registry.new_session(self.registry.data['devices'][d['id']]);self.assertEqual(self.registry.state(s),'allowed');self.assertFalse(self.registry.is_manager(s));self.assertFalse(self.registry.own_status(s)['can_manage_access'])
    def test_remote_admin_works_in_manual_mode_and_does_not_bypass_camera_acl(self):
        self.change(action='settings',mode='manual',require_login=True,acl={'all':[],'cameras':{}});session=self.manager()
        self.assertEqual(self.registry.state(session),'allowed');self.assertTrue(self.registry.is_manager(session));self.assertFalse(self.registry.permits(session,'ip:test','view'));self.assertFalse(self.registry.own_status(session)['admin'])
    def test_role_password_pc_logout_and_session_expiry_revoke_management(self):
        session=self.manager();self.assertTrue(self.registry.is_manager(session));self.registry.logout(session);self.assertFalse(self.registry.is_manager(session))
        session=self.registry.login(next(iter(self.registry.sessions.values())),'fixture_admin','Fixture-password1!','192.168.1.77')[1];u=next(iter(self.registry.data['users']))
        self.change(action='user',id=u,name='Gestore prova',login='fixture_admin',enabled=True,password='',access_admin=False,acl=None);self.assertFalse(self.registry.is_manager(session))
    def test_admin_requires_personal_password_and_bad_role_type_is_rejected(self):
        for role,password in [(True,''),('true','Fixture-password1!')]:
            with self.assertRaises(access.AccessError):self.change(action='user',name='Gestore prova',login='fixture_admin',enabled=True,password=password,access_admin=role,acl=None)
    def test_queued_remote_admin_operation_rechecks_actor_and_prevents_last_admin_removal(self):
        session=self.manager();u=next(iter(self.registry.data['users']))
        with self.assertRaisesRegex(access.AccessError,'almeno un'):
            self.registry.administer({'revision':self.registry.data['revision'],'action':'user','id':u,'name':'Gestore prova','login':'fixture_admin','enabled':False,'password':'','access_admin':True,'acl':None},actor=session)
        self.registry.logout(session)
        with self.assertRaisesRegex(access.AccessError,'revocato'):
            self.registry.administer({'revision':self.registry.data['revision'],'action':'settings','mode':'automatic','require_login':False,'acl':access.DEFAULT_ACL},actor=session)
    def test_setup_file_is_private_before_write_not_reissued_while_valid_and_never_public(self):
        observed=[]
        self.registry.protect=lambda p:observed.append(p.read_bytes())
        self.registry.prepare_admin_setup();first=code(self.registry);self.assertTrue(observed);self.assertEqual(observed[0],b'');self.assertNotIn(first,self.registry.path.read_text());self.assertNotIn('admin_setup',json.dumps(self.registry.snapshot()))
        self.registry.prepare_admin_setup();self.assertEqual(code(self.registry),first)
        self.now[0]+=3601;self.registry.prepare_admin_setup();self.assertNotEqual(code(self.registry),first)
    def test_first_admin_setup_is_one_time_and_creates_authenticated_admin(self):
        self.registry.prepare_admin_setup();secret=code(self.registry);token,session=self.registry.bootstrap_admin(self.session,{'code':secret,'name':'Gestore prova','login':'fixture_admin','password':'Fixture-password1!'},'192.168.1.77')
        self.assertTrue(self.registry.is_manager(session));self.assertFalse(self.registry.setup_available());self.assertFalse(self.registry.path.with_name('admin_setup.txt').exists());self.assertNotIn(secret,self.registry.path.read_text());self.assertNotIn('Fixture-password1!',self.registry.path.read_text());self.assertIsNone(self.registry.session(self.cookie))
        with self.assertRaises(access.AccessError):self.registry.bootstrap_admin(session,{'code':secret},'192.168.1.77')
        with self.assertRaises(access.AccessError):self.registry.prepare_admin_setup()
    def test_wrong_expired_codes_blocked_pc_and_write_failure_never_create_an_admin(self):
        self.registry.prepare_admin_setup();secret=code(self.registry)
        with self.assertRaises(access.AccessError):self.registry.bootstrap_admin(self.session,{'code':'x'*43},'192.168.1.77')
        self.now[0]+=3601
        with self.assertRaises(access.AccessError):self.registry.bootstrap_admin(self.session,{'code':secret},'192.168.1.77')
        self.assertEqual(self.registry.data['users'],{})
        self.registry.protect=lambda path:(_ for _ in ()).throw(OSError('fixture'))
        old=deepcopy(self.registry.data)
        with self.assertRaises(OSError):self.registry.prepare_admin_setup()
        self.assertEqual(self.registry.data,old)
    def test_password_change_and_pc_disable_invalidate_manager_immediately(self):
        session=self.manager();u=next(iter(self.registry.data['users']))
        self.change(action='user',id=u,name='Gestore prova',login='fixture_admin',enabled=True,password='Different-Fixture-password1!2!',access_admin=True,acl=None)
        self.assertFalse(self.registry.is_manager(session))
        session=self.registry.login(session,'fixture_admin','Different-Fixture-password1!2!','192.168.1.77')[1];self.assertTrue(self.registry.is_manager(session));d=self.registry.subject(session)[0]
        self.change(action='pc',id=d['id'],name=d['name'],enabled=False,require_login=False,user_id='',acl=None);self.assertFalse(self.registry.is_manager(session))
    def test_setup_attempt_limit_and_persistence_failure_never_leave_active_code(self):
        self.registry.prepare_admin_setup()
        for _ in range(5):
            with self.assertRaises(access.AccessError):self.registry.bootstrap_admin(self.session,{'code':'x'*43},'192.168.1.77')
        with self.assertRaisesRegex(access.AccessError,'Troppi'):self.registry.bootstrap_admin(self.session,{'code':code(self.registry)},'192.168.1.77')
        self.now[0]+=3601;old=deepcopy(self.registry.data)
        with patch.object(self.registry,'save',side_effect=OSError('fixture')),self.assertRaises(OSError):self.registry.prepare_admin_setup()
        self.assertEqual(self.registry.data,old);self.assertFalse(self.registry.path.with_name('admin_setup.txt').exists())
    def test_named_profiles_roundtrip_separate_types_and_permission_copy_does_not_copy_identity(self):
        session=self.manager();before=deepcopy(self.registry.data['devices']);users=deepcopy(self.registry.data['users'])
        policy={'all':[],'cameras':{'ip:test':['view'],'meet:cam-demo':['view']}}
        view={'tab':'custom','selected':['cam-ip-test-1','cam-demo'],'layout':'focus','featured':['cam-ip-test-1']}
        self.change(action='profile',kind='permissions',name='Magazzino',value=policy);self.change(action='profile',kind='view',name='Magazzino',value=view)
        self.assertEqual(self.registry.data['devices'],before);self.assertEqual(self.registry.data['users'],users)
        restored=access.Registry(self.registry.path);self.assertFalse(restored.fault);self.assertEqual(len(restored.snapshot()['profiles']),2)
        for item in restored.snapshot()['profiles']:self.assertEqual(item['value'],view if item['kind']=='view' else policy)
        d=next(iter(self.registry.data['devices'].values()));self.change(action='pc',id=d['id'],name=d['name'],enabled=True,require_login=False,user_id='',acl=policy)
        self.assertTrue(self.registry.permits(session,'ip:test','view'));self.assertFalse(self.registry.permits(session,'ip:test','configure'));self.assertFalse(self.registry.permits(session,'ip:other','view'))
        saved=next(p for p in self.registry.snapshot()['profiles'] if p['kind']=='permissions');self.change(action='profile_delete',id=saved['id']);self.assertEqual(self.registry.data['devices'][d['id']]['acl'],policy)
    def test_profile_validation_and_stale_save_are_atomic(self):
        view={'tab':'custom','selected':['cam-demo'],'layout':'compact','featured':[]}
        self.change(action='profile',kind='view',name='Profilo',value=view);before=deepcopy(self.registry.data)
        bad=[{'kind':'view','name':'profilo','value':view},{'kind':'view','name':'Altro','value':{**view,'layout':'invalid'}},{'kind':'permissions','name':'Altro','value':{'all':['configure'],'cameras':{}}},{'kind':'view','name':'Altro','value':{**view,'selected':['../../secret']}},{'kind':'view','name':'Altro','value':{**view,'selected':['cam-demo']*513}}]
        for body in bad:
            with self.assertRaises(access.AccessError):self.change(action='profile',**body)
            self.assertEqual(self.registry.data,before)
        with self.assertRaises(access.AccessError):self.registry.administer({'revision':-1,'action':'profile_delete','id':next(iter(before['profiles']))})
        self.assertEqual(self.registry.data,before)
    def saved_view(self):
        self.change(action='profile',kind='view',name='Vista assegnata',value={'tab':'custom','selected':['cam-ip-test-1','cam-ip-hidden-1','cam-demo'],'featured':['cam-ip-hidden-1'],'layout':'large'})
        return next(p['id'] for p in self.registry.snapshot()['profiles'] if p['kind']=='view')
    def assign_view(self,profile_id):
        d=self.registry.subject(self.session)[0]
        self.change(action='pc',id=d['id'],name=d['name'],enabled=d['enabled'],require_login=d['require_login'],user_id=d['user_id'],acl=d['acl'],view_profile_id=profile_id)
    def test_assigned_view_is_persistent_filtered_and_never_changes_camera_permissions(self):
        key=self.saved_view();self.change(action='settings',mode='automatic',require_login=False,acl={'all':[],'cameras':{'ip:test':['view']}});before=deepcopy(self.registry.data['default_acl']);self.assign_view(key)
        value=self.registry.own_status(self.session)['view_assignment'];self.assertEqual(value['value']['selected'],['cam-ip-test-1']);self.assertEqual(value['value']['featured'],[]);self.assertFalse(self.registry.permits(self.session,'ip:hidden','view'));self.assertEqual(self.registry.data['default_acl'],before)
        restored=access.Registry(self.registry.path);self.assertFalse(restored.fault);session,_,_=restored.connect(self.pc,None,'PC riconnesso','192.168.1.77');self.assertEqual(restored.own_status(session)['view_assignment']['profile_id'],key)
    def test_assignment_revision_survives_new_sessions_and_server_restart_but_reassignment_is_new(self):
        key=self.saved_view();self.assign_view(key);first=self.registry.own_status(self.session)
        other,_,_=self.registry.connect(self.pc,None,'PC riconnesso','192.168.50.77')
        second=self.registry.own_status(other)
        self.assertEqual(first['view_assignment']['revision'],second['view_assignment']['revision'])
        self.assertNotEqual(first['revision'],second['revision'])
        restored=access.Registry(self.registry.path);session,_,_=restored.connect(self.pc,None,'PC riconnesso','192.168.50.77')
        self.assertEqual(first['view_assignment']['revision'],restored.own_status(session)['view_assignment']['revision'])
        self.assign_view(key);self.assertNotEqual(first['view_assignment']['revision'],self.registry.own_status(other)['view_assignment']['revision'])
    def test_assignment_reapply_profile_edits_and_acl_changes_refresh_view_without_media_revision(self):
        key=self.saved_view();self.assign_view(key);first=self.registry.own_status(self.session);self.assertEqual(first,self.registry.own_status(self.session));self.assign_view(key);second=self.registry.own_status(self.session);self.assertNotEqual(first['view_assignment']['revision'],second['view_assignment']['revision']);self.assertEqual(first['revision'],second['revision'])
        self.change(action='profile',id=key,kind='view',name='Vista assegnata',value={'tab':'ip','layout':'focus','selected':['cam-ip-test-1'],'featured':[]});third=self.registry.own_status(self.session);self.assertNotEqual(second['view_assignment']['revision'],third['view_assignment']['revision']);self.assertEqual(third['view_assignment']['value']['layout'],'focus');self.assertEqual(second['revision'],third['revision'])
        self.change(action='settings',mode='automatic',require_login=False,acl={'all':[],'cameras':{}});self.assertEqual(self.registry.own_status(self.session)['view_assignment']['value']['selected'],[])
    def test_pending_disabled_and_other_pcs_never_receive_someone_elses_assignment(self):
        key=self.saved_view();self.assign_view(key);other,_,_=self.registry.connect(None,None,'Altro PC','192.168.1.78');self.assertIsNone(self.registry.own_status(other)['view_assignment']);self.session['approval']='pending';self.assertIsNone(self.registry.own_status(self.session)['view_assignment']);self.session['approval']='approved'
        d=self.registry.subject(self.session)[0];self.change(action='pc',id=d['id'],name=d['name'],enabled=False,require_login=False,user_id='',acl=None);self.assertIsNone(self.registry.own_status(self.session)['view_assignment'])
    def test_invalid_missing_and_permissions_profile_assignments_are_atomic(self):
        self.change(action='profile',kind='permissions',name='Solo permessi',value=access.DEFAULT_ACL);key=next(iter(self.registry.data['profiles']));before=deepcopy(self.registry.data)
        for value in [key,'missing',None,[],True]:
            with self.assertRaises(access.AccessError):self.assign_view(value)
            self.assertEqual(self.registry.data,before)
    def test_removal_deletion_and_legacy_pc_forms_preserve_identity_and_rights(self):
        key=self.saved_view();self.assign_view(key);d=self.registry.subject(self.session)[0];nonce=d['view_assignment']
        self.change(action='pc',id=d['id'],name=d['name'],enabled=True,require_login=False,user_id='',acl=None);self.assertEqual(self.registry.subject(self.session)[0]['view_assignment'],nonce)
        self.assign_view('');self.assertIsNone(self.registry.own_status(self.session)['view_assignment']);self.assign_view(key);self.change(action='profile_delete',id=key);self.assertIsNone(self.registry.own_status(self.session)['view_assignment']);self.assertFalse(access.Registry(self.registry.path).fault);self.assertTrue(self.registry.permits(self.session,'ip:test','view'))
    def test_meet_self_shortcut_filters_current_and_future_webcams_without_changing_ip_rights(self):
        d=self.registry.subject(self.session)[0];before=self.registry.own_status(self.session)['revision'];policy=deepcopy(self.registry.data['default_acl'])
        self.change(action='pc',id=d['id'],name=d['name'],enabled=True,require_login=False,user_id='',acl=None,meet_self_only=True)
        self.assertTrue(self.registry.permits(self.session,'meet:'+d['stream'],'view'));self.assertFalse(self.registry.permits(self.session,'meet:cam-other','view'));self.assertTrue(self.registry.permits(self.session,'ip:test','recordings'));self.assertEqual(self.registry.data['default_acl'],policy);self.assertNotEqual(before,self.registry.own_status(self.session)['revision'])
        future,_,_=self.registry.connect(None,None,'PC futuro','192.168.1.78');future_device=self.registry.subject(future)[0];self.assertFalse(self.registry.permits(self.session,'meet:'+future_device['stream'],'view'));self.assertFalse(access.Registry(self.registry.path).fault)
        self.change(action='pc',id=d['id'],name=d['name'],enabled=True,require_login=False,user_id='',acl=None);self.assertTrue(self.registry.subject(self.session)[0]['meet_self_only'])
        with self.assertRaises(access.AccessError):self.change(action='pc',id=d['id'],name=d['name'],enabled=True,require_login=False,user_id='',acl=None,meet_self_only='yes')
        self.change(action='pc',id=d['id'],name=d['name'],enabled=True,require_login=False,user_id='',acl=None,meet_self_only=False);self.assertTrue(self.registry.permits(self.session,'meet:cam-other','view'))
    def test_meet_self_shortcut_replaces_pc_meet_rules_but_preserves_ip_and_user_limits(self):
        d=self.registry.subject(self.session)[0];pc_policy={'all':[],'cameras':{'ip:test':['view','recordings']}}
        self.change(action='pc',id=d['id'],name=d['name'],enabled=True,require_login=False,user_id='',acl=pc_policy,meet_self_only=True)
        self.assertTrue(self.registry.permits(self.session,'meet:'+d['stream'],'view'));self.assertFalse(self.registry.permits(self.session,'meet:cam-other','view'));self.assertTrue(self.registry.permits(self.session,'ip:test','recordings'));self.assertFalse(self.registry.permits(self.session,'ip:other','view'));self.assertEqual(self.registry.subject(self.session)[0]['acl'],pc_policy)
        self.change(action='user',name='Utente limitato',login='fixture_limited',enabled=True,password='',acl={'all':[],'cameras':{'ip:test':['view']}});u=next(iter(self.registry.data['users']))
        self.change(action='pc',id=d['id'],name=d['name'],enabled=True,require_login=False,user_id=u,acl=pc_policy,meet_self_only=True);self.assertFalse(self.registry.permits(self.session,'meet:'+d['stream'],'view'));self.assertFalse(self.registry.permits(self.session,'ip:test','recordings'));self.assertTrue(self.registry.permits(self.session,'ip:test','view'))
    def test_old_registry_migrates_without_granting_admin_to_existing_users(self):
        self.change(action='user',name='Profilo prova',login='fixture',enabled=True,password='Fixture-password1!',acl=None)
        data=deepcopy(self.registry.data)
        for u in data['users'].values():u.pop('access_admin',None)
        self.registry.path.write_text(json.dumps(data));restored=access.Registry(self.registry.path)
        self.assertFalse(restored.fault);self.assertFalse(restored.snapshot()['users'][0]['access_admin']);self.assertTrue(restored.setup_available())

class Routes(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp=tempfile.TemporaryDirectory();base=Path(self.temp.name);self.backend=fixtures.Backend()
        self.patches=[patch.object(video.aiohttp,'ClientSession',return_value=self.backend),patch.object(video.ip_cameras,'load',return_value={'test':fixtures.ROW})]
        for p in self.patches:p.start()
        self.app=video.make_app({'width':640,'height':480,'fps':10,'bitrate':450000},base)
        @web.middleware
        async def remote(request,handler):return await handler(request.clone(remote='127.0.0.1' if request.headers.get('X-Fixture-Admin')=='yes' else '192.168.1.77'))
        self.app.middlewares.insert(0,remote);self.client=TestClient(TestServer(self.app));await self.client.start_server();self.service=self.app['access_service'];self.registry=self.service.registry;self.registry.data['web_require_login']=False;self.origin={'Origin':'https://'+self.client.make_url('/').authority};self.cookies={};await self.connect()
    async def asyncTearDown(self):
        await self.client.close()
        for p in self.patches:p.stop()
        self.temp.cleanup()
    connect=fixtures.Gateway.connect
    headers=fixtures.Gateway.headers
    change=fixtures.Gateway.change
    async def login_manager(self):
        self.change(action='user',name='Gestore prova',login='fixture_admin',password='Fixture-password1!',enabled=True,access_admin=True,acl=None)
        response=await self.client.post('/api/access/login',json={'login':'fixture_admin','password':'Fixture-password1!'},headers=self.headers());self.assertEqual(response.status,200);self.cookies.update({k:m.value for k,m in response.cookies.items()});self.client.session.cookie_jar.clear();return await response.json()
    async def test_password_login_allows_only_access_management_and_logout_revokes(self):
        self.assertEqual((await self.client.get('/api/access/manage',headers=self.headers())).status,403)
        status=await self.login_manager();self.assertTrue(status['can_manage_access']);self.assertFalse(status['admin'])
        response=await self.client.get('/api/access/manage',headers=self.headers());self.assertEqual(response.status,200);self.assertNotIn('password_hash',await response.text())
        snapshot=await response.json();response=await self.client.post('/api/access/manage',json={'action':'settings','revision':snapshot['revision'],'mode':'manual','require_login':False,'acl':access.DEFAULT_ACL},headers=self.headers());self.assertEqual(response.status,200)
        self.assertEqual((await self.client.get('/api/ip-cameras',headers=self.headers())).status,403);self.assertEqual((await self.client.get('/api/archive',headers=self.headers())).status,403)
        response=await self.client.post('/api/access/logout',json={},headers=self.headers());self.cookies.update({k:m.value for k,m in response.cookies.items()});self.client.session.cookie_jar.clear();self.assertEqual((await self.client.get('/api/access/manage',headers=self.headers())).status,403)
    async def test_body_cannot_spoof_role_and_management_write_rechecks_revoked_actor(self):
        await self.login_manager();session=next(s for s in self.registry.sessions.values() if s['user_id']);original=self.service.body
        async def revoke(request):
            body=await original(request);self.registry.sessions.pop(session['id']);return body
        with patch.object(self.service,'body',side_effect=revoke):
            response=await self.client.post('/api/access/manage',json={'action':'settings','revision':self.registry.data['revision'],'mode':'manual','require_login':False,'acl':access.DEFAULT_ACL,'admin':True},headers=self.headers());self.assertEqual(response.status,400)
        self.assertEqual(self.registry.data['mode'],'automatic')
    async def test_view_profiles_are_shared_filtered_and_only_managers_can_write(self):
        value={'tab':'custom','selected':['cam-ip-test-1','cam-ip-hidden-1','cam-demo'],'layout':'focus','featured':['cam-ip-hidden-1']}
        self.change(action='profile',kind='view',name='Vista prova',value=value)
        self.change(action='profile',kind='permissions',name='Permessi riservati',value={'all':[],'cameras':{'ip:hidden':['view']}})
        self.change(action='settings',mode='automatic',require_login=False,acl={'all':[],'cameras':{'ip:test':['view']}})
        response=await self.client.get('/api/access/profiles',headers=self.headers());self.assertEqual(response.status,200);data=await response.json();self.assertFalse(data['can_manage']);self.assertEqual(len(data['profiles']),1);self.assertEqual(data['profiles'][0]['value']['selected'],['cam-ip-test-1']);self.assertEqual(data['profiles'][0]['value']['featured'],[]);self.assertNotIn('Permessi riservati',await response.text())
        response=await self.client.post('/api/access/profiles',json={'action':'profile','kind':'view','revision':data['revision'],'name':'Non consentito','value':value},headers=self.headers());self.assertEqual(response.status,403)
        await self.login_manager();revision=(await (await self.client.get('/api/access/profiles',headers=self.headers())).json())['revision']
        response=await self.client.post('/api/access/profiles',json={'action':'profile','kind':'view','revision':revision,'name':'Altra vista','value':value},headers=self.headers());self.assertEqual(response.status,200);self.assertTrue((await response.json())['can_manage']);self.assertFalse(self.registry.permits(next(s for s in self.registry.sessions.values() if s['user_id']),'ip:hidden','view'))
        self.assertEqual((await self.client.post('/api/access/profiles',json={'action':'profile','kind':'view','name':'Senza origine','value':value,'revision':self.registry.data['revision']},headers={'Cookie':self.headers()['Cookie']})).status,403)
        self.change(action='settings',mode='automatic',require_login=True,acl=access.DEFAULT_ACL);response=await self.client.post('/api/access/logout',json={},headers=self.headers());self.cookies.update({k:m.value for k,m in response.cookies.items()});self.client.session.cookie_jar.clear();self.assertEqual((await self.client.get('/api/access/profiles',headers=self.headers())).status,403)
    async def test_profile_post_rechecks_revoked_manager_and_permission_profiles_stay_in_management(self):
        await self.login_manager();session=next(s for s in self.registry.sessions.values() if s['user_id']);original=self.service.body;body={'action':'profile','kind':'view','name':'Prova','value':{'tab':'all','layout':'compact','selected':[],'featured':[]},'revision':self.registry.data['revision']}
        async def revoke(request):
            result=await original(request);self.registry.sessions.pop(session['id']);return result
        with patch.object(self.service,'body',side_effect=revoke):self.assertEqual((await self.client.post('/api/access/profiles',json=body,headers=self.headers())).status,400)
        self.assertNotIn('profiles',self.registry.data)
    async def test_admin_assigns_another_pc_and_existing_session_receives_filtered_view(self):
        await self.login_manager();target,pc,cookie=self.registry.connect(None,None,'PC destinatario','192.168.1.78');d=self.registry.subject(target)[0]
        self.change(action='profile',kind='view',name='Destinazione',value={'tab':'custom','selected':['cam-ip-test-1','cam-ip-hidden-1'],'featured':['cam-ip-hidden-1'],'layout':'large'});profile_id=next(iter(self.registry.data['profiles']))
        body={'action':'pc','id':d['id'],'name':d['name'],'enabled':True,'require_login':False,'user_id':'','acl':{'all':[],'cameras':{'ip:test':['view']}},'view_profile_id':profile_id,'revision':self.registry.data['revision']}
        response=await self.client.post('/api/access/manage',json=body,headers=self.headers());self.assertEqual(response.status,200)
        response=await self.client.post('/api/access/connect',json={'name':'PC destinatario','pc_id':'fake-other-pc'},headers={**self.origin,'Cookie':access.PC_COOKIE+'='+pc+'; '+access.SESSION_COOKIE+'='+cookie});self.assertEqual(response.status,200);status=await response.json();self.assertEqual(status['view_assignment']['value']['selected'],['cam-ip-test-1']);self.assertEqual(status['view_assignment']['value']['featured'],[]);self.assertFalse(status['can_manage_access'])
        self.client.session.cookie_jar.clear();self.assertIsNone((await (await self.client.get('/api/access/self',headers=self.headers())).json())['view_assignment'])
    async def test_ordinary_clients_cannot_assign_views_or_spoof_their_assignment(self):
        self.change(action='profile',kind='view',name='Prova',value={'tab':'custom','selected':['cam-ip-test-1'],'featured':[],'layout':'large'});key=next(iter(self.registry.data['profiles']));d=next(iter(self.registry.data['devices'].values()))
        response=await self.client.post('/api/access/manage',json={'action':'pc','id':d['id'],'view_profile_id':key,'revision':self.registry.data['revision']},headers=self.headers());self.assertEqual(response.status,403)
        response=await self.client.post('/api/access/connect',json={'name':d['name'],'view_profile_id':key},headers=self.headers());self.assertEqual(response.status,200);self.assertIsNone((await response.json())['view_assignment']);self.assertNotIn('view_profile_id',self.registry.data['devices'][d['id']])
    async def test_meet_self_shortcut_hides_other_meet_streams_but_keeps_ip_cameras(self):
        d=next(iter(self.registry.data['devices'].values()));self.change(action='pc',id=d['id'],name=d['name'],enabled=True,require_login=False,user_id='',acl=None,meet_self_only=True)
        response=await self.client.get('/api/streams',headers=self.headers());self.assertEqual(response.status,200);items=(await response.json())['items'];self.assertTrue(any(i['kind']=='ip' for i in items));self.assertFalse(any(i['kind']=='meet' and i['name']!=d['stream'] for i in items))
    async def test_bootstrap_requires_registered_pc_and_origin_does_not_return_code(self):
        self.assertEqual((await self.client.post('/api/access/admin-setup',json={'action':'prepare'},headers=self.origin)).status,403)
        self.assertEqual((await self.client.post('/api/access/admin-setup',json={'action':'prepare'},headers={'Cookie':self.headers()['Cookie']})).status,403)
        response=await self.client.post('/api/access/admin-setup',json={'action':'prepare'},headers=self.headers());self.assertEqual(response.status,200);secret=code(self.registry);self.assertNotIn(secret,await response.text());self.assertEqual((await self.client.get('/admin_setup.txt',headers=self.headers())).status,404)
        response=await self.client.post('/api/access/admin-setup',json={'action':'create','code':secret,'login':'fixture_admin','name':'Gestore prova','password':'Fixture-password1!'},headers=self.headers());self.assertEqual(response.status,200);self.assertTrue((await response.json())['can_manage_access']);self.cookies.update({k:m.value for k,m in response.cookies.items()});self.client.session.cookie_jar.clear();self.assertEqual((await self.client.get('/api/access/manage',headers=self.headers())).status,200)
        self.assertEqual((await self.client.post('/api/access/admin-setup',json={'action':'prepare'},headers=self.headers())).status,403)

if __name__=='__main__':unittest.main()
