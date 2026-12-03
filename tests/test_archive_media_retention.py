"""Hard archive quota with recognition crops, only generated temporary files."""
from pathlib import Path
from datetime import datetime,timezone
import hashlib
import tempfile
import unittest
from unittest.mock import patch
from types import SimpleNamespace
from localcamhub_app.server import camera_archive
from localcamhub_app.plates import plate_recognition


class MediaRetention(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base=Path(self.temp.name)
        self.root=self.base/'archive'
        self.archive=camera_archive.Archive(self.base,lambda:{})
        self.addCleanup(self.archive.close)
        self.archive.save({'directory':str(self.root)})
        self.archive.prepare_directory(self.archive.config)

    def file(self,name,extension,size,minute):
        ident=hashlib.sha256(name.encode()).hexdigest()
        relative='fixture/20261017/'+ident+'.'+extension
        path=self.archive.owned_path(self.root,relative)
        path.parent.mkdir(parents=True,exist_ok=True)
        path.write_bytes(b'x'*size)
        with self.archive.database() as db:
            db.execute('INSERT INTO files VALUES (?,?,?,?,?,?,0)',
                       (ident,'fixture',f'2026-10-17T00:{minute:02d}:00Z',
                        f'2026-10-17T00:{minute:02d}:30Z',relative,size))
        return ident,path

    def rotate(self,limit,reserve=0):
        with self.archive.database() as db:
            total=self.archive.make_room(db,self.root,limit,reserve)
            self.assertLessEqual(total+reserve+sum(self.archive.reservations.values()),limit)
        return total

    def test_old_snapshot_survives_newer_video_rotation(self):
        image,jpg=self.file('old-crop','jpg',32,0)
        video,mp4=self.file('new-video','mp4',100,5)
        self.assertEqual(self.rotate(100),32)
        self.assertTrue(jpg.is_file());self.assertFalse(mp4.exists())
        self.assertEqual(self.archive.snapshot_path(image),jpg)
        with self.archive.database() as db:
            self.assertEqual(db.execute('SELECT removed,size FROM files WHERE id=?',(video,)).fetchone(),(1,0))

    def test_videos_keep_oldest_first_order_before_any_snapshot(self):
        _,jpg=self.file('crop','jpg',80,0)
        _,older=self.file('old-video','mp4',100,1)
        _,newer=self.file('new-video','mkv',100,2)
        self.assertEqual(self.rotate(185),180)
        self.assertTrue(jpg.exists());self.assertFalse(older.exists());self.assertTrue(newer.exists())

    def test_images_alone_exhaust_quota_without_losing_any_crop(self):
        _,oldest=self.file('oldest-crop','jpg',50,0)
        _,middle=self.file('middle-crop','jpg',50,1)
        newest_id,newest=self.file('newest-crop','jpg',50,2)
        with self.assertRaises(camera_archive.ArchiveError):self.rotate(75)
        self.assertTrue(oldest.exists());self.assertTrue(middle.exists());self.assertTrue(newest.exists())
        with self.archive.database() as db:
            self.assertEqual(db.execute('SELECT COUNT(*),SUM(removed) FROM files').fetchone(),(3,0))
            self.assertEqual(db.execute('SELECT size FROM files WHERE id=?',(newest_id,)).fetchone(),(50,))

    def test_readers_and_analysis_leases_protect_videos(self):
        _,jpg=self.file('crop','jpg',20,0)
        reading,first=self.file('reading-video','mp4',100,1)
        analysis,second=self.file('analysis-video','mp4',80,2)
        _,free=self.file('unprotected-video','mp4',60,3)
        token=self.archive.acquire_read_lease(analysis)
        try:
            with self.archive.reading(reading):
                self.assertEqual(self.rotate(220),200)
                self.assertTrue(first.exists());self.assertTrue(second.exists())
                self.assertTrue(jpg.exists());self.assertFalse(free.exists())
        finally:self.archive.release_read_lease(token)

    def test_protected_video_exhausts_quota_without_removing_snapshot(self):
        _,jpg=self.file('crop','jpg',50,0)
        video,mp4=self.file('protected-video','mp4',100,1)
        token=self.archive.acquire_read_lease(video)
        try:
            with self.assertRaises(camera_archive.ArchiveError):self.rotate(100)
            self.assertTrue(jpg.exists());self.assertTrue(mp4.exists())
        finally:self.archive.release_read_lease(token)

    def test_foreign_files_and_reservations_still_count_without_foreign_deletion(self):
        _,jpg=self.file('crop','jpg',30,0)
        _,mp4=self.file('video','mp4',100,1)
        foreign=self.root/'operator-notes.txt';foreign.write_bytes(bytes(70))
        self.archive.reservations['pending']=20
        self.assertEqual(self.rotate(130,reserve=10),100)
        self.assertFalse(mp4.exists());self.assertTrue(jpg.exists());self.assertTrue(foreign.exists())
        with self.archive.database() as db:
            with self.assertRaises(camera_archive.ArchiveError):
                self.archive.make_room(db,self.root,60)
        self.assertTrue(foreign.exists())

    def test_new_reservation_fails_if_preserved_crops_leave_insufficient_space(self):
        _,jpg=self.file('retained-crop','jpg',80,0)
        # At least2MiB are required by the existing reservation guard. An owned
        # synthetic low-free-space result makes this request fail before allocation.
        with patch.object(camera_archive.shutil,'disk_usage',return_value=SimpleNamespace(free=64*1024**2+50)):
            with self.assertRaises(camera_archive.ArchiveError):
                self.archive.reserve_space(self.root,'pending-video',2*1024**2)
        self.assertTrue(jpg.exists());self.assertNotIn('pending-video',self.archive.reservations)

    def test_explicit_snapshot_expiry_is_not_prevented_by_eviction_priority(self):
        ident,jpg=self.file('expired-crop','jpg',30,0)
        self.archive.remove_snapshot(ident)
        self.assertFalse(jpg.exists());self.assertIsNone(self.archive.snapshot_path(ident))
        with self.archive.database() as db:
            self.assertEqual(db.execute('SELECT removed,size FROM files WHERE id=?',(ident,)).fetchone(),(1,0))

    def test_recognition_retention_still_expires_only_the_old_reading_and_crop(self):
        expired,old=self.file('expired-recognition-crop','jpg',30,0)
        retained,recent=self.file('retained-recognition-crop','jpg',30,1)
        service=plate_recognition.Recognition(self.base,lambda:{},lambda path:None,self.archive,
            clock=lambda:datetime(2026,10,26,tzinfo=timezone.utc))
        self.addCleanup(service.job.close)
        service.config['retention_days']=14
        with service.database() as db:
            for ident,stamp,image in [('expired','2026-10-11T00:00:00+00:00',expired),
                                      ('retained','2026-10-20T00:00:00+00:00',retained)]:
                db.execute('INSERT INTO plates VALUES (?,?,?,?,?,?)',(ident,'fixture',stamp,'AB123CD',.9,'[]'))
                db.execute('INSERT INTO plate_media VALUES (?,?,?)',(ident,image,'1'))
        self.assertEqual(service.cleanup(),{'expired'})
        self.assertFalse(old.exists());self.assertTrue(recent.exists())
        self.assertEqual(service.config['retention_days'],14)
        self.assertIsNone(service.event('expired'));self.assertIsNotNone(service.event('retained'))


if __name__=='__main__':unittest.main()
