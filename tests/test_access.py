# Copyright (C) 2026 LocalCamHub contributors; SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Identita', autorizzazioni e revoca: nessuna connessione a telecamere reali."""
import asyncio
from copy import deepcopy
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from aiohttp.test_utils import TestClient,TestServer
from localcamhub_app.server import access_registry as access
from localcamhub_app.server import access_routes
from localcamhub_app.server import video_server as video
from localcamhub_app.cameras import sd_recordings as sd

ACL={'all':[], 'cameras':{'ip:test':['view','recordings','ptz','configure']}}
ROW={'label':'Telecamera prova','host':'192.168.1.55','username':'fixture','password':'fixture-only','enabled':True,'paths':'/ch1/main','mode':'direct','port':554,'model':'','note':''}

class Registry(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.path=Path(self.temp.name)/'registry.json';self.now=[1000.0];self.registry=access.Registry(self.path,clock=lambda:self.now[0]);self.session,self.pc,self.cookie=self.registry.connect(None,None,'Postazione prova','192.168.1.77')
    def tearDown(self):self.temp.cleanup()
    def change(self,**body):self.registry.administer({'revision':self.registry.data['revision'],**body})
    def test_opaque_identity_and_same_name_or_ip_do_not_impersonate(self):
        second,pc,cookie=self.registry.connect(None,None,'Postazione prova','192.168.1.77')
        self.assertNotEqual(second['pc_id'],self.session['pc_id']);self.assertNotEqual(pc,self.pc)
        self.assertNotEqual(self.registry.subject(second)[0]['stream'],self.registry.subject(self.session)[0]['stream'])
        self.assertIsNone(self.registry.device(self.session['pc_id']));self.assertNotIn(self.pc,self.path.read_text());self.assertNotIn(self.cookie,self.path.read_text())
    def test_automatic_defaults_preserve_visibility_events_motion_but_not_config(self):
        self.assertEqual(self.registry.state(self.session),'allowed')
        for right in ('view','recordings','ptz'):self.assertTrue(self.registry.permits(self.session,'ip:test',right))
        self.assertFalse(self.registry.permits(self.session,'ip:test','configure'))
    def test_manual_approval_and_idle_require_new_acceptance(self):
        self.change(action='settings',mode='manual',require_login=False,acl=ACL)
        session,_,token=self.registry.connect(None,None,'Altro PC','192.168.1.78')
        self.assertEqual(self.registry.state(session),'pending');self.assertFalse(self.registry.permits(session,'ip:test','view'))
        self.change(action='session',id=session['id'],decision='approved');self.assertTrue(self.registry.permits(session,'ip:test','configure'))
        self.now[0]+=121;self.assertEqual(self.registry.state(session),'expired');self.assertFalse(self.registry.permits(session,'ip:test','view'))
    def test_user_and_pc_intersect_and_denial_wins(self):
        self.change(action='user',name='Profilo prova',login='testprofile',enabled=True,password='',acl=ACL)
        user=next(iter(self.registry.data['users']));device=self.registry.subject(self.session)[0]
        self.change(action='pc',id=device['id'],name=device['name'],enabled=True,require_login=False,user_id=user,acl={'all':['view'],'cameras':{}})
        self.assertTrue(self.registry.permits(self.session,'ip:test','view'));self.assertFalse(self.registry.permits(self.session,'ip:test','recordings'));self.assertFalse(self.registry.permits(self.session,'ip:other','view'))
        self.change(action='pc',id=device['id'],name=device['name'],enabled=False,require_login=False,user_id=user,acl=None)
        self.assertEqual(self.registry.state(self.session),'blocked')
    def test_login_rotation_and_required_password(self):
        self.change(action='user',name='Profilo prova',login='testprofile',enabled=True,password='Fixture-password1!',acl=ACL)
        self.change(action='settings',mode='automatic',require_login=True,acl=access.DEFAULT_ACL)
        self.assertEqual(self.registry.state(self.session),'login_required')
        token,session=self.registry.login(self.session,'TESTPROFILE','Fixture-password1!','192.168.1.77')
        self.assertIsNone(self.registry.session(self.cookie));self.assertTrue(self.registry.permits(session,'ip:test','configure'))
        self.assertNotEqual(token,self.cookie);token,new=self.registry.logout(session);self.assertEqual(self.registry.state(new),'login_required')
        public=json.dumps(self.registry.snapshot());self.assertNotIn('password_hash',public);self.assertNotIn('key_hash',public);self.assertNotIn('Fixture-password1!',self.path.read_text())
    def test_password_reset_revokes_existing_login_and_cookie_rotation_changes_revision(self):
        self.change(action='user',name='Profilo prova',login='testprofile',enabled=True,password='Fixture-password1!',acl=ACL)
        token,session=self.registry.login(self.session,'testprofile','Fixture-password1!','192.168.1.77')
        first=self.registry.own_status(session)['revision']
        next_token,next_session=self.registry.logout(session)
        self.assertNotEqual(first,self.registry.own_status(next_session)['revision'])
        token,session=self.registry.login(next_session,'testprofile','Fixture-password1!','192.168.1.77')
        user=next(iter(self.registry.data['users']))
        self.change(action='user',id=user,name='Profilo prova',login='testprofile',enabled=True,password='Different-Fixture-password1!2!',acl=ACL)
        self.assertEqual(self.registry.state(session),'login_required')
        self.assertFalse(self.registry.permits(session,'ip:test','view'))
    def test_login_rate_limit_and_disabled_user(self):
        self.change(action='user',name='Profilo prova',login='testprofile',enabled=False,password='Fixture-password1!',acl=ACL)
        for _ in range(5):
            with self.assertRaises(access.AccessError):self.registry.login(self.session,'testprofile','Fixture-password1!','192.168.1.77')
        with self.assertRaisesRegex(access.AccessError,'Troppi'):self.registry.login(self.session,'testprofile','Fixture-password1!','192.168.1.77')
    def test_atomic_protected_save_and_failure_does_not_apply(self):
        writes=[]
        def protect(path):writes.append(path.read_bytes());raise OSError('fixture')
        self.registry.protect=protect;old=deepcopy(self.registry.data)
        with self.assertRaises(OSError):self.change(action='settings',mode='manual',require_login=False,acl=ACL)
        self.assertEqual(writes,[b'']);self.assertEqual(self.registry.data,old);self.assertEqual(list(self.path.parent.glob('*.tmp')),[])
    def test_corrupt_file_fails_closed_and_restart_forgets_approvals(self):
        restored=access.Registry(self.path);self.assertIsNotNone(restored.device(self.pc));self.assertIsNone(restored.session(self.cookie))
        self.path.write_text('{broken');broken=access.Registry(self.path);self.assertEqual(broken.state(None),'unavailable')
        with self.assertRaises(access.AccessError):broken.connect(None,None,'PC prova','127.0.0.1')
    def test_acl_validation_and_stale_revision(self):
        for value in ({'all':['configure'],'cameras':{}},{'all':[],'cameras':{'../test':['view']}},{'all':['unknown'],'cameras':{}},{'all':['view','view'],'cameras':{}}):
            with self.assertRaises(access.AccessError):access.acl(value)
        with self.assertRaises(access.AccessError):self.registry.administer({'action':'settings','revision':-1})

class Response:
    def __init__(self,status=200,data=None,headers=None,body=b''):self.status=status;self.data=data;self.headers=headers or {};self.body=body
    async def __aenter__(self):return self
    async def __aexit__(self,*args):pass
    async def json(self):return self.data
    async def read(self):return self.body
class Backend:
    def __init__(self):self.calls=[];self.items=[{'name':'cam-colleague','ready':True}];self.after=None;self.counter=0
    async def __aenter__(self):return self
    async def __aexit__(self,*args):pass
    def get(self,url):return Response(data={'items':self.items})
    def post(self,*args,**kwargs):return Response()
    def delete(self,*args,**kwargs):return Response()
    def request(self,method,url,**kwargs):
        self.calls.append((method,url,kwargs));self.counter+=1
        if method=='DELETE':return Response(204)
        if self.after:self.after()
        return Response(201,headers={'Location':url+'/session'+str(self.counter),'ETag':'fixture-etag'},body=b'v=0\r\nm=video 9 RTP/AVP 96\r\n')

class Gateway(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp=tempfile.TemporaryDirectory();base=Path(self.temp.name);self.backend=Backend()
        self.patches=[patch.object(video.aiohttp,'ClientSession',return_value=self.backend),patch.object(video.ip_cameras,'load',return_value={'test':ROW}),patch.object(access_routes.Service,'is_admin',lambda obj,req:req.headers.get('X-Fixture-Admin')=='yes')]
        for p in self.patches:p.start()
        self.app=video.make_app({'width':640,'height':480,'fps':10,'bitrate':450000},base);self.client=TestClient(TestServer(self.app));await self.client.start_server();self.service=self.app['access_service'];self.registry=self.service.registry;self.registry.data['web_require_login']=False
        self.origin={'Origin':'https://'+self.client.make_url('/').authority};await self.connect();self.app['camera_applied']['cam-ip-test-1']={};self.backend.calls.clear()
    async def asyncTearDown(self):
        await self.client.close()
        for p in self.patches:p.stop()
        self.temp.cleanup()
    async def connect(self):
        r=await self.client.post('/api/access/connect',json={'name':'Postazione prova'},headers=self.origin);self.assertEqual(r.status,200)
        self.cookies={key:m.value for key,m in r.cookies.items()} if r.cookies else self.cookies
        self.client.session.cookie_jar.clear();return r
    def headers(self,admin=False):return {**self.origin,**({'X-Fixture-Admin':'yes'} if admin else {'Cookie':'; '.join(k+'='+v for k,v in self.cookies.items())})}
    def change(self,**body):self.registry.administer({'revision':self.registry.data['revision'],**body})
    def pc_acl(self,value):
        d=next(iter(self.registry.data['devices'].values()));self.change(action='pc',id=d['id'],name=d['name'],enabled=True,require_login=False,user_id='',acl=value)
    async def offer(self,name='cam-ip-test-1',mode='whep'):
        return await self.client.post('/rtc/'+name+'/'+mode,data=b'm=video 9 RTP/AVP 96\r\n',headers={**self.headers(),'Content-Type':'application/sdp'})
    async def wait_job(self,path,ident,headers=None):
        for _ in range(50):
            r=await self.client.get(path+ident,headers=headers or self.headers());self.assertEqual(r.status,200);job=await r.json()
            if job['state'] not in ('queued','running'):return job
            await asyncio.sleep(.02)
        self.fail('job timeout')
    async def test_cookie_flags_and_administration_cannot_be_spoofed(self):
        self.cookies={};r=await self.connect()
        for cookie in r.cookies.values():self.assertTrue(cookie['secure']);self.assertTrue(cookie['httponly']);self.assertEqual(cookie['samesite'],'Strict');self.assertEqual(cookie['path'],'/')
        self.assertEqual((await self.client.get('/api/access/manage',headers={**self.headers(),'X-Forwarded-For':'127.0.0.1'})).status,403)
        r=await self.client.get('/api/access/manage',headers=self.headers(True));self.assertEqual(r.status,200);self.assertNotIn('key_hash',await r.text())
    async def test_missing_registration_or_manual_pending_denied_before_engine(self):
        self.assertEqual((await self.client.get('/api/streams')).status,403)
        self.assertEqual((await self.client.post('/api/access/connect',json={'name':'x'})).status,403)
        self.change(action='settings',mode='manual',require_login=False,acl=ACL);self.cookies={};await self.connect()
        self.assertEqual((await self.offer()).status,403);self.assertEqual(self.backend.calls,[])
    async def test_filtered_catalog_and_unauthorized_rtc_controls_events(self):
        self.pc_acl({'all':[],'cameras':{}})
        r=await self.client.get('/api/streams',headers=self.headers());self.assertEqual((await r.json())['items'],[])
        with patch.object(sd,'_worker') as worker:
            self.assertEqual((await self.offer()).status,403)
            self.assertEqual((await self.client.post('/api/ip-control/test',json={'action':'read','lens':1},headers=self.headers())).status,403)
            self.assertEqual((await self.client.get('/api/ip-events/test?start=2026-10-01T00:00:00Z&end=2026-10-02T00:00:00Z',headers=self.headers())).status,403)
            worker.assert_not_called()
        self.assertEqual(self.backend.calls,[])
    async def test_active_reader_revoked_and_other_owner_cannot_delete(self):
        r=await self.offer();self.assertEqual(r.status,201);location=r.headers['Location']
        self.assertEqual((await self.client.delete(location)).status,403)
        self.pc_acl({'all':[],'cameras':{}});await self.service.reconcile()
        deleted=[call for call in self.backend.calls if call[0]=='DELETE'];self.assertEqual(len(deleted),1);self.assertEqual(deleted[0][2]['headers'],{'If-Match':'fixture-etag'});self.assertEqual(self.service.resources,{})
    async def test_revocation_during_handshake_does_not_return_live_session(self):
        self.backend.after=lambda:self.pc_acl({'all':[],'cameras':{}})
        self.assertEqual((await self.offer()).status,403);self.assertTrue(any(c[0]=='DELETE' for c in self.backend.calls));self.assertEqual(self.service.resources,{})
    async def test_publisher_bound_to_device_and_revoked_on_disconnect(self):
        d=next(iter(self.registry.data['devices'].values()));self.assertEqual((await self.offer('cam-colleague','whip')).status,403)
        self.assertEqual((await self.offer(d['stream'],'whip')).status,201)
        session=next(iter(self.registry.sessions.values()));self.change(action='session',id=session['id'],decision='disconnected');await self.service.reconcile();self.assertEqual(self.service.resources,{})
        self.assertEqual((await self.offer(d['stream'],'whip')).status,403)
    async def test_delegated_config_and_separate_motion_rights_and_job_owner(self):
        self.pc_acl({'all':[],'cameras':{'ip:test':['view','configure']}})
        with patch.object(sd,'_worker',return_value={'verified':True}) as worker:
            r=await self.client.post('/api/ip-control/test',json={'action':'save','lens':1},headers=self.headers());self.assertEqual(r.status,202);job=await r.json();done=await self.wait_job('/api/ip-control-jobs/',job['id']);self.assertEqual(done['state'],'ready');worker.assert_called_once()
            self.assertEqual((await self.client.get('/api/ip-control-jobs/'+job['id'])).status,403)
            self.assertEqual((await self.client.post('/api/ip-control/test',json={'action':'ptz','lens':1},headers=self.headers())).status,403)
            self.pc_acl({'all':[],'cameras':{'ip:test':['view','ptz']}})
            self.assertEqual((await self.client.get('/api/ip-control-jobs/'+job['id'],headers=self.headers())).status,403)
    async def test_event_search_job_and_files_are_session_scoped_and_rechecked(self):
        event={'id':'fixture','start':'2026-10-01T10:00:00Z','end':'2026-10-01T10:00:10Z','token':'lens_1'}
        class Device:
            def __init__(self,row):pass
            def discover(self):return self
            def list_events(self,*args):return [event]
        self.pc_acl(ACL)
        with patch.object(sd,'Device',Device):
            r=await self.client.get('/api/ip-events/test?start=2026-10-01T00:00:00Z&end=2026-10-02T00:00:00Z',headers=self.headers());self.assertEqual(r.status,202);job=await r.json();done=await self.wait_job('/api/ip-event-jobs/',job['id']);ident=done['result']['items'][0]['id']
            self.assertEqual((await self.client.get('/api/ip-event-jobs/'+job['id'])).status,403)
            def download(row,event,path,*args,**kwargs):path.write_bytes(b'fixture-video')
            with patch.object(sd,'download',side_effect=download):
                r=await self.client.post('/api/ip-event-media',json={'id':ident},headers=self.headers());self.assertEqual(r.status,202);job=await r.json();done=await self.wait_job('/api/ip-event-jobs/',job['id']);url=done['result']['url'];self.assertEqual((await self.client.get(url,headers=self.headers())).status,200);self.assertEqual((await self.client.get(url)).status,403)
            self.pc_acl({'all':[],'cameras':{'ip:test':['view']}});self.assertEqual((await self.client.get(url,headers=self.headers())).status,403);self.assertEqual((await self.client.get('/api/ip-event-jobs/'+job['id'],headers=self.headers())).status,403)

if __name__=='__main__':unittest.main()
