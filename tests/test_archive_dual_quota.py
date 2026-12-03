"""Independent SD/live budgets with synthetic files and no device access."""
import asyncio
import configparser
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from localcamhub_app.server import camera_archive
from localcamhub_app.cameras import stream_recordings
import test_archive_media_retention as fixture

MiB=1024**2
GiB=1024**3

class DualQuota(unittest.TestCase):
    setUp=fixture.MediaRetention.setUp

    def file(self,name,extension,size,minute,kind='sd'):
        ident,path=fixture.MediaRetention.file(self,name,extension,size,minute)
        if kind=='live':
            with self.archive.database() as db:db.execute('INSERT INTO live_files VALUES (?,?,?)',(ident,'1',extension))
        return ident,path

    def test_legacy_ini_uses_existing_quota_as_live_default_and_then_persists_independently(self):
        parser=configparser.ConfigParser(interpolation=None)
        parser.read(self.archive.config_path,encoding='utf-8-sig')
        parser['archive']['max_gb']='50';parser.remove_option('archive','live_max_gb')
        with self.archive.config_path.open('w',encoding='utf-8-sig') as out:parser.write(out)
        restored=camera_archive.Archive(self.base,lambda:{})
        self.addCleanup(restored.close)
        self.assertEqual((restored.config['max_gb'],restored.config['live_max_gb']),(50,50))
        restored.save({'live_max_gb':25})
        again=camera_archive.Archive(self.base,lambda:{})
        self.addCleanup(again.close)
        self.assertEqual((again.config['max_gb'],again.config['live_max_gb']),(50,25))
        self.assertFalse(again.config['enabled']);self.assertFalse(again.config['live_enabled'])

    def test_live_rotation_never_removes_SD_video_or_history_image(self):
        _,sd=self.file('sd','mp4',100,0)
        _,jpg=self.file('history','jpg',20,1)
        _,old=self.file('old-live','mp4',100,2,'live')
        _,new=self.file('new-live','mkv',100,3,'live')
        with self.archive.database() as db:
            self.assertEqual(self.archive.make_room(db,self.root,100,kind='live'),100)
            self.assertEqual(self.archive.usage(db,self.root,'sd'),120)
            self.assertEqual(self.archive.usage(db,self.root),220)
        self.assertFalse(old.exists());self.assertTrue(new.exists())
        self.assertTrue(sd.exists());self.assertTrue(jpg.exists())

    def test_SD_rotation_never_removes_live_video_or_history_image(self):
        _,jpg=self.file('history','jpg',20,0)
        _,old=self.file('old-sd','mp4',100,1)
        _,new=self.file('new-sd','mkv',100,2)
        _,live=self.file('live','mp4',100,3,'live')
        with self.archive.database() as db:
            self.assertEqual(self.archive.make_room(db,self.root,120),120)
            self.assertEqual(self.archive.usage(db,self.root,'live'),100)
        self.assertFalse(old.exists());self.assertTrue(new.exists())
        self.assertTrue(live.exists());self.assertTrue(jpg.exists())

    def test_reservations_are_independent_and_release_does_not_touch_other_pool(self):
        self.archive.save({'max_gb':1,'live_max_gb':1})
        with patch.object(camera_archive.shutil,'disk_usage',return_value=SimpleNamespace(free=10*GiB)):
            sd=self.archive.reserve_space(self.root,'a'*64,700*MiB)
            live=self.archive.reserve_space(self.root,'b'*64,700*MiB,kind='live')
            last=self.archive.reserve_space(self.root,'c'*64,700*MiB)
        self.assertEqual((sd,live),(700*MiB,700*MiB));self.assertEqual(last,324*MiB)
        self.assertEqual(self.archive.reserved('sd'),GiB)
        self.assertEqual(self.archive.reserved('live'),700*MiB)
        self.archive.release_space('a'*64)
        self.assertNotIn('a'*64,self.archive.reservation_kinds)
        self.assertEqual(self.archive.reserved('live'),700*MiB)

    def test_global_disk_pressure_cannot_evict_other_pool(self):
        _,sd=self.file('sd','mp4',3*MiB,0)
        live_id,live=self.file('protected-live','mp4',MiB,1,'live')
        lease=self.archive.acquire_read_lease(live_id)
        try:
            with patch.object(camera_archive.shutil,'disk_usage',return_value=SimpleNamespace(free=64*MiB+MiB//2)):
                with self.assertRaises(camera_archive.ArchiveError):
                    self.archive.reserve_space(self.root,'new-live',2*MiB,kind='live')
            self.assertTrue(sd.exists());self.assertTrue(live.exists())
            self.assertNotIn('new-live',self.archive.reservations)
        finally:self.archive.release_read_lease(lease)

    def test_inflight_part_stays_reserved_then_is_published_only_in_live_pool(self):
        ident='d'*64
        target=self.archive.owned_path(self.root,'fixture/20261017/'+ident+'.mp4')
        target.parent.mkdir(parents=True,exist_ok=True)
        with patch.object(camera_archive.shutil,'disk_usage',return_value=SimpleNamespace(free=10*GiB)):
            self.archive.reserve_space(self.root,ident,2*MiB,kind='live')
        temp=target.with_suffix('.capture.part');temp.write_bytes(bytes(MiB))
        with self.archive.database() as db:
            self.assertEqual(self.archive._usage(db,self.root),{'all':0,'sd':0,'live':0,'pending':MiB})
            with patch.object(self.archive,'_usage',wraps=self.archive._usage) as scans:
                self.archive.finish_file(db,self.root,ident,'fixture','2026-10-17T00:00:00Z','2026-10-17T00:01:00Z',temp,target.relative_to(self.root).as_posix(),MiB,1)
            self.assertEqual(scans.call_count,1)
            self.assertEqual(self.archive.usage(db,self.root,'sd'),0)
            self.assertEqual(self.archive.usage(db,self.root,'live'),MiB)
        self.assertTrue(target.exists());self.assertFalse(temp.exists())
        self.assertEqual(self.archive.reservations,{})
        self.assertEqual(self.archive.reservation_kinds,{})

    def test_publication_rejects_wrong_pool_without_losing_reservation_or_partial(self):
        ident='e'*64;target=self.archive.owned_path(self.root,'fixture/20261017/'+ident+'.mp4')
        target.parent.mkdir(parents=True,exist_ok=True)
        with patch.object(camera_archive.shutil,'disk_usage',return_value=SimpleNamespace(free=10*GiB)):
            self.archive.reserve_space(self.root,ident,2*MiB,kind='live')
        temp=target.with_suffix('.capture.part');temp.write_bytes(bytes(100))
        with self.archive.database() as db:
            with self.assertRaises(camera_archive.ArchiveError):
                self.archive.finish_file(db,self.root,ident,'fixture','start','end',temp,target.relative_to(self.root).as_posix(),100)
            self.assertEqual(db.execute('SELECT COUNT(*) FROM files').fetchone()[0],0)
        self.assertTrue(temp.exists());self.assertFalse(target.exists())
        self.assertEqual(self.archive.reservation_kinds[ident],'live')
        self.archive.release_space(ident)

    def test_lowering_one_quota_does_not_charge_other_pool_reservations(self):
        self.archive.save({'max_gb':2,'live_max_gb':2})
        self.archive.reservations['live']=1500*MiB
        self.archive.reservation_kinds['live']='live'
        self.archive.save({'max_gb':1})
        self.assertEqual(self.archive.config['max_gb'],1)
        with self.assertRaises(camera_archive.ArchiveError):self.archive.save({'live_max_gb':1})
        self.assertEqual(self.archive.config['live_max_gb'],2)

    def test_foreign_content_counts_conservatively_in_both_pools_but_is_never_deleted(self):
        _,sd=self.file('sd','mp4',100,0)
        _,jpg=self.file('history','jpg',20,1)
        _,live=self.file('live','mp4',100,2,'live')
        foreign=self.root/'keep.txt';foreign.write_bytes(bytes(50))
        with self.archive.database() as db:
            self.assertEqual((self.archive.usage(db,self.root,'sd'),self.archive.usage(db,self.root,'live'),self.archive.usage(db,self.root)),(170,150,270))
            with self.assertRaises(camera_archive.ArchiveError):self.archive.make_room(db,self.root,60)
        self.assertFalse(sd.exists());self.assertTrue(jpg.exists())
        self.assertTrue(live.exists());self.assertTrue(foreign.exists())

    def test_separate_limit_validation_and_invalid_pool_fail_closed(self):
        for value in (0,100001,True,None):
            with self.subTest(value=value),self.assertRaises(camera_archive.ArchiveError):camera_archive.normalize({'live_max_gb':value})
        self.assertEqual(camera_archive.normalize({'max_gb':37})['live_max_gb'],37)
        with self.assertRaises(camera_archive.ArchiveError):self.archive.reserve_space(self.root,'new',2*MiB,kind='foreign')
        self.assertEqual(self.archive.reservations,{})


class RecorderPool(unittest.IsolatedAsyncioTestCase):
    setUp=fixture.MediaRetention.setUp

    async def test_recorder_requests_live_reservation_before_starting_any_process(self):
        recorder=stream_recordings.Recorder(self.archive)
        self.addCleanup(recorder.job.close)
        (self.base/'ffmpeg.exe').write_bytes(b'never executed')
        def no_space(*args,**kwargs):
            self.assertEqual(kwargs,{'kind':'live'})
            raise camera_archive.ArchiveError('synthetic no space')
        async def end_retry(*args,**kwargs):raise asyncio.CancelledError()
        with patch.object(self.archive,'reserve_space',side_effect=no_space) as reserve,patch.object(stream_recordings.asyncio,'sleep',side_effect=end_retry),patch.object(stream_recordings.asyncio,'create_subprocess_exec',side_effect=AssertionError('No process permitted')):
            with self.assertRaises(asyncio.CancelledError):
                await recorder.capture('cam-ip-fixture-1',{'row':{'label':'Fixture'}})
        self.assertEqual(reserve.call_count,1)


if __name__=='__main__':unittest.main()
