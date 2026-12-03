# Copyright (C) 2026 LocalCamHub contributors; SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Aggiunta guidata: solo dati sintetici, nessun socket reale e nessuna telecamera."""
import asyncio
import json
from io import BytesIO
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from xml.etree import ElementTree as ET
from aiohttp import web
from aiohttp.test_utils import TestClient,TestServer
from localcamhub_app.cameras import camera_autoconfig as auto
from localcamhub_app.cameras.hikvision import camera_native as native
from localcamhub_app.server import camera_routes
from localcamhub_app.cameras.sd_recordings import RecordingError

CONFIG={'ip':'192.0.2.1','lan_network':'192.0.2.0/29'}
SECRET='fixture-local-secret'
ROWS={'existing':{'label':'Ingresso','host':'192.0.2.3','username':'fixture-user','password':'fixture-saved-secret','paths':'/Streaming/Channels/102'}}

def work(**changes):
    body={'host':'192.0.2.2','username':'admin','password':SECRET,**changes}
    return auto.validate(body,CONFIG,ROWS)

def native_ok(**changes):
    value={'ok':True,'first':1,'lenses':2,'model':'CS-X0-TEST','firmware':'5.3.8','microsd':'present',
           'flags':{'SDSupport':'1','PtzSupport':'1','AudioInNum':'1','SubStreamSupport':'1'},'services':{'rtsp':True,'hiksdk':True,'web':True}}
    value.update(changes);return value

class Validation(unittest.TestCase):
    def test_destination_must_be_a_lan_camera_and_fields_are_bounded(self):
        for host in ('192.0.2.1','192.0.2.0','192.0.2.7','198.51.100.2','127.0.0.1','camera.invalid',''):
            with self.subTest(host=host),self.assertRaises(auto.AutoconfigError):work(host=host)
        for changes in ({'extra':'x'},{'username':'a'*49},{'password':'x\ny'},{'provider':'cloud'},{'onvif_port':'0'},{'port':'65536'},{'port':'08'},{'password':''},{'username':''}):
            with self.subTest(changes=changes),self.assertRaises(auto.AutoconfigError):work(**changes)
        with self.assertRaises(auto.AutoconfigError):auto.validate([],CONFIG,ROWS)
    def test_saved_password_is_reused_only_for_the_same_camera_and_address(self):
        value=auto.validate({'host':'192.0.2.3','id':'existing','username':'','password':''},CONFIG,ROWS)
        self.assertEqual((value['username'],value['password'],value['existing']),('fixture-user','fixture-saved-secret','existing'))
        with self.assertRaises(auto.AutoconfigError):auto.validate({'host':'192.0.2.2','id':'existing','username':'','password':''},CONFIG,ROWS)
        with self.assertRaises(auto.AutoconfigError):auto.validate({'host':'192.0.2.3','id':'missing','password':SECRET,'username':'a'},CONFIG,ROWS)

class Helpers(unittest.TestCase):
    def test_stream_uri_must_stay_on_the_camera_without_credentials(self):
        self.assertEqual(auto.stream_path('rtsp://192.0.2.2:554/Streaming/Channels/101?transportmode=unicast&profile=Profile_1','192.0.2.2',None),('/Streaming/Channels/101',554))
        self.assertEqual(auto.stream_path('rtsp://192.0.2.2/stream1','192.0.2.2',None),('/stream1',554))
        for url in ('rtsp://198.51.100.2/stream1','http://192.0.2.2/stream1','rtsp://u:p@192.0.2.2/stream1','rtsp://192.0.2.2/a/../b',
                    'rtsp://192.0.2.2/'+'a'*200,'rtsp://192.0.2.2/a b','rtsp://192.0.2.2/x#frag','',None):
            with self.subTest(url=url):self.assertEqual(auto.stream_path(url,'192.0.2.2',None),(None,None))
    def test_proposed_names_are_short_and_unique(self):
        self.assertEqual(auto.propose_label('hikvision','','CS-X0-TEST-1A2B','192.0.2.2',[]),'EZVIZ X0')
        self.assertEqual(auto.propose_label('hikvision','','CS-X0-TEST-1A2B','192.0.2.2',['ezviz x0']),'EZVIZ X0 · 2')
        self.assertEqual(auto.propose_label('tapo','TP-Link','Tapo C200','192.0.2.4',[]),'Tapo C200')
        self.assertEqual(auto.propose_label('generic','Acme','','192.0.2.5',[],'Cancello'),'Cancello')
        self.assertEqual(auto.propose_label('generic','','','192.0.2.5',[]),'Telecamera')
    def test_declared_capabilities_come_from_native_flags_then_onvif(self):
        caps=auto.capability_summary(native_ok(),{'ok':True,'ptz_service':False,'sources':[]})
        self.assertEqual(caps,{'microsd':'present','motion':'unknown','ptz':'yes','audio':'yes','talk':'unknown'})
        caps=auto.capability_summary({'ok':False},{'ok':True,'ptz_service':True,'sources':[{'ptz':True,'audio':False}]})
        self.assertEqual((caps['microsd'],caps['ptz'],caps['audio']),('unknown','yes','no'))
        self.assertEqual(auto.capability_summary(native_ok(microsd=None,flags={'SDSupport':'0'}),{})['microsd'],'absent')
    def test_rtsp_plan_per_lens(self):
        self.assertEqual(auto.rtsp_plan('hikvision',native_ok(),{}),[{'main':'/Streaming/Channels/101','sub':'/Streaming/Channels/102'},{'main':'/Streaming/Channels/201','sub':'/Streaming/Channels/202'}])
        self.assertEqual(auto.rtsp_plan('tapo',{'ok':False},{}),[{'main':'/stream1','sub':'/stream2'}])
        self.assertEqual(auto.rtsp_plan('generic',{'ok':False},{'sources':[{'main':'/a','sub':'/b'}]}),[{'main':'/a','sub':'/b'}])
        self.assertEqual(auto.rtsp_plan('generic',{'ok':False},{}),[])
    def test_preview_is_a_small_jpeg_and_other_data_is_refused(self):
        from PIL import Image
        output=BytesIO();Image.new('RGB',(1280,720),(20,40,60)).save(output,'JPEG');value=auto.preview_jpeg(output.getvalue())
        self.assertTrue(value.startswith('data:image/jpeg;base64,'));self.assertLess(len(value),auto.MAX_PREVIEW*2)
        for data in (b'',b'not an image',b'\x89PNG\r\n\x1a\n'):
            with self.subTest(data=data),self.assertRaises(Exception):auto.preview_jpeg(data)

PROFILES='''<s:Envelope xmlns:s="http://www.w3.org/2003/05/soap-envelope" xmlns:tt="http://www.onvif.org/ver10/schema" xmlns:trt="http://www.onvif.org/ver10/media/wsdl"><s:Body><trt:GetProfilesResponse>
<trt:Profiles token="main1"><tt:VideoSourceConfiguration><tt:SourceToken>V1</tt:SourceToken></tt:VideoSourceConfiguration><tt:VideoEncoderConfiguration><tt:Resolution><tt:Width>2560</tt:Width><tt:Height>1440</tt:Height></tt:Resolution></tt:VideoEncoderConfiguration><tt:AudioEncoderConfiguration/><tt:PTZConfiguration token="p"/></trt:Profiles>
<trt:Profiles token="sub1"><tt:VideoSourceConfiguration><tt:SourceToken>V1</tt:SourceToken></tt:VideoSourceConfiguration><tt:VideoEncoderConfiguration><tt:Resolution><tt:Width>640</tt:Width><tt:Height>360</tt:Height></tt:Resolution></tt:VideoEncoderConfiguration></trt:Profiles>
<trt:Profiles token="ghost"><tt:VideoEncoderConfiguration><tt:Resolution><tt:Width>1</tt:Width><tt:Height>1</tt:Height></tt:Resolution></tt:VideoEncoderConfiguration></trt:Profiles>
<trt:Profiles token="foreign"><tt:VideoSourceConfiguration><tt:SourceToken>V2</tt:SourceToken></tt:VideoSourceConfiguration><tt:VideoEncoderConfiguration><tt:Resolution><tt:Width>640</tt:Width><tt:Height>360</tt:Height></tt:Resolution></tt:VideoEncoderConfiguration></trt:Profiles>
</trt:GetProfilesResponse></s:Body></s:Envelope>'''

class FakeOnvif:
    """ONVIF sintetico: GetStreamUri risponde con l'URI del profilo, uno dei quali punta altrove."""
    uris={'main1':'rtsp://192.0.2.2:554/live/main?token=1','sub1':'rtsp://192.0.2.2:554/live/sub','ghost':'rtsp://192.0.2.2/ghost','foreign':'rtsp://198.51.100.9/steal'}
    def __init__(self,row):self.row=row;self.paths={'device':'/onvif/device_service','media':'/onvif/Media','ptz':'/onvif/PTZ'};self.calls=[]
    def discover(self):
        if self.row['password']!=SECRET:raise RecordingError('Comando ONVIF rifiutato dalla telecamera.')
        return self
    @staticmethod
    def token(profile):return '<t:ProfileToken>'+profile['token']+'</t:ProfileToken>'
    def call(self,service,method,content=''):
        self.calls.append(method)
        if method=='GetDeviceInformation':return ET.fromstring('<r><Manufacturer>Acme</Manufacturer><Model>X-1</Model><FirmwareVersion>1.0</FirmwareVersion><SerialNumber>FAKE-0001</SerialNumber></r>')
        if method=='GetProfiles':return ET.fromstring(PROFILES)
        if method=='GetStreamUri':
            token=content.split('<t:ProfileToken>',1)[1].split('<',1)[0]
            return ET.fromstring('<r><Uri>'+self.uris[token].replace('&','&amp;')+'</Uri></r>')
        raise RecordingError('non previsto')

class OnvifProbe(unittest.TestCase):
    def test_profiles_become_main_and_sub_paths_for_each_real_source(self):
        with patch('localcamhub_app.cameras.camera_onvif.Onvif',FakeOnvif):value=auto.onvif_probe(work(),80,float('inf'))
        self.assertTrue(value['ok']);self.assertEqual((value['manufacturer'],value['model'],value['serial']),('Acme','X-1','FAKE-0001'))
        self.assertEqual(value['sources'],[{'main':'/live/main?token=1','sub':'/live/sub','port':554,'ptz':True,'audio':True}])
    def test_refused_account_is_reported_without_details(self):
        with patch('localcamhub_app.cameras.camera_onvif.Onvif',FakeOnvif):self.assertEqual(auto.onvif_probe(work(password='fixture-other'),80,float('inf')),{'ok':False,'reason':'refused'})

class NativeProbe(unittest.TestCase):
    def failing(self,message):
        class Session:
            def __init__(self,*args,**kwargs):pass
            def login(self):raise native.NativeError(message)
        return patch.object(native,'Session',Session)
    def test_login_outcomes_become_clear_kinds(self):
        for message,kind in (('Accesso SD rifiutato: controllare le credenziali.','credentials'),('Autenticazione SD non valida.','credentials'),
                             ('Trasferimento SD in attesa della rete: riprovare.','interrupted'),('La telecamera ha chiuso il trasferimento SD: riprovare.','interrupted')):
            with self.subTest(message=message),self.failing(message),self.assertRaises(auto.AutoconfigError) as caught:auto.native_probe(work(),float('inf'),None)
            self.assertEqual(caught.exception.kind,kind);self.assertNotIn(SECRET,str(caught.exception))
        with self.failing('Collegamento SD non disponibile: riprovare.'):self.assertEqual(auto.native_probe(work(),float('inf'),None),{'ok':False,'reason':'closed'})

def collect(native_result=None,onvif_result=None,streams=None,open_ports=(8000,554,80),calls=None,**work_changes):
    """Esegue collect con le sonde sostituite; restituisce risultato e chiamate."""
    calls=[] if calls is None else calls;rtsp_rows=[]
    def native_probe(w,deadline,stop):calls.append('native');return native_result if not callable(native_result) else native_result()
    def onvif_probe(w,port,deadline):calls.append('onvif:'+str(port));return onvif_result or {'ok':False,'reason':'unreachable'}
    async def describe(row,path):
        rtsp_rows.append(dict(row));calls.append('rtsp:'+path)
        return (streams or {}).get(path,{'ok':True,'codecs':['H265'],'message':'Accesso RTSP confermato'})
    with patch.object(auto,'tcp_open',lambda host,port,server,timeout=1.5:port in open_ports),patch.object(auto,'native_probe',native_probe),\
         patch.object(auto,'onvif_probe',onvif_probe),patch.object(auto.ip_cameras,'describe',describe),\
         patch.object(auto,'snapshots',lambda *a:[{'lens':1,'image':'data:image/jpeg;base64,AAAA'}]):
        return auto.collect(work(**work_changes),ROWS),calls,rtsp_rows

class Collect(unittest.TestCase):
    def test_hikvision_camera_is_fully_proposed_without_secret_or_save(self):
        with patch.object(auto.ip_cameras,'save') as save:value,calls,rows=collect(native_ok())
        save.assert_not_called()
        self.assertEqual(value['state'],'ready');proposal=value['proposal']
        self.assertEqual((proposal['provider'],proposal['model'],proposal['port'],proposal['onvif_port']),('hikvision','CS-X0-TEST','554','80'))
        self.assertEqual(proposal['paths'],'/Streaming/Channels/102, /Streaming/Channels/202');self.assertEqual(value['quality'],'sub')
        self.assertEqual(proposal['label'],'EZVIZ X0');self.assertEqual(value['device']['lenses'],2)
        self.assertEqual(value['capabilities']['microsd'],'present');self.assertIn('microSD',proposal['note'])
        self.assertNotIn(SECRET,json.dumps(value));self.assertTrue(all(row['password']==SECRET for row in rows))
        self.assertEqual(calls[0],'native')
    def test_wrong_credentials_stop_before_any_other_attempt(self):
        def refused():raise auto.AutoconfigError('credentials',auto.MESSAGES['credentials'])
        calls=[]
        with self.assertRaises(auto.AutoconfigError) as caught:collect(refused,calls=calls)
        self.assertEqual(caught.exception.kind,'credentials');self.assertEqual(calls,['native'],'no ONVIF or RTSP retry with the same password')
    def test_rtsp_rejection_is_reported_as_credentials(self):
        with self.assertRaises(auto.AutoconfigError) as caught:
            collect({'ok':False},open_ports=(554,),provider='tapo',streams={'/stream1':{'ok':False,'message':'Credenziali rifiutate.'}})
        self.assertEqual(caught.exception.kind,'credentials')
    def test_closed_and_unreachable_cameras_are_distinguished(self):
        for ports,kind in (((),'unreachable'),((443,),'closed'),((80,),'closed')):
            with self.subTest(ports=ports),self.assertRaises(auto.AutoconfigError) as caught:collect({'ok':False},open_ports=ports)
            self.assertEqual(caught.exception.kind,kind)
    def test_rtsp_service_switched_off_is_explained(self):
        with self.assertRaises(auto.AutoconfigError) as caught:collect(native_ok(services={'rtsp':False}))
        self.assertEqual(caught.exception.kind,'closed');self.assertIn('RTSP',str(caught.exception))
    def test_tapo_uses_onvif_2020_and_quality_streams(self):
        onvif={'ok':True,'port':2020,'manufacturer':'TP-Link','model':'Tapo C200','sources':[{'main':'/stream1','sub':'/stream2','port':554,'ptz':True,'audio':True}],'ptz_service':True}
        value,calls,_=collect({'ok':False},onvif,open_ports=(554,2020),provider='tapo')
        self.assertNotIn('native',calls);self.assertEqual((value['proposal']['provider'],value['proposal']['onvif_port'],value['proposal']['paths']),('tapo','2020','/stream2'))
        self.assertEqual(value['proposal']['label'],'Tapo C200')
    def test_main_stream_is_kept_when_a_secondary_is_missing(self):
        value,_,_=collect(native_ok(lenses=1),streams={'/Streaming/Channels/102':{'ok':False,'message':'Percorso video non disponibile (RTSP 404).'}})
        self.assertEqual((value['quality'],value['proposal']['paths']),('main','/Streaming/Channels/101'))
    def test_existing_camera_preview_keeps_its_name(self):
        value,_,_=collect(native_ok(lenses=1),host='192.0.2.3',id='existing',username='',password='')
        self.assertEqual((value['existing'],value['proposal']['label']),('existing','Ingresso'))
        self.assertNotIn('fixture-saved-secret',json.dumps(value))
    def test_cancellation_is_checked_between_steps(self):
        import threading
        stop=threading.Event();stop.set()
        with patch.object(auto,'tcp_open',lambda *a,**k:True),self.assertRaises(auto.AutoconfigError) as caught:auto.collect(work(),ROWS,stop=stop)
        self.assertEqual(caught.exception.kind,'cancelled')

class Throttle(unittest.IsolatedAsyncioTestCase):
    async def test_three_rejections_suspend_attempts_and_success_resets(self):
        controller=auto.Controller();calls=[]
        def refused(w,rows,**kwargs):calls.append(w['host']);raise auto.AutoconfigError('credentials',auto.MESSAGES['credentials'])
        with patch.object(auto,'collect',refused):
            for left in (2,1):
                with self.assertRaises(auto.AutoconfigError) as caught:await controller.run({'host':'192.0.2.2','username':'a','password':'x'},CONFIG,ROWS)
                self.assertIn(f'ancora consentiti dal server: {left}',str(caught.exception))
            with self.assertRaises(auto.AutoconfigError) as caught:await controller.run({'host':'192.0.2.2','username':'a','password':'x'},CONFIG,ROWS)
            self.assertIn('30 minuti',str(caught.exception))
            with self.assertRaises(auto.AutoconfigError) as caught:await controller.run({'host':'192.0.2.2','username':'a','password':'y'},CONFIG,ROWS)
            self.assertEqual(caught.exception.kind,'locked')
        self.assertEqual(calls,['192.0.2.2']*3,'the fourth attempt never reaches the camera')
        with patch.object(auto,'collect',lambda w,rows,**k:{'state':'ready'}):
            self.assertEqual((await controller.run({'host':'192.0.2.4','username':'a','password':'x'},CONFIG,ROWS))['state'],'ready')
        controller.rejections['192.0.2.2']=[controller.rejections['192.0.2.2'][0]-auto.Controller.WINDOW-1]*3
        with patch.object(auto,'collect',lambda w,rows,**k:{'state':'ready'}):
            self.assertEqual((await controller.run({'host':'192.0.2.2','username':'a','password':'x'},CONFIG,ROWS))['state'],'ready')
        self.assertNotIn('192.0.2.2',controller.rejections)
    async def test_one_detection_at_a_time(self):
        controller=auto.Controller();started=asyncio.Event();release=asyncio.Event()
        async def slow(*args,**kwargs):started.set();await release.wait();return {'state':'ready'}
        with patch.object(auto.asyncio,'to_thread',slow):
            task=asyncio.create_task(controller.run({'host':'192.0.2.2','username':'a','password':'x'},CONFIG,ROWS));await started.wait()
            with self.assertRaises(auto.Busy):await controller.run({'host':'192.0.2.4','username':'a','password':'x'},CONFIG,ROWS)
            release.set();self.assertEqual((await task)['state'],'ready')

class Routes(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.local=True
        def admin(request,write=False):
            if not self.local:raise web.HTTPForbidden(text='Aprire Configura telecamere dal browser sul server.')
            if write and request.headers.get('Origin')!='https://'+request.host:raise web.HTTPForbidden(text='Origine non autorizzata')
        app=web.Application();app['config']=CONFIG
        camera_routes.install(app,lambda:ROWS,admin,SimpleNamespace(require=lambda request:None,can_manage=lambda request:True))
        self.client=TestClient(TestServer(app));await self.client.start_server();self.origin={'Origin':'https://'+self.client.make_url('/').authority}
    async def asyncTearDown(self):await self.client.close()
    async def test_requires_server_browser_and_origin_before_any_probe(self):
        with patch.object(auto,'collect') as probe:
            response=await self.client.post('/api/ip-cameras/autoconfigure',json={'host':'192.0.2.2','username':'a','password':SECRET});self.assertEqual(response.status,403)
            self.local=False
            response=await self.client.post('/api/ip-cameras/autoconfigure',json={'host':'192.0.2.2','username':'a','password':SECRET},headers=self.origin);self.assertEqual(response.status,403)
            probe.assert_not_called()
    async def test_result_error_and_invalid_requests(self):
        with patch.object(auto,'collect',lambda w,rows,**k:{'state':'ready','proposal':{'host':w['host']}}):
            response=await self.client.post('/api/ip-cameras/autoconfigure',json={'host':'192.0.2.2','username':'a','password':SECRET},headers=self.origin)
            self.assertEqual(response.status,200);text=await response.text();self.assertNotIn(SECRET,text);self.assertEqual(json.loads(text)['state'],'ready')
        def closed(w,rows,**k):raise auto.AutoconfigError('closed',auto.MESSAGES['closed'])
        with patch.object(auto,'collect',closed):
            response=await self.client.post('/api/ip-cameras/autoconfigure',json={'host':'192.0.2.2','username':'a','password':SECRET},headers=self.origin)
            self.assertEqual(await response.json(),{'state':'error','kind':'closed','message':auto.MESSAGES['closed']})
        with patch.object(auto,'collect') as probe:
            for body in ({'host':'198.51.100.2','username':'a','password':'x'},{'host':'192.0.2.2','username':'a','password':'x','url':'rtsp://x'},{'action':'save'},[]):
                response=await self.client.post('/api/ip-cameras/autoconfigure',json=body,headers=self.origin);self.assertEqual(response.status,400)
            probe.assert_not_called()
        response=await self.client.post('/api/ip-cameras/autoconfigure',json={'action':'cancel'},headers=self.origin)
        self.assertEqual((await response.json())['state'],'cancelled')

if __name__=='__main__':unittest.main()
