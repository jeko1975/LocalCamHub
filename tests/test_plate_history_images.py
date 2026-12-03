# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Synthetic dual-image persistence and administrative deletion invariants."""
import base64
import asyncio
from datetime import datetime,timedelta,timezone
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch
import test_plate_access as access_fixtures

from localcamhub_app.server.camera_archive import Archive
from localcamhub_app.plates.plate_recognition import Recognition
from localcamhub_app.plates.plate_history import cutoff,Changed,Denied,PlateHistory

NOW=datetime(2026,10,26,12,tzinfo=timezone.utc)
CROP=b'\xff\xd8synthetic-crop\xff\xd9'
FRAME=b'\xff\xd8synthetic-full-frame\xff\xd9'


class PlateHistoryImagesTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.base=Path(self.temp.name)
        self.archive=Archive(self.base,lambda:{})
        self.archive.save({'directory':str(self.base/'media')})
        self.recognition=Recognition(self.base,lambda:{},lambda p:None,self.archive,clock=lambda:NOW)
        self.recognition.config.update(confirmations=1,retention_days=14)
    def tearDown(self):self.temp.cleanup()
    def save(self, stamp=None):
        self.recognition.record('cam-ip-fixture-1',[{'plate':'AB123CD','confidence':.95,'box':[.1,.1,.3,.3],'snapshot':base64.b64encode(CROP).decode()}],stamp or NOW.isoformat(),frame=FRAME)
        with self.recognition.database() as db:
            return db.execute('SELECT p.id,m.image,f.image FROM plates p JOIN plate_media m ON m.id=p.id JOIN plate_frames f ON f.id=p.id').fetchone()
    def insert(self, ident='a'*32, stamp=None, crop='', frame=''):
        with self.recognition.database() as db:
            db.execute('INSERT INTO plates VALUES (?,?,?,?,?,?)',(ident,'fixture',stamp or NOW.isoformat(),'AB123CD',.95,'[]'))
            db.execute('INSERT INTO plate_media VALUES (?,?,?)',(ident,crop,'1'))
            if frame:db.execute('INSERT INTO plate_frames VALUES (?,?)',(ident,frame))
            db.execute('INSERT INTO plate_sources VALUES (?,?)',('s'+ident,ident))
        return ident
    def count(self):
        with self.recognition.database() as db:return db.execute('SELECT COUNT(*) FROM plates').fetchone()[0]

    def test_new_reading_saves_exact_full_frame_before_crop_and_keeps_legacy_media_schema(self):
        original=self.archive.save_snapshot;calls=[]
        def save(*args,**kwargs):calls.append(args[2]);return original(*args,**kwargs)
        with patch.object(self.archive,'save_snapshot',save):row=self.save()
        self.assertEqual(calls,[FRAME,CROP]);self.assertEqual(self.archive.snapshot_path(row[1]).read_bytes(),CROP);self.assertEqual(self.archive.snapshot_path(row[2]).read_bytes(),FRAME)
        with self.recognition.database() as db:self.assertEqual(len(db.execute('PRAGMA table_info(plate_media)').fetchall()),3)

    def test_crop_failure_rolls_back_full_frame_without_orphan_or_false_reading(self):
        original=self.archive.save_snapshot;calls=[]
        def save(*args,**kwargs):
            calls.append(args[2])
            if len(calls)==2:raise ValueError('Synthetic crop failure')
            return original(*args,**kwargs)
        with patch.object(self.archive,'save_snapshot',save),self.assertRaises(ValueError):self.save()
        self.assertEqual(self.count(),0);self.assertEqual(list((self.base/'media').rglob('*.jpg')),[])
        self.assertEqual(self.archive.reservations,{})

    def test_full_frame_up_to_three_mib_does_not_relax_crop_limit(self):
        data=b'\xff\xd8'+b'x'*(3*1024**2-4)+b'\xff\xd9'
        ident=self.archive.save_snapshot('fixture',NOW.isoformat(),data,max_bytes=3*1024**2)
        self.assertEqual(self.archive.snapshot_path(ident).stat().st_size,len(data))
        with self.assertRaises(ValueError):self.archive.save_snapshot('fixture',NOW.isoformat(),data)

    def test_preview_is_read_only_and_delete_token_is_actor_bound_single_use(self):
        self.insert();history=self.recognition.history_admin
        preview=history.preview('2026-10-27',False,'admin-a');self.assertEqual(preview['count'],1);self.assertEqual(self.count(),1)
        with self.assertRaises(Changed):history.delete(preview['token'],'admin-b')
        result=history.delete(preview['token'],'admin-a');self.assertEqual(result['deleted'],1);self.assertEqual(self.count(),0)
        with self.assertRaises(Changed):history.delete(preview['token'],'admin-a')
        with self.recognition.database() as db:self.assertEqual(db.execute('SELECT COUNT(*) FROM plate_sources').fetchone()[0],0)

    def test_changed_preview_requires_new_confirmation(self):
        self.insert();preview=self.recognition.history_admin.preview('2026-10-27')
        self.insert('b'*32)
        with self.assertRaises(Changed):self.recognition.history_admin.delete(preview['token'])
        self.assertEqual(self.count(),2)

    def test_missing_sweep_preserves_record_if_either_crop_or_full_frame_exists(self):
        crop=self.archive.save_snapshot('fixture',NOW.isoformat(),CROP)
        full=self.archive.save_snapshot('fixture',NOW.isoformat(),FRAME)
        self.insert('a'*32,crop=crop);self.insert('b'*32,frame=full);self.insert('c'*32)
        preview=self.recognition.history_admin.preview('2026-10-27',True)
        self.assertEqual(preview['count'],1);self.recognition.history_admin.delete(preview['token'])
        self.assertEqual(self.count(),2);self.assertTrue(self.archive.snapshot_path(crop));self.assertTrue(self.archive.snapshot_path(full))

    def test_access_error_is_not_missing_and_never_deletes_rows(self):
        self.insert(crop='a'*64)
        with patch.object(self.recognition.history_admin,'image_path',side_effect=PermissionError('Synthetic access failure')):
            with self.assertRaises(PermissionError):self.recognition.history_admin.preview('2026-10-27',True)
        self.assertEqual(self.count(),1)

    def test_delete_removes_only_associated_jpegs_not_unrelated_images_or_videos(self):
        row=self.save();unrelated=self.archive.save_snapshot('fixture',NOW.isoformat(),CROP)
        video=(self.base/'media'/'fixture'/'20261026'/('e'*64+'.mp4'));video.write_bytes(b'video-unchanged')
        preview=self.recognition.history_admin.preview('2026-10-27');result=self.recognition.history_admin.delete(preview['token'])
        self.assertEqual(result['deleted'],1);self.assertIsNone(self.archive.snapshot_path(row[1]));self.assertIsNone(self.archive.snapshot_path(row[2]))
        self.assertEqual(video.read_bytes(),b'video-unchanged');self.assertTrue(self.archive.snapshot_path(unrelated))

    def test_shared_image_on_a_retained_row_is_not_deleted(self):
        ident=self.archive.save_snapshot('fixture',NOW.isoformat(),CROP)
        self.insert('a'*32,stamp='2026-10-20T12:00:00+00:00',crop=ident)
        self.insert('b'*32,stamp='2026-10-27T12:00:00+00:00',crop=ident)
        proof=self.recognition.history_admin.preview('2026-10-21');self.recognition.history_admin.delete(proof['token'])
        self.assertEqual(self.count(),1);self.assertTrue(self.archive.snapshot_path(ident))

    def test_verification_error_before_commit_preserves_all_original_images_and_rows(self):
        row=self.save();paths=[self.archive.snapshot_path(row[1]),self.archive.snapshot_path(row[2])]
        proof=self.recognition.history_admin.preview('2026-10-27')
        with patch.object(self.recognition.history_admin,'image_path',side_effect=PermissionError('Synthetic verification failure')),self.assertRaises(PermissionError):self.recognition.history_admin.delete(proof['token'])
        self.assertEqual(self.count(),1);self.assertTrue(all(path.exists() for path in paths));self.assertEqual(list((self.base/'media').rglob('*.part')),[])

    def test_crash_after_commit_leaves_durable_gc_not_a_missing_image_on_retained_history(self):
        row=self.save();paths=[self.archive.snapshot_path(row[1]),self.archive.snapshot_path(row[2])]
        proof=self.recognition.history_admin.preview('2026-10-27')
        with patch.object(self.recognition.history_admin,'collect_media',side_effect=SystemExit('Synthetic crash after commit')),self.assertRaises(SystemExit):self.recognition.history_admin.delete(proof['token'])
        self.assertEqual(self.count(),0);self.assertTrue(all(path.exists() for path in paths))
        with self.recognition.database() as db:self.assertEqual(db.execute('SELECT COUNT(*) FROM plate_purge_gc').fetchone()[0],2)
        removed,errors=self.recognition.history_admin.collect_media();self.assertEqual((removed,errors),(2,0));self.assertFalse(any(path.exists() for path in paths))

    def test_gc_rechecks_shared_reference_created_after_deletion_commit(self):
        row=self.save();crop=self.archive.snapshot_path(row[1])
        proof=self.recognition.history_admin.preview('2026-10-27')
        with patch.object(self.recognition.history_admin,'collect_media',return_value=(0,0)):self.recognition.history_admin.delete(proof['token'])
        self.insert('d'*32,crop=row[1])
        self.recognition.history_admin.collect_media();self.assertTrue(crop.exists());self.assertEqual(self.count(),1)

    def test_retention_removes_both_images_and_preserves_unexpired_history(self):
        row=self.save();self.recognition.clock=lambda:NOW+timedelta(days=15)
        self.assertIn(row[0],self.recognition.cleanup());self.assertEqual(self.count(),0)
        self.assertIsNone(self.archive.snapshot_path(row[1]));self.assertIsNone(self.archive.snapshot_path(row[2]))

    def test_cutoff_strict_calendar_and_dst_midnights_are_converted_independently(self):
        from zoneinfo import ZoneInfo
        local=lambda value:value.replace(tzinfo=ZoneInfo('Europe/Rome')).astimezone(timezone.utc)
        self.assertEqual(cutoff('2026-03-29',local),'2026-03-29T22:00:00+00:00')
        self.assertEqual(cutoff('2026-10-25',local),'2026-10-25T23:00:00+00:00')
        for value in ('20261025','2026-02-30','2026-10-25T12:00','9999-12-31','0000-01-01','',None):
            with self.subTest(value=value),self.assertRaises((ValueError,TypeError)):cutoff(value)

    def test_revoked_admin_before_commit_rolls_back_rows_and_media_intents(self):
        row=self.save();proof=self.recognition.history_admin.preview('2026-10-27');checks=[]
        def authorized():
            checks.append(True)
            return len(checks)<3
        with self.assertRaises(Denied):self.recognition.history_admin.delete(proof['token'],authorize=authorized)
        self.assertEqual(self.count(),1);self.assertTrue(self.archive.snapshot_path(row[1]));self.assertTrue(self.archive.snapshot_path(row[2]))
        with self.recognition.database() as db:self.assertEqual(db.execute('SELECT COUNT(*) FROM plate_purge_gc').fetchone()[0],0)


class ImageGCDraining(unittest.IsolatedAsyncioTestCase):
    async def test_cancellation_waits_for_running_gc_thread_to_finish(self):
        entered=threading.Event();release=threading.Event();finished=[]
        helper=PlateHistory.__new__(PlateHistory)
        def collect():
            entered.set()
            if not release.wait(3):raise AssertionError('Test did not release thread')
            finished.append(True);return 0,0
        helper.collect_media=collect
        task=asyncio.create_task(helper.collect_media_async())
        try:
            self.assertTrue(await asyncio.to_thread(entered.wait,2));task.cancel();await asyncio.sleep(0)
            self.assertFalse(task.done());release.set()
            with self.assertRaises(asyncio.CancelledError):await task
            self.assertEqual(finished,[True])
        finally:
            release.set();await asyncio.gather(task,return_exceptions=True)


class HistoryImageRoutes(unittest.IsolatedAsyncioTestCase):
    asyncSetUp=access_fixtures.Routes.asyncSetUp
    asyncTearDown=access_fixtures.Routes.asyncTearDown
    grant=access_fixtures.Routes.grant

    async def test_full_frame_requires_same_camera_permissions_and_is_published_on_history(self):
        self.grant(True)
        frame=self.plates.archive.save_snapshot('test',datetime.now(timezone.utc).isoformat(),FRAME,max_bytes=3*1024**2)
        with self.plates.database() as db:db.execute('INSERT INTO plate_frames VALUES (?,?)',(self.event_id,frame))
        response=await self.client.get('/api/plate-events',params=self.params);data=await response.json()
        self.assertEqual(data['items'][0]['frame'],self.root+'/frame')
        self.assertEqual((await self.client.get(self.root+'/frame')).status,200)
        self.grant(False);self.assertEqual((await self.client.get(self.root+'/frame')).status,403)

    async def test_purge_requires_manager_and_same_origin_even_without_plate_module_access(self):
        self.service.can_manage=lambda request:False
        body={'action':'preview','through':datetime.now().date().isoformat()}
        self.assertEqual((await self.client.post('/api/plate-history/purge',json=body,headers=self.origin)).status,403)
        self.service.can_manage=lambda request:True
        self.assertEqual((await self.client.post('/api/plate-history/purge',json=body,headers={'Origin':'https://foreign.invalid'})).status,403)
        response=await self.client.post('/api/plate-history/purge',json=body,headers=self.origin)
        self.assertEqual(response.status,200);data=await response.json();self.assertEqual(data['count'],1)
        response=await self.client.post('/api/plate-history/purge',json={'action':'delete','token':data['token']},headers=self.origin)
        self.assertEqual(response.status,200);self.assertEqual((await response.json())['deleted'],1)


if __name__=='__main__':unittest.main()
