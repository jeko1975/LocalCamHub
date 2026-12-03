# Copyright (C) 2026 LocalCamHub contributors; SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Targhe: configurazione, conferme, deduplicazione e ACL con soli dati fittizi."""
import json
import base64
import sqlite3
from contextlib import contextmanager
from datetime import datetime,timezone,timedelta
from localcamhub_app.server import camera_archive
from localcamhub_app.cameras import stream_recordings
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from localcamhub_app.plates import plate_recognition as plates
import test_recordings as fixtures


class Recognition(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.base=Path(self.temp.name)
        self.service=plates.Recognition(self.base,lambda:{'test':fixtures.ROW},lambda p:None)
    def tearDown(self):self.temp.cleanup()
    def test_default_off_per_camera_configuration_and_zone_validation(self):
        self.assertFalse(self.service.desired())
        self.service.save({'cameras':{'cam-ip-test-1':{'enabled':True,'roi':[.1,.2,.9,.8]}}})
        self.assertFalse(self.service.desired())
        self.service.save({'cameras':{'cam-ip-test-1':{'enabled':True,'analyse_live':True,'roi':[.1,.2,.9,.8]}}})
        self.assertEqual(list(self.service.desired()),['cam-ip-test-1'])
        restored=plates.Recognition(self.base,lambda:{'test':fixtures.ROW},lambda p:None)
        self.assertEqual(restored.config['cameras'],self.service.config['cameras'])
        for value in ({'cameras':{'cam-ip-test-1':{'enabled':True,'roi':[0,0,2,1]}}},{'interval':0},{'confidence':True},{'cameras':{'cam-ip-other-1':{'enabled':True}}}):
            with self.assertRaises(ValueError):self.service.save(value)
    def test_one_frame_cannot_confirm_a_plate_twice_and_duplicates_do_not_fill_the_database(self):
        item={'plate':'AB123CD','confidence':.95,'box':[.1,.2,.5,.3]}
        self.service.record('cam-ip-test-1',[item,item])
        with self.service.database() as db:self.assertEqual(db.execute('SELECT COUNT(*) FROM plates').fetchone()[0],0)
        self.service.record('cam-ip-test-1',[item]);self.service.record('cam-ip-test-1',[item])
        with self.service.database() as db:self.assertEqual(db.execute('SELECT COUNT(*) FROM plates').fetchone()[0],1)
        for invalid in ({**item,'confidence':.2},{**item,'plate':'<script>'},{**item,'box':[0,0,2,1]}):self.service.record('cam-ip-test-1',[invalid])
        with self.service.database() as db:self.assertEqual(db.execute('SELECT COUNT(*) FROM plates').fetchone()[0],1)
        self.assertEqual(len(list(self.base.glob('*.jpg'))),0)

    def test_snapshots_count_towards_SD_quota_but_only_expire_with_the_reading(self):
        archive=camera_archive.Archive(self.base,lambda:{})
        self.service.archive=archive
        item={'plate':'AB123CD','confidence':.95,'box':[.1,.2,.5,.3],'snapshot':base64.b64encode(b'\xff\xd8example\xff\xd9').decode()}
        self.service.config['confirmations']=1
        self.service.record('cam-ip-test-1',[item])
        with self.service.database() as db:ident,image=db.execute('SELECT id,image FROM plate_media').fetchone()
        self.assertTrue(archive.snapshot_path(image).is_file())
        self.assertFalse(archive.config['live_enabled']);self.assertFalse(archive.config['enabled'])
        root=Path(archive.config['directory'])
        foreign=root/'keep.txt';foreign.write_text('foreign')
        with archive.database() as db:
            with self.assertRaises(camera_archive.ArchiveError):archive.make_room(db,root,len('foreign'))
        self.assertTrue(archive.snapshot_path(image).is_file());self.assertTrue(foreign.is_file())
        with self.service.database() as db:db.execute('UPDATE plates SET time=?',('2000-01-01T00:00:00+00:00',))
        self.service.cleanup()
        self.assertIsNone(self.service.event(ident));self.assertIsNone(archive.snapshot_path(image))
    def test_video_reference_uses_camera_time_and_lens_and_ignores_snapshots(self):
        archive=camera_archive.Archive(self.base,lambda:{})
        archive.save({'directory':str(self.base/'archive')})
        root=archive.prepare_directory(archive.config);stamp='2026-10-23T10:00:30+00:00'
        archive.save_snapshot('test',stamp,b'\xff\xd8example\xff\xd9')
        self.assertIsNone(archive.video_at('test',stamp,'1'))
        for camera,lens,char in [('test','2','a'),('other','1','b'),('test','1','c')]:
            ident=char*64;relative=camera+'/20261023/'+ident+'.mp4';path=archive.owned_path(root,relative);path.parent.mkdir(parents=True,exist_ok=True);path.write_bytes(b'video')
            with archive.database() as db:
                db.execute('INSERT INTO files VALUES (?,?,?,?,?,?,0)',(ident,camera,'2026-10-23T10:00:00Z','2026-10-23T10:01:00Z',relative,5));db.execute('INSERT INTO live_files VALUES (?,?,?)',(ident,lens,'mp4'))
        self.assertEqual(archive.video_at('test',stamp,'1')['id'],'c'*64)
        self.assertIsNone(archive.video_at('test','2026-10-23T11:00:00Z','1'))

    def test_plate_recording_is_opt_in_per_camera_and_preserves_manual_recordings(self):
        rows=lambda:{'test':fixtures.ROW,'other':fixtures.ROW}
        archive=camera_archive.Archive(self.base,rows);service=plates.Recognition(self.base,rows,lambda p:None,archive);recorder=stream_recordings.Recorder(archive)
        self.addCleanup(recorder.job.close)
        try:
            service.save({'cameras':{'cam-ip-test-1':{'enabled':True}}})
            self.assertFalse(service.config['cameras']['cam-ip-test-1']['record_video']);self.assertEqual(recorder.desired(),{})
            service.save({'cameras':{'cam-ip-test-1':{'enabled':True,'record_video':True}}})
            self.assertEqual(set(recorder.desired()),{'cam-ip-test-1'});self.assertFalse(archive.config['live_enabled']);self.assertFalse(archive.config['enabled']);self.assertEqual(archive.config['max_gb'],100)
            with self.assertRaises(camera_archive.ArchiveError):archive.save({'directory':''})
            archive.save({'live_enabled':True,'live_cameras':['cam-ip-other-1'],'max_gb':2,'live_format':'mkv'})
            self.assertEqual(set(recorder.desired()),{'cam-ip-test-1','cam-ip-other-1'})
            restored=plates.Recognition(self.base,rows,lambda p:None,archive)
            self.assertEqual(restored.recording_channels(),('cam-ip-test-1',));self.assertEqual(archive.config['max_gb'],2);self.assertEqual(archive.config['live_format'],'mkv')
            restored.save({'cameras':{'cam-ip-test-1':{'enabled':True,'record_video':False}}})
            self.assertEqual(set(recorder.desired()),{'cam-ip-other-1'})
            restored.save({'cameras':{'cam-ip-test-1':{'enabled':False,'record_video':True}}})
            self.assertEqual(set(recorder.desired()),{'cam-ip-other-1'})
            for value in ('true',1,None):
                with self.assertRaises(ValueError):restored.save({'cameras':{'cam-ip-test-1':{'enabled':True,'record_video':value}}})
        finally:archive.close()


    def test_historical_expiration_never_counts_as_a_saved_reading_or_writes_a_snapshot(self):
        anchor=datetime(2026,10,24,12,0,0,750000,tzinfo=timezone.utc);self.service.clock=lambda:anchor
        self.service.config['confirmations']=1
        item={'plate':'AB123CD','confidence':.95,'box':[.1,.2,.5,.3],'snapshot':base64.b64encode(b'\xff\xd8fixture\xff\xd9').decode()}
        expired=(anchor-timedelta(days=7,seconds=1)).isoformat();history={'source':'expired-fixture'}
        with patch.object(self.service,'cleanup',wraps=self.service.cleanup):
            self.service.record('cam-ip-test-1',[item],expired,history)
        with self.service.database() as db:
            self.assertEqual(db.execute('SELECT COUNT(*) FROM plates').fetchone()[0],0)
            self.assertEqual(db.execute('SELECT COUNT(*) FROM plate_sources').fetchone()[0],0)
        self.assertEqual(self.service.metrics['historical_expired:cam-ip-test-1'],1)
        self.assertEqual(self.service.metrics.get('historical_saved:cam-ip-test-1',0),0)
        self.assertEqual(self.service.state['detections'],0)
        boundary=(anchor-timedelta(days=7)).replace(microsecond=0).isoformat()
        self.service.record('cam-ip-test-1',[item],boundary,{'source':'boundary-fixture'})
        with self.service.database() as db:self.assertEqual(db.execute('SELECT COUNT(*) FROM plates').fetchone()[0],1)
        self.assertEqual(self.service.metrics['historical_saved:cam-ip-test-1'],1)
        self.service.clock=lambda:anchor+timedelta(seconds=1);self.service.cleanup()
        with self.service.database() as db:self.assertEqual(db.execute('SELECT COUNT(*) FROM plates').fetchone()[0],0)

    def test_crossing_retention_cutoff_during_save_does_not_report_a_surviving_reading(self):
        anchor=datetime(2026,10,24,12,0,tzinfo=timezone.utc);self.service.clock=lambda:anchor;self.service.config['confirmations']=1
        item={'plate':'AB123CD','confidence':.95,'box':[.1,.2,.5,.3]};original=self.service.cleanup
        def cleanup():
            self.service.clock=lambda:anchor+timedelta(seconds=2)
            return original()
        with patch.object(self.service,'cleanup',side_effect=cleanup):
            self.service.record('cam-ip-test-1',[item],(anchor-timedelta(days=7)+timedelta(seconds=1)).isoformat(),{'source':'cutoff-fixture'})
        self.assertEqual(self.service.metrics['historical_expired:cam-ip-test-1'],1)
        self.assertEqual(self.service.metrics.get('historical_saved:cam-ip-test-1',0),0)
        with self.service.database() as db:self.assertEqual(db.execute('SELECT COUNT(*) FROM plate_sources').fetchone()[0],0)

    def test_rejection_metrics_distinguish_confidence_format_and_box_without_plate_text(self):
        now=datetime.now(timezone.utc).isoformat();history={'source':'diagnostic-fixture'}
        for item in ({'plate':'AB123CD','confidence':.7,'box':[.1,.2,.5,.3]},{'plate':'bad!','confidence':.95,'box':[.1,.2,.5,.3]},{'plate':'AB123CD','confidence':.95,'box':[0,0,2,1]}):self.service.record('cam-ip-test-1',[item],now,history)
        for kind in ('confidence','format','box'):self.assertEqual(self.service.metrics['historical_rejected_'+kind+':cam-ip-test-1'],1)
        self.assertNotIn('AB123CD',json.dumps(self.service.metrics))


    def test_valid_historical_offset_is_normalized_before_retention_cleanup(self):
        anchor=datetime(2026,10,24,12,0,tzinfo=timezone.utc);self.service.clock=lambda:anchor;self.service.config['confirmations']=1
        item={'plate':'AB123CD','confidence':.95,'box':[.1,.2,.5,.3]}
        self.service.record('cam-ip-test-1',[item],'2026-10-17T07:01:00-05:00',{'source':'timezone-fixture'})
        with self.service.database() as db:self.assertEqual(db.execute('SELECT time FROM plates').fetchone()[0],'2026-10-17T12:01:00+00:00')
        self.assertEqual(self.service.metrics['historical_saved:cam-ip-test-1'],1)


    def test_transient_database_failure_does_not_suppress_live_retry_or_leave_snapshot(self):
        self.service.archive=camera_archive.Archive(self.base,lambda:{})
        item={'plate':'AB123CD','confidence':.95,'box':[.1,.2,.5,.3],'snapshot':base64.b64encode(b'\xff\xd8fixture\xff\xd9').decode()}
        self.service.record('cam-ip-test-1',[item])
        original_database=self.service.database
        @contextmanager
        def failed_commit():
            with original_database() as db:
                yield db
                raise sqlite3.OperationalError('fixture commit failure')
        with patch.object(self.service,'database',side_effect=failed_commit):
            with self.assertRaises(sqlite3.OperationalError):self.service.record('cam-ip-test-1',[item])
        with self.service.database() as db:
            self.assertEqual(db.execute('SELECT COUNT(*) FROM plates').fetchone()[0],0)
            self.assertEqual(db.execute('SELECT COUNT(*) FROM plate_media').fetchone()[0],0)
        self.assertNotIn(('cam-ip-test-1','AB123CD'),self.service.saved)
        with self.service.archive.database() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM files WHERE removed=0 AND path LIKE '%.jpg'").fetchone()[0],0)
        self.service.record('cam-ip-test-1',[item])
        with self.service.database() as db:self.assertEqual(db.execute('SELECT COUNT(*) FROM plates').fetchone()[0],1)
        self.assertEqual(self.service.metrics['saved:cam-ip-test-1'],1)

    def test_transient_database_failure_does_not_suppress_historical_retry(self):
        item={'plate':'AB123CD','confidence':.95,'box':[.1,.2,.5,.3]}
        stamp=datetime.now(timezone.utc).replace(microsecond=0);history={'source':'retry-fixture'}
        self.service.record('cam-ip-test-1',[item],stamp.isoformat(),history)
        existing_source_check=self.service.database()
        with patch.object(self.service,'database',side_effect=[existing_source_check,sqlite3.OperationalError('fixture database busy')]):
            with self.assertRaises(sqlite3.OperationalError):self.service.record('cam-ip-test-1',[item],(stamp+timedelta(seconds=1)).isoformat(),history)
        self.assertNotIn(('cam-ip-test-1','AB123CD'),history['saved'])
        self.service.record('cam-ip-test-1',[item],(stamp+timedelta(seconds=2)).isoformat(),history)
        with self.service.database() as db:
            self.assertEqual(db.execute('SELECT COUNT(*) FROM plates').fetchone()[0],1)
            self.assertEqual(db.execute('SELECT COUNT(*) FROM plate_sources').fetchone()[0],1)
        self.assertEqual(self.service.metrics['historical_saved:cam-ip-test-1'],1)


class Routes(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        await fixtures.Routes.asyncSetUp(self)
        from localcamhub_app.server.access_routes import access
        registry=self.client.server.app['access_service'].registry
        session,pc,token=registry.connect(None,None,'Postazione targhe di prova','127.0.0.1')
        device=registry.subject(session)[0]
        registry.administer({'revision':registry.data['revision'],'action':'pc','id':device['id'],'name':device['name'],'enabled':True,'require_login':False,'user_id':'','acl':None,'plates_enabled':True})
        self.client.session.headers['Cookie']=access.PC_COOKIE+'='+pc+'; '+access.SESSION_COOKIE+'='+token
    asyncTearDown=fixtures.Routes.asyncTearDown
    async def test_settings_are_server_only_origin_checked_and_readings_require_recordings_permission(self):
        self.assertEqual((await self.client.post('/api/plate-config',json={})).status,403)
        self.assertEqual((await self.client.post('/api/plate-config',json={},headers=self.origin)).status,200)
        with patch.object(fixtures.video.web.Request,'remote',new=property(lambda self:'192.168.1.99')):
            self.assertEqual((await self.client.get('/api/plate-config')).status,403)
            response=await self.client.get('/api/plates/test?start=2026-10-23T00:00:00Z&end=2026-10-24T00:00:00Z')
            self.assertEqual(response.status,403)
        response=await self.client.get('/api/plates/test?start=2026-10-23T00:00:00Z&end=2026-10-24T00:00:00Z')
        self.assertEqual(response.status,200);self.assertEqual((await response.json())['items'],[])

    async def test_dedicated_history_images_video_and_revoked_permissions(self):
        service=self.client.server.app['plate_recognition'];service.config['confirmations']=1
        item={'plate':'AB123CD','confidence':.95,'box':[.1,.2,.5,.3],'snapshot':base64.b64encode(b'\xff\xd8example\xff\xd9').decode()}
        stamp=datetime.now(timezone.utc).isoformat(timespec='seconds');service.record('cam-ip-test-1',[item],stamp)
        day=datetime.now(timezone.utc).replace(hour=0,minute=0,second=0,microsecond=0)
        params={'start':day.isoformat(),'end':(day+timedelta(days=1)).isoformat()}
        response=await self.client.get('/api/plate-events',params=params);data=await response.json();self.assertEqual(response.status,200);self.assertEqual(len(data['items']),1)
        event=data['items'][0];self.assertIsNotNone(event['snapshot']);self.assertFalse(event['video'])
        self.assertEqual((await self.client.get(event['snapshot'])).status,200)
        self.assertEqual((await self.client.post('/api/plate-events/'+event['id']+'/video',json={},headers=self.origin)).status,404)
        archive=service.archive;root=Path(archive.config['directory']);ident='d'*64;relative='test/'+day.strftime('%Y%m%d')+'/'+ident+'.mp4';target=archive.owned_path(root,relative);target.write_bytes(b'video')
        start=(datetime.now(timezone.utc)-timedelta(minutes=1)).strftime('%Y-%m-%dT%H:%M:%SZ');end=(datetime.now(timezone.utc)+timedelta(minutes=1)).strftime('%Y-%m-%dT%H:%M:%SZ')
        with archive.database() as db:db.execute('INSERT INTO files VALUES (?,?,?,?,?,?,0)',(ident,'test',start,end,relative,5))
        response=await self.client.post('/api/plate-events/'+event['id']+'/video',json={},headers=self.origin);self.assertEqual(response.status,200);reference=await response.json();self.assertNotEqual(reference['id'],ident);self.assertGreaterEqual(reference['offset'],0)
        result=await (await self.client.get('/api/ip-events/test',params={**params,'source':'server'})).json();self.assertEqual(len(result['result']['items']),1)
        self.assertEqual((await self.client.post('/api/plate-events/'+event['id']+'/video',json={})).status,403)
        with patch.object(fixtures.video.web.Request,'remote',new=property(lambda self:'192.168.1.99')):
            self.assertEqual((await self.client.get('/api/plate-events',params=params)).status,403)
            self.assertEqual((await self.client.get(event['snapshot'])).status,403)
            self.assertEqual((await self.client.post('/api/plate-events/'+event['id']+'/video',json={},headers=self.origin)).status,403)

    async def test_recording_choice_roundtrips_through_protected_configuration_without_starting_other_cameras(self):
        body={'cameras':{'cam-ip-test-1':{'enabled':True,'record_video':True}}}
        self.assertEqual((await self.client.post('/api/plate-config',json=body)).status,403)
        response=await self.client.post('/api/plate-config',json=body,headers=self.origin);self.assertEqual(response.status,200)
        saved=await response.json();self.assertTrue(saved['config']['cameras']['cam-ip-test-1']['record_video'])
        archive=self.client.server.app['recording_archive'];recorder=stream_recordings.Recorder(archive)
        try:
            self.assertEqual(set(recorder.desired()),{'cam-ip-test-1'});self.assertEqual(recorder.public()['plate_cameras'],['cam-ip-test-1'])
            body['cameras']['cam-ip-test-1']['record_video']=False
            self.assertEqual((await self.client.post('/api/plate-config',json=body,headers=self.origin)).status,200)
            self.assertEqual(recorder.desired(),{});self.assertFalse(archive.config['live_enabled'])
        finally:recorder.job.close()
