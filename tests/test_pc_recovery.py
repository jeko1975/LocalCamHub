# Copyright (C) 2026 LocalCamHub contributors; SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Cookie persistenti e recupero esplicito di identita PC: solo dati temporanei."""
from copy import deepcopy
import json
from pathlib import Path
import tempfile
import sys
import unittest
from unittest.mock import patch
import test_remote_admin as fixtures
from access_routes import access
if not (Path(__file__).resolve().parents[1]/'client_auth.py').is_file():sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
import client_auth

class Recovery(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.path=Path(self.temp.name)/'registry.json';self.r=access.Registry(self.path)
        self.old_session,self.old_cookie,_=self.r.connect(None,None,'Nome originario','192.168.1.5')
        self.old_id=self.old_session['pc_id']
        self.change(action='profile',kind='view',name='Vista originale',value={'tab':'all','layout':'compact','selected':[self.r.data['devices'][self.old_id]['stream']],'featured':[]})
        view=next(iter(self.r.data['profiles']))
        self.change(action='pc',id=self.old_id,name='Reparto storico',enabled=True,require_login=False,user_id='',acl={'all':[],'cameras':{'ip:test':['view']}},meet_self_only=True,plates_enabled=False,view_profile_id=view)
        session,self.new_cookie,_=self.r.connect(None,None,'Nome originario','192.168.1.5');self.new_id=session['pc_id']
        self.change(action='pc',id=self.new_id,name='Nome originario',enabled=True,require_login=False,user_id='',acl=None,plates_enabled=True)
        self.before=deepcopy(self.r.data);self.plan={'version':1,'id':'a'*32,'merges':[{'keep':self.old_id,'duplicate':self.new_id}]};self.pending=self.path.with_suffix('.recovery.json')
    def tearDown(self):self.temp.cleanup()
    def change(self,**body):self.r.administer({'revision':self.r.data['revision'],**body})
    def queue(self):self.pending.write_text(json.dumps(self.plan))
    def test_recovery_keeps_original_name_permissions_view_and_both_cookie_identities(self):
        self.queue();protected=[]
        restored=access.Registry(self.path,lambda p:protected.append((p.name,p.read_bytes())))
        self.assertFalse(restored.fault);self.assertEqual(len(restored.data['devices']),1)
        canonical=restored.data['devices'][self.old_id]
        for key,value in self.before['devices'][self.old_id].items():
            if key not in ('last_seen','last_ip'):self.assertEqual(canonical[key],value,key)
        self.assertEqual(restored.data['profiles'],self.before['profiles'])
        for cookie in (self.old_cookie,self.new_cookie):
            self.assertEqual(restored.device(cookie)['id'],self.old_id)
            session,new,token=restored.connect(cookie,None,'Nome Windows diverso','192.168.1.9')
            self.assertIsNone(new);self.assertEqual(session['pc_id'],self.old_id)
            self.assertFalse(restored.plates_enabled(session));self.assertFalse(restored.permits(session,'ip:test','recordings'))
        self.assertNotIn('key_aliases',restored.snapshot()['devices'][0]);self.assertNotIn('key_hash',restored.snapshot()['devices'][0])
        backups=list(self.path.parent.glob('*.before-pc-recovery-*.json'));self.assertEqual(len(backups),1)
        self.assertEqual(json.loads(backups[0].read_text()),self.before)
        self.assertIn((backups[0].name,b''),protected);self.assertFalse(self.pending.exists())
        self.assertNotIn(self.old_cookie,self.path.read_text());self.assertNotIn(self.new_cookie,backups[0].read_text())
    def test_recovery_is_idempotent_after_a_restart_or_an_unarchived_plan(self):
        self.queue();first=access.Registry(self.path);self.assertFalse(first.fault);before=deepcopy(first.data)
        self.queue();again=access.Registry(self.path);self.assertFalse(again.fault);self.assertEqual(again.data,before)
        self.assertEqual(len(list(self.path.parent.glob('*.before-pc-recovery-*.json'))),1)
    def test_invalid_later_pair_cannot_apply_a_partial_recovery(self):
        self.plan['merges'].append({'keep':self.old_id,'duplicate':'0'*24});self.queue();raw=self.path.read_bytes()
        restored=access.Registry(self.path);self.assertTrue(restored.fault);self.assertEqual(self.path.read_bytes(),raw)
        self.assertEqual(list(self.path.parent.glob('*.before-pc-recovery-*.json')),[])
    def test_recovery_refuses_to_drop_a_channel_referenced_by_a_view(self):
        self.change(action='profile',kind='view',name='Vista nuova',value={'tab':'all','layout':'compact','selected':[self.r.data['devices'][self.new_id]['stream']],'featured':[]})
        self.queue();raw=self.path.read_bytes();self.assertTrue(access.Registry(self.path).fault);self.assertEqual(self.path.read_bytes(),raw)
    def test_alias_hashes_cannot_overlap_another_registered_station(self):
        bad=deepcopy(self.before);bad['devices'][self.old_id]['key_aliases']=[bad['devices'][self.new_id]['key_hash']]
        self.path.write_text(json.dumps(bad));self.assertTrue(access.Registry(self.path).fault)

class NativeCookie(unittest.TestCase):
    def test_enrollment_keeps_the_station_cookie_persistent_but_the_session_temporary(self):
        class Driver:
            def __init__(self):self.saved=[]
            def get_cookies(self):return []
            def add_cookie(self,item):self.saved.append(item)
        driver=Driver();response={'pc':'p'*43,'session':'s'*43,'cookies':{'pc':client_auth.PC_COOKIE,'session':client_auth.SESSION_COOKIE},'status':{'state':'allowed'}}
        with patch.object(client_auth,'request',return_value=json.dumps(response).encode()),patch.object(client_auth.time,'time',return_value=1000):client_auth.enroll(driver,'https://fixture',Path('fixture'),'PC prova')
        self.assertEqual(driver.saved[0]['expiry'],1000+365*24*3600);self.assertNotIn('expiry',driver.saved[1])
        self.assertTrue(all(c['secure'] and c['httpOnly'] and c['sameSite']=='Strict' for c in driver.saved))
        response['session']='invalid';driver.saved=[]
        with patch.object(client_auth,'request',return_value=json.dumps(response).encode()):
            with self.assertRaises(ValueError):client_auth.enroll(driver,'https://fixture',Path('fixture'),'PC prova')
        self.assertEqual(driver.saved,[])

class BrowserCookie(unittest.IsolatedAsyncioTestCase):
    asyncSetUp=fixtures.Routes.asyncSetUp
    asyncTearDown=fixtures.Routes.asyncTearDown
    connect=fixtures.Routes.connect
    headers=fixtures.Routes.headers
    async def test_existing_station_cookie_is_reissued_with_expiry_on_every_heartbeat(self):
        original=self.cookies[access.PC_COOKIE]
        for _ in range(2):
            response=await self.client.post('/api/access/connect',json={'name':'Nome Windows cambiato'},headers=self.headers())
            self.assertEqual(response.status,200);cookie=response.cookies[access.PC_COOKIE]
            self.assertEqual(cookie.value,original);self.assertEqual(cookie['max-age'],str(365*24*3600))
            self.assertTrue(cookie['secure']);self.assertTrue(cookie['httponly']);self.assertEqual(cookie['samesite'],'Strict')
        self.assertEqual(len(self.registry.data['devices']),1)

if __name__=='__main__':unittest.main()
