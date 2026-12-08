# Copyright (C) 2026 LocalCamHub contributors; SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Regressioni parametri nativi, arresto PTZ, confinamento e autorizzazioni API."""
import asyncio
import ctypes as C
import hashlib
from pathlib import Path
import struct
import threading
import unittest
from unittest.mock import patch
from xml.etree import ElementTree as ET
from aiohttp import web
from aiohttp.test_utils import TestClient,TestServer
from localcamhub_app.cameras import camera_control as control
from localcamhub_app.cameras.camera_onvif import Onvif
from localcamhub_app.server import camera_routes
from localcamhub_app.cameras import sd_recordings as sd

ROW={'host':'192.168.50.55','username':'test-user','password':'test-only','enabled':True}

class Parameters(unittest.TestCase):
    def state(self,key='speaker'):
        raw=bytearray(control.GROUPS[key][2]);struct.pack_into('<I',raw,0,len(raw))
        if key=='speaker':raw[4]=50;raw[-1]=123
        fields,constraints=control.schema(key,bytes(raw),ET.Element('native'))
        return {'key':key,'title':'test','fields':fields,'constraints':constraints,'revision':hashlib.sha256(raw).hexdigest(),'_raw':bytes(raw)}
    def test_partial_write_preserves_reserved_bytes_and_is_reread(self):
        current=self.state();saved=[]
        class SDK:
            def NET_DVR_SetDVRConfig(self,uid,command,channel,buffer,size):saved.append(C.string_at(buffer,size));return 1
        def state(*args):
            if saved:
                actual=dict(current);actual['_raw']=saved[-1];actual['fields']=[dict(current['fields'][0],value=saved[-1][4])];return actual
            return current
        with patch.object(control,'group_state',side_effect=state):result=control.save_group(SDK(),1,2,'speaker',current['revision'],{'volume':65})
        expected=bytearray(current['_raw']);expected[4]=65
        self.assertEqual(saved,[bytes(expected)]);self.assertTrue(result['verified']);self.assertNotIn('_raw',result['group']);self.assertNotIn('_offset',result['group']['fields'][0])
    def test_conflict_bad_value_and_unknown_key_never_write(self):
        current=self.state()
        from unittest.mock import Mock
        for revision,changes,error in [('stale',{'volume':60},sd.RecordingError),(current['revision'],{'password':'no'},ValueError),(current['revision'],{'volume':True},ValueError),(current['revision'],{'volume':101},ValueError),(current['revision'],{'volume':60,'bad':1},ValueError)]:
            lib=Mock()
            with self.subTest(changes=changes),patch.object(control,'group_state',return_value=current),self.assertRaises(error):control.save_group(lib,1,1,'speaker',revision,changes)
            lib.NET_DVR_SetDVRConfig.assert_not_called()
    def test_device_ignored_value_is_not_reported_verified(self):
        from unittest.mock import Mock
        current=self.state();lib=Mock();lib.NET_DVR_SetDVRConfig.return_value=1
        with patch.object(control,'group_state',return_value=current):result=control.save_group(lib,1,1,'speaker',current['revision'],{'volume':70})
        self.assertFalse(result['verified']);self.assertEqual(result['group']['fields'][0]['value'],50)
    def test_supported_image_fields_come_from_camera_capabilities(self):
        caps=ET.fromstring('<CAMERAPARA><BrightnessLevel><Min>10</Min><Max>80</Max></BrightnessLevel><Mirror><Range>0,3</Range></Mirror></CAMERAPARA>')
        fields,_=control.schema('image',bytes(152),caps);by_key={f['key']:f for f in fields}
        self.assertEqual(set(by_key),{'brightness','mirror'});self.assertEqual(by_key['brightness']['min'],10);self.assertEqual([o['value'] for o in by_key['mirror']['options']],[0,3])
        self.assertEqual(control.schema('motion',bytes(7752),caps)[0],[])
    def test_binary_layout_osd_motion_and_recording_offsets(self):
        raw=bytearray(7752);struct.pack_into('<I',raw,7676,1);raw[7684]=8;raw[6912]=4
        caps=ET.fromstring('<VideoPicAbility><OSD/><MotionDetection><sensitivityLevel min="0" max="5"/></MotionDetection></VideoPicAbility>')
        fields,_=control.schema('osd',raw,caps);values={f['key']:f['value'] for f in fields};self.assertEqual(values['show_date'],1);self.assertEqual(values['date_format'],8)
        fields,_=control.schema('motion',raw,caps);self.assertEqual(next(f['value'] for f in fields if f['key']=='sensitivity'),4)
        record=self.state('recording');self.assertEqual(len(record['_raw']),508)
        self.assertEqual(next(f['_offset'] for f in record['fields'] if f['key']=='post'),484)
    def test_motion_grid_and_schedule_validate_without_touching_padding(self):
        raw=bytearray([7]*7752);field={'_offset':768,'_format':'grid','rows':2,'columns':2};control.encode(raw,field,[[True,False],[False,True]])
        self.assertEqual(raw[768:771],bytes([1,0,7]));self.assertEqual(raw[864:867],bytes([0,1,7]))
        field={'_offset':7016,'_format':'schedule'};valid=[['00:00-00:00']*8 for _ in range(7)];valid[0][0]='09:00-17:00';control.encode(raw,field,valid)
        self.assertEqual(raw[7016:7020],bytes([9,0,17,0]));valid[0][1]='16:00-18:00'
        with self.assertRaises(ValueError):control.encode(raw,field,valid)
        valid[0][1]='24:00-24:01'
        with self.assertRaises(ValueError):control.encode(raw,field,valid)
    def test_recording_schedule_keeps_an_existing_unlisted_code_but_never_introduces_one(self):
        # Il percorso nativo mostra l'alias di filo 9 (tipo 6, intelligente): la fascia deve restare salvabile.
        record=self.state('recording');field=next(f for f in record['fields'] if f['key']=='schedule')
        raw=bytearray(record['_raw']);raw[36:41]=bytes((8,0,12,0,9))
        current=control.decode(raw,field);self.assertEqual(current[0][0],'08:00-12:00/9')
        edited=[list(day) for day in current];edited[0][1]='13:00-14:00/1'
        control.encode(raw,field,edited);self.assertEqual(raw[36:41],bytes((8,0,12,0,9)));self.assertEqual(raw[44:49],bytes((13,0,14,0,1)))
        for value in ('13:00-14:00/9','13:00-14:00/5','13:00-14:00/09x','13:00-14:00/٩'):
            other=[list(day) for day in current];other[0][1]=value
            with self.subTest(value=value),self.assertRaisesRegex(ValueError,'HH:MM-HH:MM/tipo'):control.encode(bytearray(raw),field,other)
        moved=[list(day) for day in current];moved[0][0]='08:00-12:00/6';control.encode(raw,field,moved);self.assertEqual(raw[40],6)
    def test_bitrate_and_stream_flag_roundtrip(self):
        field={'_offset':0,'_format':'bitrate','min':32,'max':4096};raw=bytearray(4)
        for bitrate in (2048,1234):control.encode(raw,field,bitrate);self.assertEqual(control.decode(raw,field),bitrate)
        raw=bytearray([128]);field={'_offset':0,'_format':'B','_mask':1,'options':[{'value':0},{'value':1}]};control.encode(raw,field,1);self.assertEqual(raw[0],129)

class NativeDefault(unittest.TestCase):
    """Via predefinita (NATIVE_DEFAULT_GROUPS = tutti i gruppi dal 2026-11-30): telecamera finta in
    loopback e SDK finto, nessuna DLL. L'SDK si raggiunge solo con _native_settings=False."""
    NATIVE=set(control.GROUPS)
    CHANGES={'image':('brightness',51),'osd':('date_x',600),'motion':('sensitivity',60),'encoding':('main_bitrate',4096),'speaker':('volume',65),'recording':('pre',5)}
    def setUp(self):
        from native_control_test_support import ROW as row,FakeCamera,FakeSDK,public
        from localcamhub_app.cameras.hikvision import camera_native_settings as settings
        self.row=row;self.FakeCamera=FakeCamera;self.FakeSDK=FakeSDK;self.public=public
        self.native_gets={group:values[0] for group,values in settings.GROUPS.items()}
    @staticmethod
    def sdk_commands(fake):return {command for command,_ in fake.reads}
    def native_groups(self,camera):return {group for group,command in self.native_gets.items() if command in camera.commands()}
    def read(self,lens=1,group=None,**options):
        result=control.run(dict(self.row),{'action':'read','lens':lens},**options)
        return result if group is None else next(g['revision'] for g in result['groups'] if g['key']==group)

    def test_constant_and_path_choice(self):
        self.assertIsInstance(control.NATIVE_DEFAULT_GROUPS,frozenset);self.assertEqual(control.NATIVE_DEFAULT_GROUPS,frozenset(self.NATIVE))
        for lens in range(1,5):
            for key in control.GROUPS:
                with self.subTest(key=key,lens=lens):
                    self.assertEqual(control.settings_path(key,lens),'native')
                    self.assertEqual(control.settings_path(key,lens,True),'native');self.assertEqual(control.settings_path(key,lens,False),'sdk')
        for value in (1,0,'native'):
            with self.subTest(value=value),self.assertRaisesRegex(ValueError,'Selezione impostazioni non valida'):self.read(_native_settings=value)

    def test_default_read_is_native_only_and_matches_the_sdk_view(self):
        for model,lens in (('C6N',1),('H8c',1),('C90',1),('C90',2)):
            fake=self.FakeSDK(model=model)
            with self.FakeCamera(model=model) as camera,fake.installed():result=self.read(lens)
            with self.FakeSDK(model=model).installed():only_sdk=self.read(lens,_native_settings=False)
            with self.FakeCamera(model=model):only_native=self.read(lens,_native_settings=True)
            with self.subTest(model=model,lens=lens):
                self.assertEqual(self.public(result),self.public(only_sdk))
                self.assertEqual([g['revision'] for g in result['groups']],[g['revision'] for g in only_native['groups']])
                # Una sola sessione, nativa; l'SDK non viene aperto.
                self.assertEqual((camera.logins,camera.logouts,fake.logins,fake.reads),(1,1,0,[]))
                self.assertEqual(self.native_groups(camera),set(self.native_gets))
                if model=='C90':
                    # GET1004 non risponde: "non disponibile" dalla via nativa, come l'SDK.
                    self.assertEqual(result['unavailable'],['Registrazione sulla microSD'])

    def test_default_save_is_native_for_every_group_with_a_coherent_revision(self):
        for group,(key,value) in self.CHANGES.items():
            fake=self.FakeSDK(model='C6N')
            with self.subTest(group=group),self.FakeCamera(model='C6N') as camera,fake.installed():
                revision=self.read(group=group);before=camera.logins
                saved=control.run(dict(self.row),{'action':'save','lens':1,'group':group,'revision':revision,'changes':{key:value}})
                self.assertTrue(saved['verified']);self.assertEqual(next(f['value'] for f in saved['group']['fields'] if f['key']==key),value)
                self.assertEqual((len(camera.sets),fake.logins,fake.saved),(1,0,[]));self.assertEqual(camera.logins,before+1)

    def test_image_on_every_lens_is_native_for_read_and_save(self):
        fake=self.FakeSDK(model='C90')
        with self.FakeCamera(model='C90') as camera,fake.installed():
            for lens in (2,1):
                sets=len(camera.sets)
                result=control.run(dict(self.row),{'action':'save','lens':lens,'group':'image','revision':self.read(lens,'image'),'changes':{'brightness':52+lens}})
                with self.subTest(lens=lens):
                    self.assertTrue(result['verified']);self.assertEqual(len(camera.sets)-sets,1)
        self.assertEqual((fake.logins,fake.writes),(0,[]))

    def test_c90_recording_is_unavailable_natively_and_never_asked_to_the_sdk(self):
        fake=self.FakeSDK(model='C90')
        with self.FakeCamera(model='C90') as camera,fake.installed():
            with self.assertRaisesRegex(sd.RecordingError,'non esposte'):
                control.run(dict(self.row),{'action':'save','lens':1,'group':'recording','revision':'x','changes':{'pre':5}})
        self.assertEqual((fake.logins,fake.reads,fake.writes,camera.sets),(0,[],[],[]));self.assertEqual(camera.logouts,1)

    def test_revision_from_the_other_path_is_refused_without_any_write(self):
        for group in ('speaker','osd'):
            key,value=self.CHANGES[group];fake=self.FakeSDK(model='C6N')
            with self.subTest(group=group),self.FakeCamera(model='C6N') as camera,fake.installed():
                other=self.read(group=group,_native_settings=False);mine=self.read(group=group)
                self.assertNotEqual(other,mine)
                with self.assertRaisesRegex(sd.RecordingError,'cambiate da un altro accesso'):
                    control.run(dict(self.row),{'action':'save','lens':1,'group':group,'revision':other,'changes':{key:value}})
                self.assertEqual((camera.sets,fake.saved),([],[]))

    def test_no_silent_fallback_between_paths(self):
        from localcamhub_app.cameras.hikvision import camera_native_errors as errors
        # Sessione nativa rifiutata: l'errore arriva all'interfaccia e l'SDK non viene aperto.
        fake=self.FakeSDK(model='C6N')
        with self.FakeCamera(model='C6N',password='another-synthetic') as camera,fake.installed():
            for request in ({'action':'read','lens':1},{'action':'save','lens':1,'group':'speaker','revision':'x','changes':{'volume':60}},
                            {'action':'save','lens':1,'group':'osd','revision':'x','changes':{'date_x':600}}):
                with self.subTest(action=request['action'],group=request.get('group')),self.assertRaises(sd.RecordingError):control.run(dict(self.row),request)
        self.assertEqual((fake.logins,fake.reads,camera.sets),(0,[],[]))
        # Scrittura nativa incerta: un solo SET, testo fisso dell'SDK, nessuna ripetizione su una via o sull'altra.
        for group,(key,value) in (('speaker',('volume',60)),('osd',('date_x',600))):
            fake=self.FakeSDK(model='C6N')
            with self.subTest(uncertain=group),self.FakeCamera(model='C6N',set_script=[{'ack':'close','store':False}]) as camera,fake.installed():
                revision=self.read(group=group)
                with self.assertRaisesRegex(sd.RecordingError,errors.MESSAGES[errors.SAVE]):
                    control.run(dict(self.row),{'action':'save','lens':1,'group':group,'revision':revision,'changes':{key:value}})
            self.assertEqual(len(camera.sets),1);self.assertEqual((fake.logins,fake.saved),(0,[]))
        # Via SDK forzata (solo strumenti): salvataggio rifiutato, una sola chiamata, nessun tentativo nativo.
        fake=self.FakeSDK(model='C6N',set_error=10)
        with self.FakeCamera(model='C6N') as camera,fake.installed():
            revision=self.read(group='osd',_native_settings=False)
            with self.assertRaises(sd.RecordingError):control.run(dict(self.row),{'action':'save','lens':1,'group':'osd','revision':revision,'changes':{'date_x':600}},_native_settings=False)
        self.assertEqual((camera.sets,len(fake.writes)),([],1))
        # SDK non raggiungibile con la via SDK forzata: la lettura fallisce e non passa al nativo.
        fake=self.FakeSDK(model='C6N',login_error=7)
        with self.FakeCamera(model='C6N') as camera,fake.installed(),self.assertRaises(sd.RecordingError):self.read(_native_settings=False)
        self.assertEqual(camera.logins,0)

class Motion(unittest.TestCase):
    def device(self):
        device=Onvif(ROW);device.paths['ptz']='/onvif/ptz_service';device.profiles=[{'lens':1,'token':'test-profile','configuration':'ptz'}];return device
    def test_foreign_endpoints_credentials_ports_and_paths_rejected(self):
        device=self.device();self.assertEqual(device.path('http://192.168.50.55/onvif/ptz_service'),'/onvif/ptz_service')
        for url in ('http://192.168.50.56/onvif/ptz','http://example.invalid/onvif/ptz','http://192.168.50.55:8080/onvif/ptz','http://user:pass@192.168.50.55/onvif/ptz','http://192.168.50.55/private','https://192.168.50.55/onvif/ptz'):
            with self.subTest(url=url),self.assertRaises(sd.RecordingError):device.path(url)
    def test_tapo_onvif_port_is_pinned_and_retained_in_private_context(self):
        device=Onvif({**ROW,'provider':'tapo','onvif_port':'2020'})
        self.assertEqual(device.path('http://192.168.50.55:2020/onvif/device_service'),'/onvif/device_service')
        for url in ('http://192.168.50.55/onvif/device_service','http://192.168.50.55:80/onvif/device_service','http://192.168.50.56:2020/onvif/device_service'):
            with self.assertRaises(sd.RecordingError):device.path(url)
        device.paths['ptz']='/onvif/ptz_service';device.profiles=[{'lens':1,'token':'fake','configuration':'ptz'}]
        restored=Onvif({**ROW,'provider':'tapo'}).restore(device.context(1,{'pan_tilt':True}))
        self.assertEqual(restored.port,2020);self.assertEqual(restored.paths,device.paths)
        class Reply:
            status=200
            def read(self,size):return b'<Envelope/>'
        class Connection:
            def request(self,*args,**kwargs):pass
            def getresponse(self):return Reply()
            def close(self):pass
        with patch('localcamhub_app.cameras.camera_onvif.http.client.HTTPConnection',return_value=Connection()) as connection:
            device.call('device','GetSystemDateAndTime',auth=False)
        connection.assert_called_once_with(ROW['host'],2020,timeout=8)

    def test_pulse_always_stops_and_has_device_side_timeout(self):
        device=self.device();cap={'pan_tilt':True,'zoom':False,'pan_space':'urn:test'}
        for fail in (False,True):
            calls=[]
            def call(service,method,content):
                calls.append((method,content))
                if method=='ContinuousMove' and fail:raise sd.RecordingError('reply lost')
            with patch.object(device,'capabilities',return_value=cap),patch.object(device,'call',side_effect=call),patch('localcamhub_app.cameras.camera_onvif.time.sleep'):
                if fail:
                    with self.assertRaises(sd.RecordingError):device.move(1,'left',.2,.1)
                else:device.move(1,'left',.2,.1)
            self.assertEqual([c[0] for c in calls],['ContinuousMove','Stop']);self.assertIn('<t:Timeout>PT1S</t:Timeout>',calls[0][1])
    def test_full_preset_list_refuses_set_without_sending_it(self):
        # Tapo C200 (field, December 2026): SetPreset "succeeds" and saves nothing when 8 of 8 are used.
        device=self.device()
        replies={'GetConfigurationOptions':'<E><ContinuousPanTiltVelocitySpace><URI>urn:pan</URI></ContinuousPanTiltVelocitySpace></E>',
                 'GetNodes':'<E><PTZNode HomeSupported="false"><MaximumNumberOfPresets>2</MaximumNumberOfPresets></PTZNode></E>',
                 'GetPresets':'<E><Preset token="1"><Name>A</Name></Preset><Preset token="2"><Name>B</Name></Preset></E>'}
        calls=[]
        def call(service,method,content=''):
            calls.append(method);return ET.fromstring(replies.get(method,'<E/>'))
        with patch.object(device,'call',side_effect=call):
            cap=device.capabilities(1);self.assertEqual((cap['max_presets'],len(cap['presets']),cap['preset_supported']),(2,2,True))
            with self.assertRaises(sd.RecordingError):device.preset(1,'set',name='nuova')
            self.assertNotIn('SetPreset',calls)
            replies['GetPresets']='<E><Preset token="1"><Name>A</Name></Preset></E>';device.cached.clear()
            device.preset(1,'set',name='nuova');self.assertIn('SetPreset',calls)
            self.assertNotIn('1',device.cached)  # The list is read again after a change.
    def test_unsupported_zoom_never_sends_motion(self):
        device=self.device()
        with patch.object(device,'capabilities',return_value={'pan_tilt':True,'zoom':False}),patch.object(device,'call') as call:
            with self.assertRaises(sd.RecordingError):device.move(1,'zoom_in',.2,.2)
            call.assert_not_called()

class Routes(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        app=web.Application();self.admin_calls=[]
        def admin(request,write=False):
            self.admin_calls.append(write)
            if request.headers.get('X-Test-Server')!='yes':raise web.HTTPForbidden()
        camera_routes.install(app,lambda:{'test':ROW},admin);self.client=TestClient(TestServer(app));await self.client.start_server();self.origin={'Origin':'https://'+self.client.server.host+':'+str(self.client.server.port)}
    async def asyncTearDown(self):await self.client.close()
    async def test_origin_and_server_only_write_rejected_before_sdk(self):
        with patch.object(sd,'_worker') as worker:
            for body,headers in [({'action':'ptz','lens':1},{}),({'action':'save','lens':1},self.origin),({'action':'preset','lens':1,'command':'set','name':'test'},self.origin)]:
                response=await self.client.post('/api/ip-control/test',json=body,headers=headers);self.assertEqual(response.status,403)
            worker.assert_not_called()
    async def test_read_and_lan_ptz_have_bounded_job_results_without_credentials(self):
        with patch.object(sd,'_worker',return_value={'pan_tilt':True}):
            response=await self.client.post('/api/ip-control/test',json={'action':'ptz_info','lens':1},headers=self.origin);self.assertEqual(response.status,202);job=await response.json()
            for _ in range(30):
                response=await self.client.get('/api/ip-control-jobs/'+job['id']);job=await response.json()
                if job['state']=='ready':break
                await asyncio.sleep(.01)
        self.assertEqual(job['state'],'ready');self.assertFalse(self.admin_calls)
        for value in ROW.values():
            if isinstance(value,str):self.assertNotIn(value,str(job))
    async def test_invalid_camera_action_or_lens_cannot_start_worker(self):
        with patch.object(sd,'_worker') as worker:
            for camera,body in [('missing',{'action':'read','lens':1}),('test',{'action':'raw','lens':1}),('test',{'action':'read','lens':True}),('test',{'action':'read','lens':5})]:
                response=await self.client.post('/api/ip-control/'+camera,json=body,headers=self.origin);self.assertIn(response.status,(400,404))
            worker.assert_not_called()
    async def test_onvif_context_is_private_and_client_cannot_supply_it(self):
        context={'profiles':'server-only'};requests=[]
        def worker(operation,row,**kwargs):
            requests.append(kwargs['request']);return {'pan_tilt':True,'_onvif':context} if len(requests)==1 else {'message':'ok'}
        async def run(body):
            response=await self.client.post('/api/ip-control/test',json=body,headers=self.origin);job=await response.json()
            for _ in range(30):
                job=await (await self.client.get('/api/ip-control-jobs/'+job['id'])).json()
                if job['state']=='ready':return job
                await asyncio.sleep(.01)
            self.fail('job not ready')
        with patch.object(sd,'_worker',side_effect=worker):
            first=await run({'action':'ptz_info','lens':1,'_onvif':{'attacker':'endpoint'}})
            await run({'action':'ptz','lens':1,'direction':'left','_onvif':{'attacker':'endpoint'}})
        self.assertNotIn('_onvif',first['result']);self.assertNotIn('_onvif',requests[0]);self.assertEqual(requests[1]['_onvif'],context)

    async def test_relrec_confirmation_is_a_plain_save_flag_with_the_same_checks(self):
        # Il campo di "Salva comunque" non apre nessuna porta: stessa Origin, stesso permesso di scrittura,
        # solo booleano, solo su save; arriva al worker cosi' com'e'.
        save={'action':'save','lens':1,'group':'osd','revision':'r','changes':{'week':0},'confirm_relrec_loss':True}
        with patch.object(sd,'_worker',return_value={'message':'ok'}) as worker:
            for body,headers in [(save,{}),(save,self.origin)]:
                response=await self.client.post('/api/ip-control/test',json=body,headers=headers);self.assertEqual(response.status,403)
            for body in [{**save,'confirm_relrec_loss':'true'},{**save,'confirm_relrec_loss':1},{**save,'confirm_relrec_loss':None},
                         {'action':'read','lens':1,'confirm_relrec_loss':True},{'action':'ptz','lens':1,'direction':'left','confirm_relrec_loss':False}]:
                response=await self.client.post('/api/ip-control/test',json=body,headers={**self.origin,'X-Test-Server':'yes'});self.assertEqual(response.status,400,body)
            worker.assert_not_called()
            response=await self.client.post('/api/ip-control/test',json=save,headers={**self.origin,'X-Test-Server':'yes'});self.assertEqual(response.status,202)
            for _ in range(50):
                if worker.call_count:break
                await asyncio.sleep(.01)
        self.assertEqual(worker.call_args.kwargs['request'],save)

    async def test_tapo_and_generic_internal_settings_rejected_before_sdk_worker(self):
        # Reinstall routes with a non-Hikvision row; existing ACL behavior remains.
        await self.client.close()
        app=web.Application()
        camera_routes.install(app,lambda:{'test':{**ROW,'provider':'tapo'}},lambda *args:None)
        self.client=TestClient(TestServer(app));await self.client.start_server()
        origin={'Origin':'https://'+self.client.make_url('/').authority}
        with patch.object(sd,'_worker') as worker:
            for action in ('read','save'):
                response=await self.client.post('/api/ip-control/test',json={'action':action,'lens':1},headers=origin)
                self.assertEqual(response.status,501)
            worker.assert_not_called()

if __name__=='__main__':unittest.main()
