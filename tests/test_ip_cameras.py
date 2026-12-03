# Copyright (C) 2026 LocalCamHub contributors; SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Regressioni: configurazione riservata, percorsi LAN, audio e viste."""
import asyncio
import configparser
import hashlib
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from aiohttp.test_utils import TestClient, TestServer
from localcamhub_app.cameras import ip_cameras as cameras
from localcamhub_app.server import video_server as video


PIN=hashlib.sha256(b'fixture-certificate').hexdigest()  # impronta finta, nessun certificato reale


def row(**changes):
    return cameras.normalize({'label':'Camera prova','host':'192.168.50.55','username':'test-user',
                              'password':'test-only-secret','paths':'/ch1/main, /ch2/main','enabled':True,**changes},
                             '192.168.50.0/24','192.168.50.200')


class Configuration(unittest.TestCase):
    def test_bom_percent_and_protection_before_secrets(self):
        with tempfile.TemporaryDirectory() as folder:
            path=Path(folder)/'cameras.ini';protected=[]
            def protect(temp):
                self.assertEqual(temp.read_bytes(),b'');protected.append(temp)
            cameras.save(path,{'example':row(password='test-only-%:@')},protect)
            loaded=cameras.load(path,'192.168.50.0/24','192.168.50.200')
            self.assertEqual(loaded['example']['password'],'test-only-%:@')
            self.assertEqual(len(protected),1)
            self.assertNotIn('password',cameras.public('example',loaded['example']))
            self.assertIn('test-only-%25%3A%40',cameras.source_url(next(iter(cameras.channels(loaded).values()))))
    def test_remote_host_and_injection_rejected(self):
        for changes in ({'host':'8.8.8.8'},{'host':'127.0.0.1'},{'host':'192.168.50.200'},
                        {'host':'example.com'},{'label':'test\n[camera:evil]'},{'password':'test\r\nheader'},
                        {'paths':'/../bad'},{'port':'0'}):
            with self.subTest(changes=changes),self.assertRaises(ValueError):row(**changes)
    def test_dual_channels_and_disabled_password(self):
        channels=cameras.channels({'dual':row()})
        self.assertEqual(len(channels),2)
        self.assertTrue(all(cameras.connectable(c) for c in channels.values()))
        self.assertFalse(cameras.connectable(next(iter(cameras.channels({'blank':row(password='')}).values()))))
    def test_tapo_defaults_and_optional_quality_are_single_lens(self):
        for path in ('','/stream1','/stream2'):
            value=row(provider='tapo',paths=path)
            self.assertEqual(value['onvif_port'],'2020');self.assertEqual(value['paths'],path or '/stream1')
            self.assertEqual(len(cameras.channels({'tapo-test':value})),1)
            self.assertFalse(cameras.capabilities(value)['internal_settings']);self.assertFalse(cameras.capabilities(value)['sd_events'])
        self.assertEqual(row()['provider'],'hikvision');self.assertEqual(row()['onvif_port'],'80')
        self.assertTrue(cameras.capabilities({'provider':'hikvision'})['sd_events'])
    def test_provider_and_onvif_port_are_validated_and_preserved_in_ini(self):
        for changes in ({'provider':'cloud'},{'provider':'TAPO'},{'onvif_port':'0'},{'onvif_port':'65536'},{'onvif_port':'example.com'}):
            with self.assertRaises(ValueError):row(**changes)
        with tempfile.TemporaryDirectory() as folder:
            path=Path(folder)/'cameras.ini';value=row(provider='tapo',onvif_port='2020',paths='/stream2')
            cameras.save(path,{'tapo-test':value},lambda temp:None)
            loaded=cameras.load(path,'192.168.50.0/24','192.168.50.200')['tapo-test']
            self.assertEqual((loaded['provider'],loaded['onvif_port'],loaded['paths']),('tapo','2020','/stream2'))
            self.assertFalse(cameras.public('tapo-test',loaded)['capabilities']['sd_events'])
    def test_generic_camera_never_promises_hikvision_features(self):
        value=row(provider='generic',paths='/live')
        self.assertEqual(value['onvif_port'],'80');self.assertFalse(cameras.capabilities(value)['internal_settings'])
        self.assertTrue(cameras.capabilities(value)['live']);self.assertEqual(cameras.capabilities(value)['onvif_ptz'],'detect')

    def test_tls_sha256_normalized_with_and_without_colons(self):
        colon=':'.join(PIN[i:i+2] for i in range(0,64,2))
        for value in (PIN,PIN.upper(),colon,colon.upper(),'  '+colon+'  '):
            with self.subTest(value=value):self.assertEqual(row(tls_sha256=value)['tls_sha256'],PIN)
        for value in ('','   '):
            with self.subTest(value=value):self.assertEqual(row(tls_sha256=value)['tls_sha256'],'')
        self.assertEqual(row()['tls_sha256'],'')
    def test_tls_sha256_invalid_values_make_the_row_invalid(self):
        colon=':'.join(PIN[i:i+2] for i in range(0,64,2))
        for value in (PIN[:-1],PIN+'0','g'+PIN[1:],PIN[:32]+' '+PIN[33:],colon[:-3],colon+':00',
                      colon.replace(':','',1),':'+colon,PIN[:2]+'::'+PIN[2:],'sha256:'+PIN,PIN[:10]+'\n'+PIN[10:]):
            with self.subTest(value=value),self.assertRaises(ValueError) as raised:row(tls_sha256=value)
            if '\n' not in value:self.assertIn('tls_sha256',str(raised.exception))
    def test_tls_sha256_preserved_in_ini_and_hidden_from_public(self):
        with tempfile.TemporaryDirectory() as folder:
            path=Path(folder)/'cameras.ini'
            cameras.save(path,{'pinned':row(tls_sha256=PIN.upper()),'plain':row()},lambda temp:None)
            parser=configparser.ConfigParser(interpolation=None);parser.read(path,encoding='utf-8-sig')
            self.assertEqual(parser['camera:pinned']['tls_sha256'],PIN)
            self.assertNotIn('tls_sha256',parser['camera:plain'])
            loaded=cameras.load(path,'192.168.50.0/24','192.168.50.200')
            self.assertEqual(loaded['pinned']['tls_sha256'],PIN);self.assertEqual(loaded['plain']['tls_sha256'],'')
            cameras.save(path,loaded,lambda temp:None)
            self.assertEqual(cameras.load(path,'192.168.50.0/24','192.168.50.200')['pinned']['tls_sha256'],PIN)
            public=cameras.public('pinned',loaded['pinned'])
            self.assertNotIn('tls_sha256',public);self.assertNotIn(PIN,repr(public))
            path.write_text('[camera:bad]\nlabel = Prova\nhost = 192.168.50.56\ntls_sha256 = 1234\n',encoding='utf-8')
            with self.assertRaises(ValueError):cameras.load(path,'192.168.50.0/24','192.168.50.200')

    def test_log_url_redaction(self):
        message=cameras.redact_log('error rtsp://test-user:test-only-secret@192.168.50.55:554/ch1/main')
        self.assertNotIn('test-only-secret',message);self.assertNotIn('test-user',message)


class Response:
    status=200
    async def __aenter__(self):return self
    async def __aexit__(self,*args):pass
    async def json(self):return {'items':[]}
    async def read(self):return b''


class Backend:
    def __init__(self):self.sources=[]
    async def __aenter__(self):return self
    async def __aexit__(self,*args):pass
    def get(self,*args,**kwargs):return Response()
    def post(self,url,**kwargs):self.sources.append(kwargs.get('json',{}));return Response()
    def delete(self,*args,**kwargs):return Response()
    def request(self,*args,**kwargs):return Response()


class Gateway(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp=tempfile.TemporaryDirectory();self.base=Path(self.temp.name)
        cameras.save(self.base/'ip_cameras.ini',{'example':row()},lambda p:None)
        self.backend=Backend();self.patch=patch.object(video.aiohttp,'ClientSession',return_value=self.backend);self.patch.start()
        self.client=TestClient(TestServer(video.make_app({'ip':'192.168.50.200','lan_network':'192.168.50.0/24','width':640,'height':480,'fps':20,'bitrate':800000},self.base)))
        await self.client.start_server()
        self.origin={'Origin':'https://'+self.client.make_url('/').authority}
    async def asyncTearDown(self):
        await self.client.close();self.patch.stop();self.temp.cleanup()
    async def test_public_streams_do_not_leak_credentials_and_include_offline(self):
        response=await self.client.get('/api/streams');text=await response.text()
        self.assertNotIn('test-only-secret',text);self.assertNotIn('test-user',text);self.assertNotIn('192.168.50.55',text)
        data=await response.json();self.assertEqual(len(data['items']),2)
        self.assertTrue(all(not r['audio_enabled'] and r['kind']=='ip' for r in data['items']))
    async def test_cannot_publish_or_enable_audio_on_ip_camera(self):
        response=await self.client.post('/rtc/cam-ip-example-1/whip',data=b'm=video 9 RTP/AVP 96\r\n',headers={'Content-Type':'application/sdp'})
        self.assertEqual(response.status,403)
        response=await self.client.post('/api/audio/cam-ip-example-1',json={'allowed':True},headers=self.origin)
        self.assertEqual(response.status,403)
    async def test_origin_and_remote_configuration_blocked(self):
        response=await self.client.post('/api/ip-cameras',json={'id':'example','label':'changed'})
        self.assertEqual(response.status,403)
        self.client.server.app['config']['ip']='192.168.50.222'
        with patch.object(video.web.Request,'remote',new=property(lambda self:'192.168.50.99')):
            response=await self.client.get('/api/ip-cameras')
            self.assertEqual(response.status,403)
    async def test_blank_password_preserved_and_explicit_clear(self):
        with patch.object(video,'protect_private_key',lambda p:None):
            response=await self.client.post('/api/ip-cameras',json={'id':'example','label':'Updated','password':''},headers=self.origin)
            self.assertEqual(response.status,200)
            rows=cameras.load(self.base/'ip_cameras.ini','192.168.50.0/24')
            self.assertEqual(rows['example']['password'],'test-only-secret')
            response=await self.client.post('/api/ip-cameras',json={'id':'example','clear_password':True},headers=self.origin)
            self.assertEqual(response.status,200)
            self.assertEqual(cameras.load(self.base/'ip_cameras.ini','192.168.50.0/24')['example']['password'],'')
    async def test_tls_pin_survives_panel_save_and_never_leaves_the_server(self):
        cameras.save(self.base/'ip_cameras.ini',{'example':row(tls_sha256=PIN)},lambda p:None)
        for url in ('/api/ip-cameras','/api/streams'):
            response=await self.client.get(url);self.assertEqual(response.status,200)
            text=await response.text()
            self.assertNotIn('tls_sha256',text);self.assertNotIn(PIN,text)
        with patch.object(video,'protect_private_key',lambda p:None):
            # Il pannello rimanda solo i suoi campi: l'impronta resta quella dell'ini.
            response=await self.client.post('/api/ip-cameras',json={'id':'example','label':'Rinominata','password':''},headers=self.origin)
            self.assertEqual(response.status,200)
            self.assertEqual(cameras.load(self.base/'ip_cameras.ini','192.168.50.0/24')['example']['tls_sha256'],PIN)
            # Ne' il pannello ne' altri client locali la cambiano o la cancellano: si modifica solo nell'ini.
            for value in ('0'*64,'',None):
                response=await self.client.post('/api/ip-cameras',json={'id':'example','label':'Rinominata','tls_sha256':value},headers=self.origin)
                self.assertEqual(response.status,200)
                self.assertEqual(cameras.load(self.base/'ip_cameras.ini','192.168.50.0/24')['example']['tls_sha256'],PIN)
            response=await self.client.post('/api/ip-cameras/test',json={'id':'example','label':'Prova','tls_sha256':'non-valida','host':''},headers=self.origin)
            self.assertNotIn(PIN,await response.text())

    async def test_invalid_ini_preserves_last_valid_streams_and_blocks_writes(self):
        await self.client.get('/api/streams')
        (self.base/'ip_cameras.ini').write_text('[invalid',encoding='utf-8')
        response=await self.client.get('/api/streams')
        self.assertEqual(response.status,200)
        data=await response.json()
        self.assertTrue(data['camera_config_error']);self.assertEqual(len(data['items']),2)
        response=await self.client.get('/api/ip-cameras')
        self.assertEqual(response.status,503)
        response=await self.client.post('/api/ip-cameras',json={'label':'Must not overwrite'},headers=self.origin)
        self.assertEqual(response.status,503)
        self.assertEqual((self.base/'ip_cameras.ini').read_text(),'[invalid')

    async def test_incomplete_camera_kept_in_list_without_backend_source(self):
        with patch.object(video,'protect_private_key',lambda p:None):
            response=await self.client.post('/api/ip-cameras',json={'label':'Da completare','enabled':True,'paths':'/ch1/main'},headers=self.origin)
        self.assertEqual(response.status,200)
        response=await self.client.get('/api/streams');data=await response.json()
        entry=next(e for e in data['items'] if e['label']=='Da completare')
        self.assertFalse(entry['connectable']);self.assertEqual(entry['status'],'Indirizzo da inserire')


if __name__=='__main__':unittest.main()
