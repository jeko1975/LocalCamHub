# Copyright (C) 2026 LocalCamHub contributors; SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Unione amministrativa dei PC: solo identita e configurazioni dimostrative."""
from copy import deepcopy
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from localcamhub_app.server.access_routes import access
import test_remote_admin as fixtures


class Merge(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup)
        self.path=Path(self.temp.name)/'registry.json';self.r=access.Registry(self.path)
        self.sessions=[];self.cookies=[];self.ids=[]
        for name in ('Reparto storico','Nome Windows duplicato','Altro PC'):
            session,cookie,_=self.r.connect(None,None,name,'192.168.1.10')
            self.sessions.append(session);self.cookies.append(cookie);self.ids.append(session['pc_id'])
        self.a,self.b,self.other=self.ids
        self.change(action='profile',kind='view',name='Vista originale',value={'tab':'custom','selected':[],'featured':[],'layout':'compact'})
        self.view=next(iter(self.r.data['profiles']))
        self.change(action='pc',id=self.a,name='Reparto storico',enabled=True,require_login=False,user_id='',acl={'all':[],'cameras':{'ip:test':['view','recordings']}},meet_self_only=True,plates_enabled=False,view_profile_id=self.view)
        self.change(action='pc',id=self.b,name='Nome Windows duplicato',enabled=False,require_login=True,user_id='',acl={'all':['view'],'cameras':{'ip:test':['view','ptz']}},meet_self_only=False,plates_enabled=True)
    def change(self,**body):self.r.administer({'revision':self.r.data['revision'],**body})
    def body(self,keep=None,duplicate=None,**sources):
        keep=keep or self.a;duplicate=duplicate or self.b
        return {'action':'pc_merge','revision':self.r.data['revision'],'keep':keep,'duplicate':duplicate,'sources':{key:sources.get(key,keep) for key in ('name','permissions','access','view')}}
    def test_record_identity_and_four_setting_sources_are_independent_and_persistent(self):
        original=deepcopy(self.r.data);protected=[];self.r.protect=lambda path:protected.append((path.name,path.read_bytes()))
        self.r.administer(self.body(name=self.b,permissions=self.a,access=self.b,view=self.a))
        kept=self.r.data['devices'][self.a]
        for field in ('id','stream','key_hash','first_seen'):self.assertEqual(kept[field],original['devices'][self.a][field])
        self.assertEqual(kept['name'],original['devices'][self.b]['name']);self.assertFalse(kept['enabled']);self.assertTrue(kept['require_login'])
        self.assertEqual(kept['acl'],original['devices'][self.a]['acl']);self.assertTrue(kept['meet_self_only']);self.assertFalse(kept['plates_enabled'])
        self.assertEqual(kept['view_profile_id'],self.view);self.assertNotEqual(kept['view_assignment'],original['devices'][self.a]['view_assignment'])
        self.assertEqual(self.r.data['devices'][self.other],original['devices'][self.other])
        self.assertEqual(self.r.data['default_acl'],original['default_acl'])
        backup=list(self.path.parent.glob('*.before-pc-merge-*.json'));self.assertEqual(len(backup),1)
        self.assertEqual(json.loads(backup[0].read_text()),original);self.assertIn((backup[0].name,b''),protected)
        restored=access.Registry(self.path);self.assertFalse(restored.fault)
        for token in self.cookies[:2]:self.assertEqual(restored.device(token)['id'],self.a)
        public=json.dumps(restored.snapshot());self.assertNotIn('key_hash',public);self.assertNotIn('key_aliases',public)
        for cookie in self.cookies:self.assertNotIn(cookie,self.path.read_text());self.assertNotIn(cookie,backup[0].read_text())
    def test_reverse_record_choice_keeps_its_stream_but_can_copy_all_old_settings(self):
        original=deepcopy(self.r.data['devices'][self.a]);self.r.administer(self.body(keep=self.b,duplicate=self.a,**dict.fromkeys(('name','permissions','access','view'),self.a)))
        kept=self.r.data['devices'][self.b];self.assertEqual(kept['name'],'Reparto storico');self.assertTrue(kept['enabled']);self.assertEqual(kept['acl'],original['acl'])
        for cookie in self.cookies[:2]:self.assertEqual(self.r.device(cookie)['id'],self.b)
    def test_references_are_remapped_and_colliding_explicit_permissions_intersect(self):
        old=self.r.data['devices'][self.b]['stream'];new=self.r.data['devices'][self.a]['stream']
        policy={'all':[],'cameras':{'meet:'+old:['view','ptz'],'meet:'+new:['view','recordings'],'ip:test':['view','configure']}}
        self.change(action='settings',mode='automatic',require_login=False,acl=policy)
        self.change(action='profile',kind='permissions',name='Permessi prova',value=policy)
        self.change(action='user',name='Utente prova',login='fixture',password='',enabled=True,acl={'all':[],'cameras':{'meet:'+old:['view']}})
        value={'tab':'custom','layout':'compact','selected':[old,new],'featured':[old],'panel':{'active':'a','groups':[{'id':'a','name':'Gruppo','cameras':[{'name':old,'size':4},{'name':new,'size':1}]}]},'tabs':{'meet':[{'name':old,'size':2},{'name':new,'size':4}]}}
        self.change(action='profile',id=self.view,kind='view',name='Vista originale',value=value)
        self.r.administer(self.body());self.assertEqual(self.r.data['default_acl']['cameras'],{'meet:'+new:['view'],'ip:test':['view','configure']})
        permission=next(p for p in self.r.data['profiles'].values() if p['kind']=='permissions');self.assertEqual(permission['value'],self.r.data['default_acl'])
        self.assertEqual(next(iter(self.r.data['users'].values()))['acl']['cameras'],{'meet:'+new:['view']})
        view=self.r.data['profiles'][self.view]['value'];self.assertEqual(view['selected'],[new]);self.assertEqual(view['featured'],[new]);self.assertEqual(view['panel']['groups'][0]['cameras'],[{'name':new,'size':4}]);self.assertEqual(view['tabs']['meet'],[{'name':new,'size':2}])
        self.assertNotIn(old,json.dumps(self.r.data))
    def test_sessions_revoked_only_after_success_and_new_connections_respect_manual_mode(self):
        self.change(action='settings',mode='manual',require_login=False,acl=access.DEFAULT_ACL)
        self.r.administer(self.body())
        self.assertEqual([s['approval'] for s in self.sessions],['expired','expired','approved'])
        for cookie in self.cookies[:2]:
            session,new,_=self.r.connect(cookie,None,'Nuovo nome Windows','192.168.1.20')
            self.assertIsNone(new);self.assertEqual(session['pc_id'],self.a);self.assertEqual(self.r.state(session),'pending');self.assertEqual(session['user_id'],'')
        self.assertEqual(len(self.r.data['devices']),2)
    def test_repeated_merges_keep_all_prior_cookie_aliases(self):
        self.r.administer(self.body());self.r.administer(self.body(duplicate=self.other))
        for cookie in self.cookies:self.assertEqual(self.r.device(cookie)['id'],self.a)
        self.assertEqual(len(self.r.data['devices']),1)
    def test_invalid_stale_and_repeated_requests_are_atomic(self):
        for edit in (lambda b:b.update(duplicate=self.a),lambda b:b.update(keep='missing'),lambda b:b.update(revision=-1),lambda b:b.update(sources=[]),lambda b:b['sources'].update(view=self.other),lambda b:b['sources'].pop('access')):
            before=deepcopy(self.r.data);raw=self.path.read_bytes();body=self.body();edit(body)
            with self.assertRaises(access.AccessError):self.r.administer(body)
            self.assertEqual(self.r.data,before);self.assertEqual(self.path.read_bytes(),raw)
        self.assertEqual(list(self.path.parent.glob('*.before-pc-merge-*.json')),[])
        body=self.body();self.r.administer(body);after=deepcopy(self.r.data)
        with self.assertRaises(access.AccessError):self.r.administer(body)
        self.assertEqual(self.r.data,after)
    def test_backup_protection_and_save_errors_leave_registry_and_sessions_unchanged(self):
        before=deepcopy(self.r.data);sessions=deepcopy(self.r.sessions);raw=self.path.read_bytes()
        with patch.object(self.r,'protect',side_effect=OSError('fixture')):
            with self.assertRaises(OSError):self.r.administer(self.body())
        self.assertEqual(self.r.data,before);self.assertEqual(self.r.sessions,sessions);self.assertEqual(self.path.read_bytes(),raw)
        with patch.object(self.r,'save',side_effect=OSError('fixture')):
            with self.assertRaises(OSError):self.r.administer(self.body())
        self.assertEqual(self.r.data,before);self.assertEqual(self.r.sessions,sessions);self.assertEqual(self.path.read_bytes(),raw)
    def test_alias_limit_rejects_before_backup_or_session_changes(self):
        data=deepcopy(self.r.data);data['devices'][self.a]['key_aliases']=[access.digest('fake alias '+str(i)) for i in range(128)];self.r.save(data)
        before=deepcopy(self.r.data)
        with self.assertRaisesRegex(access.AccessError,'Alias'):self.r.administer(self.body())
        self.assertEqual(self.r.data,before);self.assertEqual(list(self.path.parent.glob('*.before-pc-merge-*.json')),[])
    def test_queued_request_rechecks_personal_admin_and_cannot_copy_a_role(self):
        actor=fixtures.Registry.manager(self)
        self.r.logout(actor);before=deepcopy(self.r.data)
        with self.assertRaisesRegex(access.AccessError,'revocato'):self.r.administer(self.body(),actor=actor)
        self.assertEqual(self.r.data,before)
    @property
    def registry(self):return self.r
    @property
    def session(self):return self.sessions[0]


class Routes(unittest.IsolatedAsyncioTestCase):
    asyncSetUp=fixtures.Routes.asyncSetUp
    asyncTearDown=fixtures.Routes.asyncTearDown
    connect=fixtures.Routes.connect
    headers=fixtures.Routes.headers
    change=fixtures.Routes.change
    login_manager=fixtures.Routes.login_manager
    def body(self):
        ids=list(self.registry.data['devices'])
        if len(ids)==1:
            self.registry.connect(None,None,'Duplicato prova','192.168.1.10');ids=list(self.registry.data['devices'])
        return {'action':'pc_merge','revision':self.registry.data['revision'],'keep':ids[0],'duplicate':ids[1],'sources':dict.fromkeys(('name','permissions','access','view'),ids[0])}
    async def test_non_admin_and_wrong_origin_cannot_merge(self):
        body=self.body();before=deepcopy(self.registry.data)
        response=await self.client.post('/api/access/manage',json=body,headers=self.headers());self.assertEqual(response.status,403)
        await self.login_manager();body=self.body();before=deepcopy(self.registry.data)
        response=await self.client.post('/api/access/manage',json=body,headers={**self.headers(),'Origin':'https://untrusted.example'});self.assertEqual(response.status,403);self.assertEqual(self.registry.data,before)
    async def test_remote_admin_merging_own_record_gets_success_and_reauthentication(self):
        await self.login_manager();body=self.body();response=await self.client.post('/api/access/manage',json=body,headers=self.headers());self.assertEqual(response.status,200)
        self.assertEqual(await response.json(),{'merged':True,'reauthenticate':True});self.assertEqual(len(self.registry.data['devices']),1)
        self.assertEqual((await self.client.get('/api/access/manage',headers=self.headers())).status,403)
    async def test_local_admin_receives_sanitized_registry_after_merge(self):
        response=await self.client.post('/api/access/manage',json=self.body(),headers=self.headers(admin=True));self.assertEqual(response.status,200)
        data=await response.json();self.assertEqual(len(data['devices']),1);self.assertNotIn('key_aliases',json.dumps(data));self.assertNotIn('key_hash',json.dumps(data))


if __name__=='__main__':unittest.main()
