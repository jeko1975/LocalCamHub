# Copyright (C) 2026 LocalCamHub contributors; SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Ingressi condivisi e percorso originale riservato al server; nessun hardware."""
import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
import tempfile
import unittest
from unittest.mock import AsyncMock,MagicMock,patch
from aiohttp.test_utils import TestClient,TestServer
from localcamhub_app.cameras import camera_feeds as feeds
from localcamhub_app.cameras import ip_cameras
from localcamhub_app.plates import plate_recognition as plates
from localcamhub_app.cameras import stream_recordings as recording
from localcamhub_app.server import video_engine
from localcamhub_app.server import video_server as video
from test_recordings import ROW
from test_video import Response


NAME='cam-ip-test-1'


class Commands(unittest.IsolatedAsyncioTestCase):
    async def test_one_original_source_is_shared_without_downscaling_or_credentials_in_consumers(self):
        channel=ip_cameras.channels({'test':ROW})[NAME];config={}
        self.assertEqual(feeds.source_name('cam-ip-'+'a'*48+'-12'),'source-ip-'+'a'*48+'-12')
        for invalid in ('cam-ip-'+'a'*49+'-1','cam-ip-test-1/other','cam-pilot','source-ip-test-1'):
            with self.assertRaises(ValueError):feeds.source_name(invalid)
        for mode in ('direct','compatible'):
            channel['row']={**ROW,'mode':mode}
            specs=feeds.path_specs(config,{NAME:channel})
            sources=[body for body,_ in specs.values() if body.get('source')==ip_cameras.source_url(channel)]
            self.assertEqual(len(sources),1)
            self.assertEqual(list(specs)[0],feeds.source_name(NAME))
            self.assertTrue(sources[0]['sourceOnDemand']);self.assertFalse(sources[0]['record'])
            expected='publisher' if mode=='compatible' else feeds.shared_url(config,NAME)
            self.assertEqual(specs[NAME][0]['source'],expected)
        archive=SimpleNamespace(stream_source=lambda name,ch:feeds.shared_url(config,name),config={'directory':'folder','live_format':'mp4'})
        source=recording.input_url(archive,NAME,channel)
        for format in ('mp4','mkv'):
            args=recording.command('ffmpeg.exe',channel,format,8*1024**2,source)
            self.assertEqual(args[args.index('-i')+1],source);self.assertNotIn(ROW['password'],str(args))
            self.assertIn('-fs',args);self.assertIn('-an',args)
            if format=='mkv':self.assertEqual(args[args.index('-c:v')+1],'copy')
        recorder=recording.Recorder(archive)
        try:
            previous=recorder.fingerprint(channel,NAME);config['rtsp_port']=28554
            self.assertNotEqual(previous,recorder.fingerprint(channel,NAME))
        finally:recorder.job.close()

    async def test_live_ocr_reads_original_local_source_and_keeps_1920_pixel_limit(self):
        channel=ip_cameras.channels({'test':ROW})[NAME]
        archive=SimpleNamespace(stream_source=lambda name,ch:feeds.shared_url({},name))
        service=SimpleNamespace(base=Path('unused'),config={'interval':1},archive=archive,job=MagicMock())
        process=SimpleNamespace(pid=123,returncode=0,stdout=SimpleNamespace(read=AsyncMock(side_effect=asyncio.CancelledError)),communicate=AsyncMock(return_value=(b'',b'')))
        with patch.object(plates.asyncio,'create_subprocess_exec',AsyncMock(return_value=process)) as start:
            with self.assertRaises(asyncio.CancelledError):await plates.Recognition.capture(service,NAME,channel)
        args=start.call_args.args
        self.assertEqual(args[args.index('-i')+1],feeds.shared_url({},NAME))
        self.assertIn('1920',args[args.index('-vf')+1]);self.assertNotIn('960',str(args))
        self.assertNotIn(ROW['password'],str(args))

    async def test_preview_uses_same_original_source_with_its_own_existing_quality_limits(self):
        channel=ip_cameras.channels({'test':ROW})[NAME]
        with tempfile.TemporaryDirectory() as folder:
            (Path(folder)/'ffmpeg.exe').touch();service=feeds.Feeds(folder);service.job=MagicMock()
            process=MagicMock();process._handle=1
            with patch.object(feeds.subprocess,'Popen',return_value=process) as start,patch('win32job.AssignProcessToJobObject'):
                service.start(NAME,channel)
            args=start.call_args.args[0]
            self.assertEqual(args[args.index('-i')+1],feeds.shared_url({},NAME))
            self.assertIn('960',args[args.index('-vf')+1]);self.assertNotIn(ROW['password'],str(args))
            service.close()


class Backend:
    def __init__(self):self.paths={};self.forwarded=0;self.writes=[]
    async def __aenter__(self):return self
    async def __aexit__(self,*args):pass
    def get(self,url):
        if '/global/' in url:return Response(200,{'rtsp':True,'rtspAddress':'127.0.0.1:18554','rtspTransports':['tcp']})
        if '/config/paths/' in url:return Response(200,{'items':[{'name':n} for n in self.paths]})
        return Response(200,{'items':[{'name':n,'ready':True,'readers':[]} for n in self.paths]})
    def post(self,url,json):
        name=url.rsplit('/',1)[1];self.paths[name]=json;self.writes.append(name);return Response(200)
    def delete(self,url):self.paths.pop(url.rsplit('/',1)[1],None);return Response(200)
    def request(self,*args,**kwargs):self.forwarded+=1;return Response(200)


class Gateway(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp=tempfile.TemporaryDirectory();self.base=Path(self.temp.name);self.backend=Backend()
        self.patch=patch.object(video.aiohttp,'ClientSession',return_value=self.backend);self.patch.start()
        self.rows=patch.object(ip_cameras,'load',return_value={'test':ROW});self.rows.start()
        self.app=video.make_app({'width':640,'height':480,'fps':10,'bitrate':450000},self.base)
        self.client=TestClient(TestServer(self.app));await self.client.start_server()
        for _ in range(20):
            if NAME in self.backend.paths:break
            await asyncio.sleep(.01)
    async def asyncTearDown(self):
        await self.client.close();self.rows.stop();self.patch.stop();self.temp.cleanup()

    async def test_server_wires_original_source_and_recovers_both_paths_after_engine_restart(self):
        raw=feeds.source_name(NAME)
        self.assertEqual(set(self.backend.paths),{raw,NAME})
        self.assertEqual(self.app['recording_archive'].stream_source(NAME,{}),feeds.shared_url(self.app['config'],NAME))
        self.assertEqual(self.backend.writes[:2],[raw,NAME])
        self.backend.paths.clear();self.backend.writes.clear()
        await asyncio.sleep(5.1)
        self.assertEqual(set(self.backend.paths),{raw,NAME});self.assertEqual(self.backend.writes,[raw,NAME])

    async def test_private_source_is_not_exposed_to_lan_clients_or_public_catalog(self):
        raw=feeds.source_name(NAME)
        with patch.object(video.web.Request,'remote',new=property(lambda request:'192.168.50.99')):
            for mode in ('whep','whip'):
                response=await self.client.post('/rtc/'+raw+'/'+mode,data=b'm=video 9 RTP/AVP 96\r\n')
                self.assertEqual(response.status,400)
            response=await self.client.delete('/rtc/'+raw+'/whep/session');self.assertEqual(response.status,400)
        self.assertEqual(self.backend.forwarded,0)
        self.app['access_service'].registry.data['web_require_login']=False
        data=await (await self.client.get('/api/streams')).json()
        self.assertNotIn(raw,json.dumps(data));self.assertNotIn(ROW['password'],json.dumps(data))
        video_engine.write_config(self.base,{'ip':'192.168.50.200'})
        config=(self.base/'mediamtx.yml').read_text()
        for setting in ('rtspAddress: 127.0.0.1:18554','webrtcAddress: 127.0.0.1:8889','apiAddress: 127.0.0.1:9997','hls: no','rtmp: no','srt: no','playback: no'):
            self.assertIn(setting,config)


if __name__=='__main__':unittest.main()
