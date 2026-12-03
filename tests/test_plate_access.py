# Copyright (C) 2026 LocalCamHub contributors; SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Accesso targhe spento inizialmente, per utente/PC, con revoca di immagini e job."""
from copy import deepcopy
import json
from pathlib import Path
from datetime import datetime,timezone,timedelta
import base64
import unittest
import test_access as access_tests
import test_recordings as fixtures
from localcamhub_app.server.access_routes import access

class Registry(unittest.TestCase):
    setUp=access_tests.Registry.setUp
    tearDown=access_tests.Registry.tearDown
    change=access_tests.Registry.change
    def set_pc(self,flag=None,acl=None,user=''):
        device=self.registry.subject(self.session)[0]
        body=dict(action='pc',id=device['id'],name=device['name'],enabled=True,require_login=False,user_id=user,acl=acl)
        if flag is not None:body['plates_enabled']=flag
        self.change(**body)
    def test_old_and_new_stations_start_off_and_optional_fields_preserve_an_explicit_grant(self):
        self.assertFalse(self.registry.plates_enabled(self.session))
        legacy=deepcopy(self.registry.data);legacy['devices'][self.session['pc_id']].pop('plates_enabled');self.registry.save(legacy)
        self.assertFalse(self.registry.plates_enabled(self.session))
        before=self.registry.own_status(self.session)['revision']
        self.set_pc(True);self.assertTrue(self.registry.plates_enabled(self.session));self.assertNotEqual(before,self.registry.own_status(self.session)['revision'])
        self.set_pc();self.assertTrue(self.registry.plates_enabled(self.session))
        restored=access.Registry(self.path,clock=lambda:self.now[0]);session,_,_=restored.connect(self.pc,None,'fixture','127.0.0.1')
        self.assertTrue(restored.plates_enabled(session))
        self.set_pc(False);self.assertFalse(self.registry.plates_enabled(self.session))
    def test_assigned_user_or_station_can_enable_the_module_but_admin_role_does_not(self):
        self.change(action='user',name='Utente prova',login='fixture_plates',enabled=True,password='Fixture-password1!',access_admin=True,acl=None)
        user=next(iter(self.registry.data['users']));self.set_pc(False,user=user)
        self.assertFalse(self.registry.plates_enabled(self.session))
        self.change(action='user',id=user,name='Utente prova',login='fixture_plates',enabled=True,password='',access_admin=True,acl=None,plates_enabled=True)
        self.assertTrue(self.registry.plates_enabled(self.session))
        self.set_pc(True,user=user)
        self.change(action='user',id=user,name='Utente prova',login='fixture_plates',enabled=True,password='',access_admin=True,acl=None,plates_enabled=False)
        self.assertTrue(self.registry.plates_enabled(self.session))
        self.set_pc(False,user=user);self.assertFalse(self.registry.plates_enabled(self.session))
    def test_invalid_feature_flags_are_rejected_atomically(self):
        device=self.registry.subject(self.session)[0]
        for flag in ('true',1,None):
            before=deepcopy(self.registry.data)
            with self.assertRaises(access.AccessError):self.change(action='pc',id=device['id'],name=device['name'],enabled=True,require_login=False,user_id='',acl=None,plates_enabled=flag)
            self.assertEqual(self.registry.data,before)
            with self.assertRaises(access.AccessError):self.change(action='user',name='Prova',login='fixture_plates',enabled=True,password='',acl=None,plates_enabled=flag)
            self.assertEqual(self.registry.data,before)

class Routes(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        await fixtures.Routes.asyncSetUp(self)
        self.service=self.client.server.app['access_service'];self.registry=self.service.registry
        self.session,self.pc_token,self.token=self.registry.connect(None,None,'Postazione prova','127.0.0.1')
        self.client.session.headers['Cookie']=access.PC_COOKIE+'='+self.pc_token+'; '+access.SESSION_COOKIE+'='+self.token
        self.plates=self.client.server.app['plate_recognition'];self.plates.config['confirmations']=1
        stamp=datetime.now(timezone.utc).isoformat(timespec='seconds')
        self.plates.record('cam-ip-test-1',[{'plate':'AB123CD','confidence':.95,'box':[.1,.2,.5,.3],'snapshot':base64.b64encode(b'\xff\xd8example\xff\xd9').decode()}],stamp)
        with self.plates.database() as db:self.event_id=db.execute('SELECT id FROM plates').fetchone()[0]
        day=datetime.now(timezone.utc).replace(hour=0,minute=0,second=0,microsecond=0)
        self.params={'start':day.isoformat(),'end':(day+timedelta(days=1)).isoformat()}
        self.root='/api/plate-events/'+self.event_id
    asyncTearDown=fixtures.Routes.asyncTearDown
    def grant(self,enabled,acl=None):
        device=self.registry.subject(self.session)[0]
        self.registry.administer({'revision':self.registry.data['revision'],'action':'pc','id':device['id'],'name':device['name'],'enabled':True,'require_login':False,'user_id':'','acl':acl,'plates_enabled':enabled})
    async def test_module_is_off_even_on_server_and_recording_permissions_still_limit_it(self):
        self.assertEqual((await self.client.get('/api/plate-events',params=self.params)).status,403)
        self.assertEqual((await self.client.get('/api/plates/test',params=self.params)).status,403)
        self.assertEqual((await self.client.get(self.root+'/snapshot')).status,403)
        self.assertEqual((await self.client.get('/api/ip-events/test',params={**self.params,'plate':'1'})).status,403)
        self.assertEqual((await self.client.post(self.root+'/video',json={},headers=self.origin)).status,403)
        self.grant(True)
        response=await self.client.get('/api/plate-events',params=self.params);self.assertEqual(response.status,200);self.assertEqual(len((await response.json())['items']),1)
        self.assertEqual((await self.client.get(self.root+'/snapshot')).status,200)
        self.grant(True,{'all':['view'],'cameras':{}})
        self.assertEqual((await self.client.get(self.root+'/snapshot')).status,403)
        self.assertEqual((await self.client.get('/api/plates/test',params=self.params)).status,403)
        self.assertEqual((await (await self.client.get('/api/plate-events',params=self.params)).json())['items'],[])
    async def test_revocation_blocks_already_obtained_media_jobs_without_disabling_normal_recordings(self):
        self.grant(True);archive=self.plates.archive;now=datetime.now(timezone.utc);ident='a'*64
        relative='test/'+now.strftime('%Y%m%d')+'/'+ident+'.mp4';path=archive.owned_path(Path(archive.config['directory']),relative);path.write_bytes(b'fixture video')
        with archive.database() as db:db.execute('INSERT INTO files VALUES (?,?,?,?,?,?,0)',(ident,'test',(now-timedelta(minutes=1)).strftime('%Y-%m-%dT%H:%M:%SZ'),(now+timedelta(minutes=1)).strftime('%Y-%m-%dT%H:%M:%SZ'),relative,13))
        reference=await (await self.client.post(self.root+'/video',json={},headers=self.origin)).json();self.assertNotEqual(reference['id'],ident)
        repeated=await (await self.client.post(self.root+'/video',json={},headers=self.origin)).json();self.assertEqual(repeated['id'],reference['id'])
        job=await (await self.client.post('/api/ip-event-media',json={'id':reference['id'],'preview':False},headers=self.origin)).json()
        self.assertEqual((await self.client.get(job['result']['url'])).status,200)
        self.grant(False)
        for url in (self.root+'/snapshot',job['result']['url'],'/api/ip-event-jobs/'+job['id']):self.assertEqual((await self.client.get(url)).status,403)
        self.assertEqual((await self.client.post('/api/ip-event-media',json={'id':reference['id'],'preview':False},headers=self.origin)).status,403)
        result=await (await self.client.get('/api/ip-events/test',params={**self.params,'source':'server'})).json()
        normal=await (await self.client.post('/api/ip-event-media',json={'id':result['result']['items'][0]['id'],'preview':False},headers=self.origin)).json()
        self.assertEqual((await self.client.get(normal['result']['url'])).status,200)
    async def test_local_browser_gets_a_station_identity_for_explicit_feature_assignment(self):
        self.client.session.headers.pop('Cookie',None)
        response=await self.client.post('/api/access/connect',json={'name':'Browser server'},headers=self.origin)
        self.assertFalse((await response.json())['plates_enabled']);self.assertIn(access.PC_COOKIE,response.cookies);self.assertIn(access.SESSION_COOKIE,response.cookies)

    async def test_server_personal_login_preserves_plate_identity_through_poll_and_logout(self):
        self.registry.administer({'revision':self.registry.data['revision'],'action':'settings','mode':'automatic','require_login':False,'acl':{'all':[],'cameras':{}}})
        self.registry.administer({'revision':self.registry.data['revision'],'action':'user','name':'Gestore prova','login':'fixture_local_plates','enabled':True,'password':'Fixture-password1!','access_admin':True,'plates_enabled':True,'acl':{'all':[],'cameras':{'ip:test':['view','recordings']}}})
        self.assertEqual((await self.client.get('/api/plate-events',params=self.params)).status,403)
        response=await self.client.post('/api/access/login',json={'login':'fixture_local_plates','password':'Fixture-password1!'},headers=self.origin)
        self.assertEqual(response.status,200)
        token=response.cookies[access.SESSION_COOKIE].value
        self.client.session.headers['Cookie']=access.PC_COOKIE+'='+self.pc_token+'; '+access.SESSION_COOKIE+'='+token
        before=await (await self.client.get('/api/access/self')).json()
        self.assertTrue(before['admin']);self.assertTrue(before['signed_in']);self.assertEqual(before['user'],'Gestore prova');self.assertTrue(before['plates_enabled'])
        polled=await (await self.client.post('/api/access/connect',json={'name':'Browser server'},headers=self.origin)).json()
        self.assertTrue(polled['signed_in']);self.assertEqual(polled['user'],before['user']);self.assertEqual(polled['revision'],before['revision'])
        self.assertEqual((await self.client.get('/api/plate-events',params=self.params)).status,200)
        items=(await (await self.client.get('/api/streams')).json())['items'];self.assertTrue(next(v for v in items if v.get('camera_id')=='test')['permissions']['plates'])
        response=await self.client.post('/api/access/logout',json={},headers=self.origin);self.assertEqual(response.status,200)
        token=response.cookies[access.SESSION_COOKIE].value;self.client.session.headers['Cookie']=access.PC_COOKIE+'='+self.pc_token+'; '+access.SESSION_COOKIE+'='+token
        after=await (await self.client.get('/api/access/self')).json();self.assertTrue(after['admin']);self.assertFalse(after['signed_in']);self.assertFalse(after['plates_enabled']);self.assertEqual(after['user'],'')
        self.assertEqual((await self.client.get('/api/plate-events',params=self.params)).status,403)

    async def test_server_revision_tracks_camera_acl_changes_even_when_plate_flag_stays_enabled(self):
        self.grant(True)
        before=await (await self.client.get('/api/access/self')).json();self.assertTrue(before['plates_enabled'])
        self.grant(True,{'all':['view'],'cameras':{}})
        after=await (await self.client.get('/api/access/self')).json();self.assertTrue(after['plates_enabled']);self.assertNotEqual(before['revision'],after['revision'])
        self.assertEqual((await self.client.get(self.root+'/snapshot')).status,403)

    async def test_tray_handoff_reuses_explicit_server_pc_and_cannot_be_replayed(self):
        self.service.config['port']=9443
        self.grant(True,{'all':['view','recordings'],'cameras':{}})
        device=self.registry.subject(self.session)[0];count=len(self.registry.data['devices'])
        self.registry.administer({'revision':self.registry.data['revision'],'action':'profile','kind':'view','name':'Vista server prova','value':{'tab':'custom','selected':['cam-ip-test-1'],'layout':'compact','featured':[]}})
        profile_id=next(iter(self.registry.data['profiles']))
        self.registry.administer({'revision':self.registry.data['revision'],'action':'pc','id':device['id'],'name':device['name'],'enabled':True,'require_login':False,'user_id':'','acl':device['acl'],'plates_enabled':True,'view_profile_id':profile_id})
        device=self.registry.subject(self.session)[0]
        token='Z'*43;path=self.registry.path.with_name('server_browser.json')
        path.write_text(json.dumps({'version':2,'pc':token,'pc_id':device['id']}),encoding='utf-8')
        before=deepcopy(device);link=await self.service.server_page();ticket=link.split('#server_open=')[1]
        response=await self.client.post('/api/access/server-open',json={'ticket':ticket},headers=self.origin)
        self.assertEqual(response.status,200);status=await response.json()
        self.assertEqual(status['pc_id'],device['id']);self.assertTrue(status['plates_enabled']);self.assertFalse(status['signed_in'])
        self.assertEqual(status['view_profile_name'],'Vista server prova');self.assertEqual(status['view_assignment']['profile_id'],profile_id)
        self.assertEqual(len(self.registry.data['devices']),count)
        after=self.registry.data['devices'][device['id']]
        for key in ('name','acl','view_profile_id','plates_enabled','user_id'):self.assertEqual(before.get(key),after.get(key))
        self.assertEqual(response.cookies[access.PC_COOKIE].value,token)
        self.assertEqual((await self.client.post('/api/access/server-open',json={'ticket':ticket},headers=self.origin)).status,403)
        link=await self.service.server_page();ticket=link.split('#server_open=')[1]
        self.service.is_server=lambda request:False
        self.assertEqual((await self.client.post('/api/access/server-open',json={'ticket':ticket},headers=self.origin)).status,403)
        self.service.is_server=lambda request:True
        self.assertEqual((await self.client.post('/api/access/server-open',json={'ticket':ticket},headers={'Origin':'https://foreign.invalid'})).status,403)
        self.service.server_tickets[access.digest(ticket)]['expires']=0
        self.assertEqual((await self.client.post('/api/access/server-open',json={'ticket':ticket},headers=self.origin)).status,403)

    async def test_native_server_starts_with_all_camera_rights_and_initializes_legacy_profile_once(self):
        self.service.config['port']=9443
        ordinary=deepcopy(self.registry.data['devices'][self.session['pc_id']])
        identity=self.service.server_identity();self.assertEqual(identity['version'],2)
        server=self.registry.data['devices'][identity['pc_id']]
        self.assertEqual(server['acl'],{'all':list(access.RIGHTS),'cameras':{}});self.assertTrue(server['plates_enabled'])
        session,_,_=self.registry.connect(identity['pc'],None,'Server','127.0.0.1')
        for resource in ('ip:test','ip:future-camera','meet:cam-future'):
            for right in access.RIGHTS:self.assertTrue(self.registry.permits(session,resource,right))
        self.assertEqual(ordinary,self.registry.data['devices'][ordinary['id']])
        # Simulate the prior identity-file format and a previously restricted server.
        self.registry.administer({'revision':self.registry.data['revision'],'action':'pc','id':server['id'],'name':'SERVER','enabled':True,'require_login':False,'user_id':'','plates_enabled':False,'acl':{'all':[],'cameras':{}}})
        identity['version']=1;path=self.registry.path.with_name('server_browser.json');path.write_text(json.dumps(identity),encoding='utf-8')
        restored=self.service.server_identity();self.assertEqual(restored['pc_id'],server['id']);self.assertEqual(restored['version'],2)
        current=self.registry.data['devices'][server['id']];self.assertEqual(current['name'],'SERVER');self.assertEqual(current['acl']['all'],list(access.RIGHTS));self.assertTrue(current['plates_enabled'])
        self.assertTrue(list(self.registry.path.parent.glob(self.registry.path.stem+'.before-server-permissions-*.json')))
        self.registry.administer({'revision':self.registry.data['revision'],'action':'pc','id':server['id'],'name':'SERVER','enabled':True,'require_login':True,'user_id':'','plates_enabled':False,'acl':{'all':['view'],'cameras':{}}})
        self.service.server_identity();current=self.registry.data['devices'][server['id']]
        self.assertEqual(current['acl']['all'],['view']);self.assertTrue(current['require_login']);self.assertFalse(current['plates_enabled'])

    async def test_manual_client_admission_does_not_wait_for_approval_of_native_server_pc(self):
        self.service.config['port']=9443;self.registry.data['mode']='manual'
        identity=self.service.server_identity();link=await self.service.server_page();ticket=link.split('#server_open=')[1]
        response=await self.client.post('/api/access/server-open',json={'ticket':ticket},headers=self.origin)
        self.assertEqual(response.status,200);status=await response.json();self.assertEqual(status['pc_id'],identity['pc_id']);self.assertTrue(status['plates_enabled']);self.assertFalse(status['signed_in'])
        ordinary,_,_=self.registry.connect(None,None,'Remote fixture','192.168.50.77')
        self.assertEqual(ordinary['approval'],'pending');self.service.admit_native_server(object(),ordinary);self.assertEqual(ordinary['approval'],'pending')
        pending,_,_=self.registry.connect(identity['pc'],None,'Server','127.0.0.1');self.assertEqual(pending['approval'],'pending')
        self.service.is_server=lambda request:False;self.service.admit_native_server(object(),pending);self.assertEqual(pending['approval'],'pending')

    async def test_tray_handoff_preserves_required_server_login_and_stable_pc(self):
        self.service.config['port']=9443
        link=await self.service.server_page();ticket=link.split('#server_open=')[1]
        identity=json.loads(self.registry.path.with_name('server_browser.json').read_text(encoding='utf-8'))
        count=len(self.registry.data['devices']);self.registry.data['server_require_login']=True
        response=await self.client.post('/api/access/server-open',json={'ticket':ticket},headers=self.origin)
        self.assertEqual(response.status,200);status=await response.json()
        self.assertEqual(status['pc_id'],identity['pc_id']);self.assertEqual(status['state'],'login_required');self.assertFalse(status['admin']);self.assertFalse(status['plates_enabled'])
        await self.service.server_page();self.assertEqual(len(self.registry.data['devices']),count)

    async def test_server_pc_feature_grant_and_station_identity_do_not_need_personal_login(self):
        self.grant(True,{'all':['view','recordings'],'cameras':{}})
        device=self.registry.subject(self.session)[0]
        self.registry.administer({'revision':self.registry.data['revision'],'action':'pc','id':device['id'],'name':'Server browser fixture','enabled':True,'require_login':False,'user_id':'','acl':device['acl'],'plates_enabled':True})
        before=await (await self.client.get('/api/access/self')).json()
        self.assertTrue(before['admin']);self.assertFalse(before['signed_in']);self.assertTrue(before['plates_enabled'])
        self.assertEqual(before['pc_name'],'Server browser fixture');self.assertEqual(before['pc_id'],device['id']);self.assertEqual(before['name'],'Server')
        self.assertEqual((await self.client.get('/api/plate-events')).status,200)
        polled=await (await self.client.post('/api/access/connect',json={'name':'PC senza nome'},headers=self.origin)).json()
        self.assertEqual(polled['pc_id'],device['id']);self.assertTrue(polled['plates_enabled']);self.assertFalse(polled['signed_in'])
        self.grant(False);self.assertFalse((await (await self.client.get('/api/access/self')).json())['plates_enabled'])

    async def test_enabled_desktop_pc_can_browse_without_personal_login(self):
        self.service.is_admin=lambda request:False
        desktop=self.registry.desktop_identity(self.session,self.pc_token,issue=True)
        self.client.session.headers['Cookie']=access.PC_COOKIE+'='+self.pc_token+'; '+access.SESSION_COOKIE+'='+self.token+'; '+access.DESKTOP_COOKIE+'='+desktop
        self.grant(True)
        status=await (await self.client.get('/api/access/self')).json()
        self.assertFalse(status['signed_in']);self.assertFalse(status['web_login_required']);self.assertTrue(status['plates_enabled'])
        response=await self.client.get('/api/plate-events',params=self.params);self.assertEqual(response.status,200)
        self.grant(False);self.assertEqual((await self.client.get('/api/plate-events',params=self.params)).status,403)

    async def test_camera_choices_only_include_active_recognition_channels_and_allowed_cameras(self):
        self.grant(True)
        data=await (await self.client.get('/api/plate-events',params=self.params)).json();self.assertEqual(data['cameras'],[])
        self.plates.config['cameras']={'cam-ip-test-1':{'enabled':True,'roi':[0,0,1,1]},'cam-ip-missing-1':{'enabled':True,'roi':[0,0,1,1]}}
        data=await (await self.client.get('/api/plate-events',params=self.params)).json();self.assertEqual([v['id'] for v in data['cameras']],['test'])
        self.plates.config['cameras']['cam-ip-test-1']['enabled']=False
        data=await (await self.client.get('/api/plate-events',params=self.params)).json();self.assertEqual(data['cameras'],[])
        self.plates.config['cameras']['cam-ip-test-1']['enabled']=True;self.grant(True,{'all':['view'],'cameras':{}})
        data=await (await self.client.get('/api/plate-events',params=self.params)).json();self.assertEqual(data['cameras'],[]);self.assertEqual(data['items'],[])

    async def test_default_history_loads_recent_and_previous_days_without_search(self):
        self.grant(True);now=datetime.now(timezone.utc)
        records=[]
        for i in range(105):
            instant=now-timedelta(minutes=1) if i==0 else now-timedelta(days=1,minutes=i)
            records.append((f'{i:032x}','test',instant.isoformat(timespec='seconds'),'AB123CD',.95,'[0,0,1,1]'))
        records.append(('f'*32,'test',(now-timedelta(days=8)).isoformat(timespec='seconds'),'CD456EF',.95,'[0,0,1,1]'))
        with self.plates.database() as db:
            db.execute('DELETE FROM plate_media');db.execute('DELETE FROM plates');db.executemany('INSERT INTO plates VALUES (?,?,?,?,?,?)',records)
        response=await self.client.get('/api/plate-events');self.assertEqual(response.status,200);first=await response.json()
        self.assertEqual(len(first['items']),100);self.assertEqual(first['next_offset'],100);self.assertEqual(first['items'][0]['id'],f'{0:032x}')
        response=await self.client.get('/api/plate-events?offset=100');last=await response.json();self.assertEqual(len(last['items']),5);self.assertIsNone(last['next_offset'])
        self.assertNotIn('f'*32,[v['id'] for v in first['items']+last['items']])
        filtered=await (await self.client.get('/api/plate-events',params=self.params)).json();self.assertEqual(len(filtered['items']),1)
        for query in ({'offset':'-1'},{'offset':'100001'},{'offset':'bad'},{'start':self.params['start']},{'start':self.params['start'],'end':(now+timedelta(days=3)).isoformat()}):
            self.assertEqual((await self.client.get('/api/plate-events',params=query)).status,400)

    async def test_replay_control_requires_server_origin_and_does_not_enable_scheduling(self):
        from unittest.mock import AsyncMock,patch
        self.plates.config['cameras']={'cam-ip-test-1':{'enabled':True,'roi':[0,0,1,1]}}
        with patch.object(self.plates.backfill,'execute',new=AsyncMock()):
            response=await self.client.post('/api/plate-backfill',json={'action':'start','days':7});self.assertEqual(response.status,403)
            response=await self.client.post('/api/plate-backfill',json={'action':'start','days':8},headers=self.origin);self.assertEqual(response.status,400)
            before=self.plates.archive.config['enabled']
            response=await self.client.post('/api/plate-backfill',json={'action':'start','days':7},headers=self.origin);self.assertEqual(response.status,200);self.assertEqual((await response.json())['phase'],'queued')
            self.assertEqual(self.plates.archive.config['enabled'],before)
            response=await self.client.post('/api/plate-backfill',json={'action':'cancel'},headers=self.origin);self.assertEqual(response.status,200);self.assertEqual((await response.json())['phase'],'cancelled')
