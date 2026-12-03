"""Motion decisions with generated frames and disposable owned archives only."""
import asyncio
from contextlib import closing
from datetime import datetime, timedelta, timezone
import hashlib
import os
from pathlib import Path
import sqlite3
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from localcamhub_app.server import camera_archive as ca
from localcamhub_app.server import motion_recording as mr
from localcamhub_app.cameras import sd_recordings as sd
from localcamhub_app.cameras import sd_recordings_sdk  # the DLL loader lives here; sd_recordings only re-exports it


NAME='cam-ip-fixture-1'
ORIGIN=datetime(2026,1,1,tzinfo=timezone.utc)


class Configuration(unittest.TestCase):
    def test_disabled_defaults_validation_and_ini_roundtrip(self):
        self.assertEqual(ca.normalize({})['live_motion_cameras'],[])
        for body in ({'live_motion_cameras':[NAME,NAME]}, {'live_motion_cameras':['../bad']},
                     {'live_motion_sensitivity':0},{'live_motion_sensitivity':True},
                     {'live_motion_padding':121},{'live_motion_padding':-1}):
            with self.assertRaises(ca.ArchiveError):ca.normalize(body)
        with tempfile.TemporaryDirectory() as folder:
            archive=ca.Archive(folder,lambda:{})
            archive.save({'live_motion_cameras':[NAME],'live_motion_sensitivity':80,'live_motion_padding':120})
            restored=ca.Archive(folder,lambda:{})
            self.assertEqual(restored.config,archive.config)
            self.assertFalse(restored.config['live_enabled'])
            revision=archive.motion_revision
            archive.save({'max_gb':50})
            self.assertEqual(archive.motion_revision,revision)
            archive.save({'live_motion_cameras':[]})
            self.assertEqual(archive.motion_revision,revision+1)

    def test_pixel_threshold_is_sensitive_and_invalid_frames_fail(self):
        still=bytes(mr.FRAME_BYTES)
        self.assertFalse(mr.changed(still,still,60))
        changed=bytes([255])*400+still[400:]
        self.assertTrue(mr.changed(still,changed,60))
        noise=bytes([2])*mr.FRAME_BYTES
        self.assertFalse(mr.changed(still,noise,60))
        with self.assertRaises(ValueError):mr.changed(b'',still,60)


class Optimizing(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup)
        self.base=Path(self.temp.name);self.root=self.base/'archive'
        self.archive=ca.Archive(self.base,lambda:{})
        self.archive.save({'directory':str(self.root),'live_motion_cameras':[NAME]})
        self.archive.prepare_directory(self.archive.config)
        self.now=0
        self.outcome=mr.Analysis(False,bytes(mr.FRAME_BYTES),bytes(mr.FRAME_BYTES))
        async def detector(*args):return self.outcome
        self.optimizer=mr.Optimizer(self.archive,detector,lambda:self.now)
        self.addCleanup(self.archive.close)

    def file(self,index,*,live=True,ext='mp4',start=None):
        ident=hashlib.sha256(str(index).encode()).hexdigest()
        relative='fixture/20260101/'+ident+'.'+ext
        path=self.archive.owned_path(self.root,relative);path.parent.mkdir(parents=True,exist_ok=True)
        path.write_bytes(b'x'*1024)
        start=ORIGIN+timedelta(seconds=index*60) if start is None else start
        end=start+timedelta(seconds=60)
        with self.archive.database() as db:
            db.execute('INSERT INTO files VALUES (?,?,?,?,?,?,0)',(ident,'fixture',sd.stamp(start),sd.stamp(end),relative,1024))
            if live:db.execute('INSERT INTO live_files VALUES (?,?,?)',(ident,'1',ext))
        lease=self.archive.acquire_read_lease(ident)
        return ident,path,start,end,lease

    async def process(self,index,**kwargs):
        values=self.file(index,**kwargs)
        ident,path,start,end,lease=values
        self.optimizer.submit(NAME,ident,sd.stamp(start),sd.stamp(end),lease)
        await self.optimizer.process(self.optimizer.queue.get_nowait())
        self.optimizer.queue.task_done()
        return values

    async def test_static_needs_future_and_grace_then_only_new_live_is_removed(self):
        old=self.file(-1);self.archive.release_read_lease(old[-1])
        sdfile=self.file(90,live=False);self.archive.release_read_lease(sdfile[-1])
        jpg=self.file(91,live=False,ext='jpg');self.archive.release_read_lease(jpg[-1])
        first=await self.process(0)
        self.now=60;second=await self.process(1)
        self.assertTrue(first[1].exists())
        self.now=91;await self.optimizer.settle()
        self.assertFalse(first[1].exists());self.assertTrue(second[1].exists())
        self.assertTrue(old[1].exists());self.assertTrue(sdfile[1].exists());self.assertTrue(jpg[1].exists())
        self.assertEqual(self.optimizer.stats['removed'],1)

    async def test_motion_protects_neighbours_without_propagating_forever(self):
        first=await self.process(0)
        self.now=60;self.outcome=mr.Analysis(True);moving=await self.process(1)
        self.now=120;self.outcome=mr.Analysis(False,bytes(mr.FRAME_BYTES),bytes(mr.FRAME_BYTES));after=await self.process(2)
        self.now=180;quiet=await self.process(3)
        self.now=240;await self.process(4)
        self.assertTrue(first[1].exists());self.assertTrue(moving[1].exists());self.assertTrue(after[1].exists())
        self.now=275;await self.optimizer.settle()
        self.assertFalse(quiet[1].exists())

    async def test_boundary_change_protects_both_segments(self):
        first=await self.process(0)
        self.now=60;white=bytes([255])*mr.FRAME_BYTES
        self.outcome=mr.Analysis(False,white,white);second=await self.process(1)
        self.now=180;await self.optimizer.settle()
        self.assertTrue(first[1].exists());self.assertTrue(second[1].exists())

    async def test_decode_unknown_and_gap_keep_neighbours(self):
        first=await self.process(0)
        self.now=60;self.outcome=mr.Analysis(None);unknown=await self.process(1)
        self.now=120;self.outcome=mr.Analysis(False,bytes(mr.FRAME_BYTES),bytes(mr.FRAME_BYTES))
        gap=await self.process(3)
        self.now=400;await self.optimizer.settle()
        self.assertTrue(first[1].exists());self.assertTrue(unknown[1].exists());self.assertTrue(gap[1].exists())

    async def test_disabled_mid_analysis_or_changed_policy_keeps_old_segment(self):
        first=await self.process(0)
        self.archive.save({'live_motion_sensitivity':70})
        self.now=120;await self.process(1)
        self.assertTrue(first[1].exists());self.assertNotIn(first[-1],self.archive.read_leases)

    async def test_queue_full_releases_lease_and_keeps_video(self):
        for index in range(9):
            ident,path,start,end,lease=self.file(index)
            accepted=self.optimizer.submit(NAME,ident,sd.stamp(start),sd.stamp(end),lease)
        self.assertFalse(accepted);self.assertTrue(path.exists());self.assertNotIn(lease,self.archive.read_leases)

    async def test_long_padding_unknown_gap_protects_earlier_static_segment(self):
        self.archive.save({'live_motion_padding':120})
        first=await self.process(0)
        self.now=60;await self.process(1)
        self.now=180;await self.process(3)  # omitted segment2 might contain motion
        self.now=240;await self.process(4)
        self.now=301;await self.optimizer.settle()
        self.assertTrue(first[1].exists())

    async def test_transient_prune_error_keeps_video_and_worker_can_continue(self):
        first=await self.process(0)
        self.now=60;await self.process(1)
        self.now=91
        with patch.object(self.archive,'prune_motion_file',side_effect=OSError('fixture')):
            await self.optimizer.settle()
        self.assertTrue(first[1].exists());self.assertEqual(self.optimizer.stats['errors'],1)
        self.now=120;await self.process(2)
        self.now=181;await self.optimizer.settle()
        self.assertEqual(self.optimizer.stats['processed'],3)

    async def test_shutdown_releases_pending_and_queued_without_deletion(self):
        first=await self.process(0)
        ident,path,start,end,lease=self.file(1)
        self.optimizer.submit(NAME,ident,sd.stamp(start),sd.stamp(end),lease)
        self.optimizer.closed=True
        await self.optimizer.run()
        self.assertFalse(self.archive.read_leases);self.assertTrue(first[1].exists());self.assertTrue(path.exists())

    async def test_readers_other_leases_plate_events_and_corrupt_db_prevent_pruning(self):
        ident,path,start,end,lease=self.file(0)
        def prune():return self.archive.prune_motion_file(ident,lease,self.archive.motion_revision,NAME,15)
        extra=self.archive.acquire_read_lease(ident)
        self.assertEqual(prune(),0);self.archive.release_read_lease(extra)
        with self.archive.reading(ident):self.assertEqual(prune(),0)
        database=self.base/'plate_events.sqlite3'
        with closing(sqlite3.connect(database)) as db, db:
            db.execute('CREATE TABLE plates(id TEXT,camera TEXT,time TEXT)')
            db.execute('CREATE TABLE plate_media(id TEXT,lens TEXT)')
            db.execute('INSERT INTO plates VALUES (?,?,?)',('fake','fixture',sd.stamp(start+timedelta(seconds=20))))
        self.assertEqual(prune(),0)
        with closing(sqlite3.connect(database)) as db, db:
            db.execute('UPDATE plates SET time=?',(start.isoformat(),))
        self.assertEqual(self.archive.prune_motion_file(ident,lease,self.archive.motion_revision,NAME,0),0)
        with closing(sqlite3.connect(database)) as db, db:db.execute('DELETE FROM plates');db.execute('DROP TABLE plate_media')
        self.assertEqual(prune(),0);self.assertTrue(path.exists())

    async def test_no_motion_delete_can_target_sd_snapshot_foreign_path_or_wrong_camera(self):
        for index,kwargs in [(1,{'live':False}),(2,{'live':False,'ext':'jpg'})]:
            ident,path,_,_,lease=self.file(index,**kwargs)
            self.assertEqual(self.archive.prune_motion_file(ident,lease,self.archive.motion_revision,NAME,0),0)
            self.assertTrue(path.exists())
        ident,path,_,_,lease=self.file(3)
        self.archive.save({'live_motion_cameras':[NAME,'cam-ip-other-1']})
        self.assertEqual(self.archive.prune_motion_file(ident,lease,self.archive.motion_revision,'cam-ip-other-1',0),0)
        with self.archive.database() as db:db.execute('UPDATE files SET path=? WHERE id=?',('../outside.mp4',ident))
        with self.assertRaises(ca.ArchiveError):self.archive.prune_motion_file(ident,lease,self.archive.motion_revision,NAME,0)
        self.assertTrue(path.exists())


class Decode(unittest.IsolatedAsyncioTestCase):
    async def test_invalid_duration_cannot_launch_decoder(self):
        with patch.object(asyncio,'create_subprocess_exec',side_effect=AssertionError('decoder forbidden')):
            for duration in (0,3,100):self.assertIsNone((await mr.analyse('unused','unused',duration,60)).motion)

    @unittest.skipUnless(os.environ.get('LOCALCAMHUB_MOTION_FFMPEG'),'explicit local synthetic FFmpeg test')
    async def test_actual_ffmpeg_static_moving_and_broken_generated_videos(self):
        binary=Path(os.environ['LOCALCAMHUB_MOTION_FFMPEG'])
        with tempfile.TemporaryDirectory() as folder:
            base=Path(folder)
            for name,source in [('static','color=c=gray:s=320x180:r=10:d=8'),
                                ('moving','testsrc2=s=320x180:r=10:d=8')]:
                target=base/(name+'.mp4')
                command=[str(binary),'-nostdin','-hide_banner','-loglevel','error','-f','lavfi','-i',source,'-an','-c:v','libx264','-threads','1','-pix_fmt','yuv420p','-y',str(target)]
                await asyncio.to_thread(subprocess.run,command,check=True,capture_output=True,timeout=20)
            with patch.object(sd_recordings_sdk,'library',side_effect=AssertionError('SDK forbidden')):
                self.assertIs((await mr.analyse(binary,base/'static.mp4',8,60)).motion,False)
                self.assertIs((await mr.analyse(binary,base/'moving.mp4',8,60)).motion,True)
                (base/'broken.mp4').write_bytes((base/'static.mp4').read_bytes()[:300])
                self.assertIsNone((await mr.analyse(binary,base/'broken.mp4',8,60)).motion)
                self.assertIsNone((await mr.analyse(binary,base/'static.mp4',60,60)).motion)


if __name__=='__main__':unittest.main()
