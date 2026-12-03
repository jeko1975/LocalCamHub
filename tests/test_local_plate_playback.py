"""Synthetic local preview and SD serialization checks; never executes FFmpeg."""
import asyncio
from datetime import datetime,timezone,timedelta
from pathlib import Path
import threading
import os
import unittest
from unittest.mock import patch,MagicMock
from localcamhub_app.server import camera_archive
from localcamhub_app.server import recording_routes
import test_plate_groups as fixtures


class Playback(unittest.IsolatedAsyncioTestCase):
    asyncSetUp=fixtures.Groups.asyncSetUp
    asyncTearDown=fixtures.Groups.asyncTearDown
    grant=fixtures.Groups.grant
    reset=fixtures.Groups.reset
    event=fixtures.Groups.event
    video=fixtures.Groups.video
    async def reference(self,ident):
        response=await self.client.post('/api/plate-events/'+ident+'/video',json={},headers=self.origin)
        self.assertEqual(response.status,200);return await response.json()
    async def prepare(self,reference):
        response=await self.client.post('/api/ip-event-media',json={'id':reference['id'],'preview':True},headers=self.origin)
        self.assertIn(response.status,(200,202));return await response.json()
    async def ready(self,job):
        for _ in range(300):
            data=await (await self.client.get('/api/ip-event-jobs/'+job['id'])).json()
            if data['state'] not in ('queued','running'):return data
            await asyncio.sleep(.01)
        self.fail('Synthetic job did not finish within 3 seconds')
    async def test_local_preview_finishes_under_sd_lock_and_lease_prevents_rotation(self):
        self.reset();event,stamp=self.event(1);source=self.video(700,'test',stamp);archive=self.plates.archive
        reference=await self.reference(event);observed=[]
        async def preview(binary,path,target,budget,stop):
            self.assertIn(source.stem,archive.read_leases.values())
            with archive.database() as db:
                with self.assertRaises(camera_archive.ArchiveError):archive.make_room(db,Path(archive.config['directory']),0,kind='sd')
            self.assertTrue(source.exists());observed.append(path);target.write_bytes(b'synthetic-compatible-video')
        archive.transfer.acquire()
        try:
            with patch.object(recording_routes.stream_recordings,'preview',preview):
                result=await self.ready(await self.prepare(reference))
            self.assertEqual(result['state'],'ready');self.assertEqual(observed,[source]);self.assertTrue(archive.transfer.locked())
            self.assertEqual(archive.read_leases,{})
            self.assertEqual((await self.client.get(result['result']['url'])).status,200)
            self.grant(False);self.assertEqual((await self.client.get(result['result']['url'])).status,403)
        finally:archive.transfer.release()
    async def test_sd_search_and_download_still_wait_for_camera_transfer_lock(self):
        self.reset();archive=self.plates.archive;now=datetime.now(timezone.utc)-timedelta(minutes=5)
        start=now-timedelta(minutes=1);end=now+timedelta(minutes=1)
        item={'id':'synthetic-native','token':'NativeRecording_1','start':start.isoformat(),'end':end.isoformat()}
        device=MagicMock();device.return_value.discover.return_value.list_events.return_value=[item]
        def download(row,event,target,*args,**kwargs):target.write_bytes(b'synthetic-sd-video')
        with patch.object(recording_routes.sd,'Device',device),patch.object(recording_routes.sd,'download',side_effect=download) as download_mock:
            archive.transfer.acquire()
            try:
                response=await self.client.get('/api/ip-events/test',params={'plate':'1','start':start.isoformat(),'end':end.isoformat()});search=await response.json()
                await asyncio.sleep(.04);self.assertEqual((await (await self.client.get('/api/ip-event-jobs/'+search['id'])).json())['state'],'queued');device.assert_not_called()
            finally:archive.transfer.release()
            found=await self.ready(search);reference=found['result']['items'][0]
            archive.transfer.acquire()
            try:
                job=await self.prepare(reference);await asyncio.sleep(.04)
                self.assertEqual((await (await self.client.get('/api/ip-event-jobs/'+job['id'])).json())['state'],'queued');download_mock.assert_not_called()
            finally:archive.transfer.release()
            self.assertEqual((await self.ready(job))['state'],'ready');download_mock.assert_called_once()
    async def test_local_previews_are_cpu_serial_and_cancellation_drains_active_thread(self):
        self.reset();a,first=self.event(1);b,second=self.event(2,age=10)
        self.video(701,'test',first);self.video(702,'test',second)
        archive=self.plates.archive;release=threading.Event();entered=threading.Event();lock=threading.Lock();active=[0];peak=[0]
        async def preview(binary,path,target,budget,stop):
            with lock:active[0]+=1;peak[0]=max(peak[0],active[0])
            entered.set()
            try:
                while not release.is_set():await asyncio.sleep(.005)
                target.write_bytes(b'synthetic-video')
            finally:
                with lock:active[0]-=1
        with patch.object(recording_routes.stream_recordings,'preview',preview):
            job=await self.prepare(await self.reference(a))
            self.assertTrue(await asyncio.to_thread(entered.wait,2))
            other=await self.prepare(await self.reference(b));await asyncio.sleep(.03)
            self.assertEqual(peak[0],1);self.assertEqual((await (await self.client.get('/api/ip-event-jobs/'+other['id'])).json())['state'],'queued')
            matches=[task for task in asyncio.all_tasks() if task.get_coro().__qualname__.endswith('launch.<locals>.run') and task.get_coro().cr_frame and task.get_coro().cr_frame.f_locals.get('job',{}).get('id')==job['id']]
            self.assertEqual(len(matches),1);task=matches[0];task.cancel();await asyncio.sleep(.02);task.cancel();await asyncio.sleep(.02)
            self.assertFalse(task.done());self.assertTrue(archive.read_leases)
            release.set();await asyncio.gather(task,return_exceptions=True)
            self.assertEqual((await self.ready(other))['state'],'ready')
            self.assertEqual(archive.read_leases,{});self.assertEqual(peak[0],1)
    async def test_local_preview_and_manual_sd_download_share_one_cache_writer_and_budget(self):
        self.reset();event,stamp=self.event(1);self.video(703,'test',stamp)
        cache=self.base/'event-cache';cache.mkdir(exist_ok=True)
        seed=cache/('f'*32+'.mp4');seed.write_bytes(b'synthetic-seed')
        mib=1024**2;virtual={seed.name:200*mib};original_stat=Path.stat
        release=threading.Event();entered=threading.Event();guard=threading.Lock();active=[0];peak=[0];budgets=[]
        def stat(path,*args,**kwargs):
            real=original_stat(path,*args,**kwargs)
            if path.parent==cache and path.name in virtual:
                values=list(real);values[6]=virtual[path.name];return os.stat_result(values)
            return real
        def begin():
            with guard:active[0]+=1;peak[0]=max(peak[0],active[0])
        def end():
            with guard:active[0]-=1
        async def preview(binary,path,target,budget,stop):
            begin();entered.set()
            try:
                while not release.is_set():await asyncio.sleep(.005)
                virtual[target.name]=200*mib;virtual[target.with_suffix('.mp4').name]=200*mib
                target.write_bytes(b'synthetic-preview');budgets.append(('local',budget))
            finally:end()
        def download(row,event,target,binary,budget,*args,**kwargs):
            begin()
            try:
                budgets.append(('sd',budget));virtual[target.name]=64*mib;virtual[target.with_suffix('.mp4').name]=64*mib
                self.assertGreaterEqual(budget,64*mib);target.write_bytes(b'synthetic-sd')
            finally:end()
        now=datetime.now(timezone.utc)-timedelta(minutes=5);start=now-timedelta(minutes=1);finish=now+timedelta(minutes=1)
        native={'id':'synthetic-cache-native','token':'NativeRecording_1','start':start.isoformat(),'end':finish.isoformat()}
        device=MagicMock();device.return_value.discover.return_value.list_events.return_value=[native]
        with patch.object(Path,'stat',stat),patch.object(recording_routes.stream_recordings,'preview',preview),patch.object(recording_routes.sd,'Device',device),patch.object(recording_routes.sd,'download',side_effect=download) as download_mock:
            try:
                local=await self.prepare(await self.reference(event));self.assertTrue(await asyncio.to_thread(entered.wait,2))
                response=await self.client.get('/api/ip-events/test',params={'plate':'1','start':start.isoformat(),'end':finish.isoformat()})
                found=await self.ready(await response.json());self.assertEqual(found['state'],'ready')
                sd_job=await self.prepare(found['result']['items'][0]);await asyncio.sleep(.04)
                download_mock.assert_not_called();self.assertEqual(peak[0],1)
            finally:release.set()
            self.assertEqual((await self.ready(local))['state'],'ready');self.assertEqual((await self.ready(sd_job))['state'],'ready')
            self.assertEqual(budgets,[('local',256*mib),('sd',112*mib)])
            self.assertEqual(peak[0],1);self.assertLessEqual(sum(path.stat().st_size for path in cache.glob('*') if path.is_file()),512*mib)


if __name__=='__main__':unittest.main()
