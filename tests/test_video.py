# Copyright (C) 2026 LocalCamHub contributors; SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Gateway and coherent UI release tests; no real cameras or network services."""
import configparser,hashlib,json,shutil,tempfile,unittest
from pathlib import Path
from unittest.mock import patch
from aiohttp.test_utils import TestClient,TestServer
from localcamhub_app.server import video_server as video
class Response:
    def __init__(self,status,data=None,headers=None,body=b''):
        self.status=status;self.data=data;self.headers=headers or {};self.body=body
    async def __aenter__(self): return self
    async def __aexit__(self,*args): pass
    async def json(self): return self.data
    async def read(self): return self.body


class Backend:
    def __init__(self): self.forwarded=0;self.items=[]
    async def __aenter__(self): return self
    async def __aexit__(self,*args): pass
    def get(self,url): return Response(200,{'items':self.items})
    def request(self,method,url,**kwargs):
        self.forwarded+=1
        return Response(201,headers={'Location':url+'/session'},body=b'v=0\r\nm=video 9 UDP/TLS/RTP/SAVPF 96\r\n')


class Gateway(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.backend=Backend()
        self.patch=patch.object(video.aiohttp,'ClientSession',return_value=self.backend)
        self.patch.start()
        config={'width':640,'height':480,'fps':10,'bitrate':450000}
        self.temp=tempfile.TemporaryDirectory();self.client=TestClient(TestServer(video.make_app(config,Path(self.temp.name))))
        await self.client.start_server()
    async def asyncTearDown(self):
        await self.client.close();self.patch.stop();self.temp.cleanup()
    async def offer(self,name='cam-pilot',body=b'v=0\r\nm=video 9 UDP/TLS/RTP/SAVPF 96\r\n',headers=None):
        return await self.client.post('/rtc/'+name+'/whip',data=body,
            headers={'Content-Type':'application/sdp',**(headers or {})})
    async def test_audio_rejected_before_backend(self):
        response=await self.offer(body=b'm=video 9 RTP/AVP 96\r\nm=audio 9 RTP/AVP 0\r\n')
        self.assertEqual(response.status,403);self.assertEqual(self.backend.forwarded,0)
    async def test_foreign_origin_rejected(self):
        response=await self.offer(headers={'Origin':'https://foreign.invalid'})
        self.assertEqual(response.status,403);self.assertEqual(self.backend.forwarded,0)
    async def test_non_video_and_traversal_rejected(self):
        response=await self.offer(body=b'v=0\r\nm=application 9 DTLS/SCTP 5000\r\n')
        self.assertEqual(response.status,400)
        response=await self.offer(name='not-a-camera')
        self.assertEqual(response.status,400);self.assertEqual(self.backend.forwarded,0)
    async def test_video_location_and_permissions(self):
        response=await self.offer()
        self.assertEqual(response.status,201)
        self.assertEqual(response.headers['Location'],'/rtc/cam-pilot/whip/session')
        self.assertIn('microphone=()',response.headers['Permissions-Policy'])
    async def test_limit_includes_pending_handshakes(self):
        for i in range(20): self.assertEqual((await self.offer(name=f'cam-{i}')).status,201)
        self.assertEqual((await self.offer(name='cam-21')).status,429)
        self.assertEqual(self.backend.forwarded,20)
    async def test_server_consent_alone_does_not_enable_audio(self):
        name='cam-pilot'
        response=await self.client.post('/api/audio/'+name,json={'allowed':True},
                                      headers={'Origin':'https://'+self.client.make_url('/').authority})
        self.assertEqual(response.status,200)
        data=await response.json()
        self.assertTrue(data['allowed']);self.assertFalse(data['enabled'])
        response=await self.client.get('/video.html?mode=camera&name=pilot')
        self.assertIn('microphone=(self)',response.headers['Permissions-Policy'])
    async def test_audio_consent_requires_server_and_origin(self):
        response=await self.client.post('/api/audio/cam-pilot',json={'allowed':True})
        self.assertEqual(response.status,403)
        self.assertNotIn('cam-pilot',self.client.server.app['audio_allowed'])


class UIUpdates(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp=tempfile.TemporaryDirectory();self.base=Path(self.temp.name)
        (self.base/'site').mkdir()
        for name in ('video.html','video.js','cameras.js','jsqr.js','updates.js','events.js','controls.js','controls.css','access.js','access.css','branding.js','logo.png','integrations.js','push.js','sw.js','manifest.webmanifest','icon-192.png','icon-512.png'):
            (self.base/'site'/name).write_bytes(b'<meta content="__LCH_UI_VERSION__">'+name.encode())
        self.backend=Backend();self.patch=patch.object(video.aiohttp,'ClientSession',return_value=self.backend);self.patch.start()
        self.config={'width':640,'height':480,'fps':20,'bitrate':800000}
        self.client=TestClient(TestServer(video.make_app(self.config,self.base)))
        await self.client.start_server()
    async def asyncTearDown(self):
        await self.client.close();self.patch.stop();self.temp.cleanup()
    async def test_release_is_consistent_and_not_changed_during_partial_staging(self):
        response=await self.client.get('/api/ui-version');version=(await response.json())['version']
        self.assertRegex(version,r'^[a-f0-9]{64}$')
        (self.base/'site/video.js').write_text('staging not yet complete')
        response=await self.client.get('/video.html')
        self.assertIn(version,await response.text());self.assertEqual(response.headers['Cache-Control'],'no-store')
        self.assertEqual(response.headers['X-LCH-UI-Version'],version)
        response=await self.client.get('/video.js');self.assertNotIn('staging',await response.text())
        response=await self.client.get('/jsqr.js');self.assertEqual(response.status,200);self.assertEqual(response.headers['X-LCH-UI-Version'],version)
        response=await self.client.get('/api/ui-version');self.assertEqual((await response.json())['version'],version)
        second=TestClient(TestServer(video.make_app(self.config.copy(),self.base)))
        await second.start_server()
        try:
            response=await second.get('/api/ui-version');self.assertNotEqual((await response.json())['version'],version)
        finally:await second.close()
    async def test_open_legacy_camera_reloads_once_without_changing_settings_or_consent(self):
        response=await self.client.get('/api/streams');settings=(await response.json())['settings']
        response=await self.client.get('/api/audio/cam-pilot');legacy=await response.json()
        self.assertEqual(int(legacy['settings']['bitrate']),settings['bitrate'])
        self.assertIsInstance(legacy['settings']['bitrate'],str)
        self.assertFalse(legacy['allowed']);self.assertEqual(self.config['bitrate'],800000)
        response=await self.client.get('/api/ui-version');version=(await response.json())['version']
        response=await self.client.get('/api/audio/cam-pilot',headers={'X-LCH-UI-Version':version})
        modern=await response.json();self.assertEqual(modern['settings'],settings)
        self.assertIsInstance(modern['settings']['bitrate'],int)
    async def test_incomplete_payload_cannot_advertise_release(self):
        (self.base/'site/updates.js').unlink()
        second=TestClient(TestServer(video.make_app(self.config.copy(),self.base)))
        await second.start_server()
        try:self.assertEqual((await second.get('/api/ui-version')).status,503)
        finally:await second.close()
