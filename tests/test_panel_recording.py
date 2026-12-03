# Copyright (C) 2026 LocalCamHub contributors; SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Gruppi, registrazione senza SDK, quota condivisa e riavvio senza logout."""
import asyncio
from copy import deepcopy
from datetime import datetime
import hashlib
import io
import logging
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from localcamhub_app.server import access_registry as access
from localcamhub_app.server import camera_archive
from localcamhub_app.cameras import stream_recordings
from localcamhub_app.server import video_engine
from localcamhub_app.cameras import sd_recordings as sd
from localcamhub_app.cameras import sd_recordings_sdk  # the DLL loader lives here; sd_recordings only re-exports it
import test_recordings as fixtures


def grouped():
    return {'tab':'custom','layout':'compact','selected':['cam-one','cam-two'],'featured':['cam-two'],
            'panel':{'active':'a','groups':[{'id':'a','name':'Ingresso','cameras':[{'name':'cam-one','size':1},{'name':'cam-two','size':4}]}]}}


class Panels(unittest.TestCase):
    def test_roundtrip_and_filter_do_not_mutate_or_leak_nested_channels(self):
        value=grouped();original=deepcopy(value)
        self.assertEqual(access.view_profile(value),value)
        filtered=access.filter_view(value,lambda name:name=='cam-one')
        self.assertEqual(filtered['panel']['groups'][0]['cameras'],[{'name':'cam-one','size':1}])
        self.assertEqual(filtered['featured'],[]);self.assertEqual(value,original)
    def test_standard_tab_frames_are_validated_and_filtered_with_profiles(self):
        value=grouped();value['tabs']={'all':[{'name':'cam-one','size':4},{'name':'cam-two','size':2}]}
        checked=access.view_profile(value);filtered=access.filter_view(checked,lambda n:n=='cam-one')
        self.assertEqual(filtered['tabs']['all'],[{'name':'cam-one','size':4}]);self.assertEqual(len(value['tabs']['all']),2)
        for tabs in ({'bad':[]},{'all':[{'name':'cam-one','size':3}]}):
            value['tabs']=tabs
            with self.assertRaises(access.AccessError):access.view_profile(value)
    def test_legacy_profiles_keep_their_exact_shape_and_bad_sizes_are_rejected(self):
        value=grouped();value.pop('panel');self.assertEqual(access.view_profile(value),value)
        for size in (True,0,3,'4'):
            value=grouped();value['panel']['groups'][0]['cameras'][0]['size']=size
            with self.assertRaises(access.AccessError):access.view_profile(value)


class SharedStorage(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.base=Path(self.temp.name)
        self.archive=camera_archive.Archive(self.base,lambda:{})
        self.archive.save({'directory':str(self.base/'archive'),'max_gb':1})
        self.root=self.archive.prepare_directory(self.archive.config)
    def tearDown(self):self.archive.close();self.temp.cleanup()
    def test_defaults_and_persistence_do_not_enable_recording_implicitly(self):
        self.assertFalse(self.archive.config['live_enabled'])
        self.archive.save({'live_enabled':True,'live_format':'mkv','live_cameras':['cam-ip-test-1']})
        restored=camera_archive.Archive(self.base,lambda:{})
        self.assertTrue(restored.config['live_enabled']);self.assertFalse(restored.config['enabled']);self.assertEqual(restored.config['live_format'],'mkv')
        with self.assertRaises(camera_archive.ArchiveError):self.archive.save({'live_format':'../../bad'})
    def test_sd_and_live_reservations_have_independent_limits_and_keep_path_checks(self):
        a='a'*64;b='b'*64
        self.archive.save({'live_max_gb':1})
        self.archive.reserve_space(self.root,a,700*1024**2)
        second=self.archive.reserve_space(self.root,b,700*1024**2,kind='live')
        self.assertEqual(second,700*1024**2)
        self.assertGreater(sum(self.archive.reservations.values()),1024**3)
        third=self.archive.reserve_space(self.root,'c'*64,700*1024**2)
        self.assertLess(third,700*1024**2)
        self.assertLessEqual(self.archive.reserved('sd'),1024**3)
        self.assertLessEqual(self.archive.reserved('live'),1024**3)
        with self.assertRaises(camera_archive.ArchiveError):self.archive.check_space(b,second+1)
        for relative in ('../outside.mkv','one/20261023/'+a+'.exe'):
            with self.assertRaises(camera_archive.ArchiveError):self.archive.owned_path(self.root,relative)
    def test_rotation_uses_one_chronology_for_both_formats_and_keeps_foreign_files(self):
        with self.archive.database() as db:
            for number,format in enumerate(('mp4','mkv','mp4')):
                ident=hashlib.sha256(str(number).encode()).hexdigest();relative='one/20261023/'+ident+'.'+format
                path=self.archive.owned_path(self.root,relative);path.parent.mkdir(parents=True,exist_ok=True);path.write_bytes(b'x'*100)
                db.execute('INSERT INTO files VALUES (?,?,?,?,?,?,0)',(ident,'one',f'2026-10-23T09:0{number}:00Z','end',relative,100))
            (self.root/'keep.txt').write_bytes(b'x'*50);db.commit();self.archive.make_room(db,self.root,200)
            self.assertEqual(db.execute('SELECT path FROM files WHERE removed=0').fetchone()[0].split('.')[-1],'mp4')
            self.assertTrue((self.root/'keep.txt').exists())
    def test_cleanup_removes_owned_stale_parts_and_preserves_active_and_foreign_files(self):
        paths=[]
        for ident in ('e'*64,'f'*64):
            p=self.archive.owned_path(self.root,'one/20261023/'+ident+'.mp4').with_suffix('.capture.part');p.parent.mkdir(parents=True,exist_ok=True);p.write_bytes(b'x'*100);paths.append(p)
        foreign=paths[0].parent/'unmanaged.part';foreign.write_bytes(b'keep')
        self.archive.reservations['f'*64]=1024
        self.archive.prepare_directory(self.archive.config,cleanup=True)
        self.assertFalse(paths[0].exists());self.assertTrue(paths[1].exists());self.assertTrue(foreign.exists())
    def test_finalized_live_file_is_catalogued_and_in_progress_bytes_are_reserved(self):
        ident='c'*64;relative='one/20261023/'+ident+'.mkv';target=self.archive.owned_path(self.root,relative);target.parent.mkdir(parents=True)
        self.archive.reserve_space(self.root,ident,2*1024**2,kind='live');temp=target.with_suffix('.capture.part');temp.write_bytes(b'x'*3000)
        with self.archive.database() as db:
            self.assertEqual(self.archive.usage(db,self.root),0)
            self.archive.finish_file(db,self.root,ident,'one','2026-10-23T09:00:00Z','2026-10-23T09:01:00Z',temp,relative,3000,1)
            self.assertEqual(self.archive.usage(db,self.root),3000)
            self.assertEqual(db.execute('SELECT lens,format FROM live_files').fetchone(),('1','mkv'))
        self.assertFalse(self.archive.reservations)


class Routes(unittest.IsolatedAsyncioTestCase):
    asyncSetUp=fixtures.Routes.asyncSetUp
    asyncTearDown=fixtures.Routes.asyncTearDown
    async def test_local_catalog_and_original_download_do_not_call_the_sdk(self):
        archive=self.client.server.app['recording_archive'];root=self.base/'archive';archive.save({'directory':str(root)})
        root=archive.prepare_directory(archive.config);ident='d'*64;relative='test/20261019/'+ident+'.mkv';path=archive.owned_path(root,relative);path.parent.mkdir(parents=True);path.write_bytes(b'local-video'*300)
        with archive.database() as db:
            db.execute('INSERT INTO files VALUES (?,?,?,?,?,?,0)',(ident,'test','2026-10-19T09:00:00Z','2026-10-19T09:01:00Z',relative,path.stat().st_size));db.execute('INSERT INTO live_files VALUES (?,?,?)',(ident,'1','mkv'))
        with patch.object(sd_recordings_sdk,'library',side_effect=AssertionError('SDK must not load')):
            response=await self.client.get('/api/ip-events/test?source=server&start=2026-10-19T00:00:00Z&end=2026-10-20T00:00:00Z');data=await response.json();self.assertEqual(data['result']['items'][0]['source'],'Diretta');self.assertNotIn('path',str(data))
            response=await self.client.post('/api/ip-event-media',json={'id':ident,'preview':False},headers=self.origin);job=await response.json();self.assertEqual(job['state'],'ready');self.assertTrue(job['result']['url'].endswith('.mkv'))
            response=await self.client.get(job['result']['url']+'?download=1');self.assertEqual(await response.read(),path.read_bytes())
            self.assertIn('.mkv',response.headers['Content-Disposition'])
        with patch.object(fixtures.video.web.Request,'remote',new=property(lambda self:'192.168.1.99')):
            self.assertEqual((await self.client.get(job['result']['url'])).status,403)
    async def test_engine_restart_requires_server_and_origin_and_preserves_registry(self):
        app=self.client.server.app;registry=app['access_service'].registry
        self.assertEqual((await self.client.post('/api/video-engine/restart',json={})).status,403)
        response=await self.client.post('/api/video-engine/restart',json={},headers=self.origin)
        self.assertEqual(response.status,202);self.assertTrue(app['engine_restart'].is_set());self.assertIs(app['access_service'].registry,registry)
    async def test_port_configuration_checks_origin_conflicts_and_hot_reload(self):
        self.assertEqual((await self.client.post('/api/video-network',json={'ports':{'api_port':19997}})).status,403)
        with patch.object(video_engine,'available',return_value=False):
            self.assertEqual((await self.client.post('/api/video-network',json={'ports':{'api_port':19997}},headers=self.origin)).status,400)
        with patch.object(video_engine,'available',return_value=True):
            response=await self.client.post('/api/video-network',json={'ports':{'api_port':19997}},headers=self.origin)
        self.assertEqual(response.status,200);data=await response.json();self.assertEqual(data['active']['api_port'],19997)
        app=self.client.server.app;self.assertEqual(app['camera_feeds'].config['api_port'],19997)
        saved=__import__('json').loads(app['network_config_path'].read_text());saved['webrtc_port']=18889;app['network_config_path'].write_text(__import__('json').dumps(saved))
        await video_engine.refresh_network(app,self.base,app['config']);self.assertEqual(app['config']['webrtc_port'],18889)


class Processes(unittest.IsolatedAsyncioTestCase):
    async def test_custom_ports_validation_and_free_port_selection(self):
        with patch.object(video_engine,'available',side_effect=lambda host,port,udp=False:port not in (8889,9997)):
            p=video_engine.choose_internal({})
        self.assertEqual(p['webrtc_port'],18889);self.assertEqual(p['api_port'],19997);self.assertEqual(p['port'],9443)
        with patch.object(video_engine,'available',side_effect=lambda host,port,udp=False:port!=8189):
            chosen=video_engine.choose_internal({'ip':'127.0.0.1'},include_rtc=True)
        self.assertEqual(chosen['rtc_port'],18189);self.assertEqual(chosen['port'],9443)
        for bad in ({'port':True},{'port':80},{'api_port':8889}):
            with self.assertRaises(ValueError):video_engine.ports(bad)
        self.assertEqual(video_engine.http({'api_port':19997},'api_port'),'http://127.0.0.1:19997')
        with tempfile.TemporaryDirectory() as folder:
            video_engine.write_config(folder,{'ip':'127.0.0.1',**p})
            config=(Path(folder)/'mediamtx.yml').read_text()
            self.assertIn('webrtcAddress: 127.0.0.1:18889',config);self.assertIn('apiAddress: 127.0.0.1:19997',config)
    async def test_engine_restart_only_replaces_the_child_and_preserves_policies(self):
        processes=[]
        class Process:
            def __init__(self,*args,**kwargs):self.pid=len(processes)+1;self.stdout=io.BytesIO();self.code=None;processes.append(self)
            def poll(self):return self.code
            def terminate(self):self.code=0
            def wait(self,timeout):return self.code
        engine=video_engine.Engine(Path('unused'),logging.getLogger('fixture'),lambda line:line,Process)
        with patch.object(engine.job,'assign'),patch.object(video_engine,'remove_stale_engine',return_value=1) as recover:
            self.assertTrue(await engine.step());self.assertTrue(await engine.step(True));self.assertEqual(len(processes),2);self.assertEqual(processes[0].poll(),0);await engine.close();recover.assert_called_once_with(Path('unused'))
        app={'pending_publish':{'old':1},'active_audio':{'old'},'publish_sessions':{'old':1},'audio_allowed':{'kept'},'access_service':object()};identity=app['access_service'];video_engine.reset_sessions(app);self.assertIs(app['access_service'],identity);self.assertEqual(app['audio_allowed'],{'kept'});self.assertFalse(app['publish_sessions'])
    async def test_recording_command_is_sdk_free_video_only_and_bounded(self):
        channel=next(iter(fixtures.ip_cameras.channels({'test':fixtures.ROW}).values()))
        for format in ('mp4','mkv'):
            args=stream_recordings.command('ffmpeg.exe',channel,format,8*1024**2)
            self.assertIn('-an',args);self.assertIn('-fs',args);self.assertEqual(args[-1],'pipe:1');self.assertNotIn('HCNetSDK',str(args))
