"""Grouped OCR history with fake readings, retained video selection and access checks."""
import asyncio
from datetime import datetime,timezone,timedelta
from pathlib import Path
import threading
import unittest
from unittest.mock import patch
from localcamhub_app.cameras import ip_cameras
import test_plate_access as fixtures


class Groups(unittest.IsolatedAsyncioTestCase):
    asyncSetUp=fixtures.Routes.asyncSetUp
    asyncTearDown=fixtures.Routes.asyncTearDown
    grant=fixtures.Routes.grant

    def reset(self):
        self.grant(True);self.now=datetime.now(timezone.utc).replace(microsecond=0)-timedelta(seconds=2)
        with self.plates.database() as db:
            db.execute('DELETE FROM plate_sources');db.execute('DELETE FROM plate_media');db.execute('DELETE FROM plates')

    def event(self,n,plate='AB123CD',camera='test',age=0,image=''):
        ident=f'{n:032x}';stamp=(self.now-timedelta(seconds=age)).isoformat(timespec='seconds')
        with self.plates.database() as db:
            db.execute('INSERT INTO plates VALUES (?,?,?,?,?,?)',(ident,camera,stamp,plate,.95,'[0,0,1,1]'))
            db.execute('INSERT INTO plate_media VALUES (?,?,?)',(ident,image,'1'))
        return ident,stamp

    def video(self,n,camera,stamp):
        archive=self.plates.archive
        if not archive.config['directory']:archive.save({'directory':str(self.base/'archive')})
        ident=f'{n:064x}';relative=camera+'/20261025/'+ident+'.mp4';root=Path(archive.config['directory']);path=archive.owned_path(root,relative);path.parent.mkdir(parents=True,exist_ok=True);path.write_bytes(b'fake-video')
        instant=datetime.fromisoformat(stamp);start=(instant-timedelta(seconds=1)).strftime('%Y-%m-%dT%H:%M:%SZ');end=(instant+timedelta(seconds=1)).strftime('%Y-%m-%dT%H:%M:%SZ')
        with archive.database() as db:db.execute('INSERT INTO files VALUES (?,?,?,?,?,?,0)',(ident,camera,start,end,relative,10))
        return path

    def second_camera(self):
        rows=ip_cameras.load(self.base/'ip_cameras.ini',self.client.server.app['config']['lan_network']);rows['other']={**rows['test'],'label':'Other fixture'};ip_cameras.save(self.base/'ip_cameras.ini',rows,lambda p:None)

    async def data(self,**params):
        response=await self.client.get('/api/plate-events',params=params);self.assertEqual(response.status,200);return await response.json()

    async def test_one_group_per_exact_ocr_value_is_paginated_before_response(self):
        self.reset()
        for n in range(1,121):self.event(n,plate=f'AA{n:05}BB',age=n)
        for n in range(121,251):self.event(n,plate='AA00001BB',age=n)
        first=await self.data(group='plate');last=await self.data(group='plate',offset=100)
        self.assertEqual(len(first['items']),100);self.assertEqual(first['next_offset'],100);self.assertEqual(len(last['items']),20)
        self.assertEqual(len({p['plate'] for p in first['items']+last['items']}),120)
        self.assertEqual(first['items'][0]['plate'],'AA00001BB');self.assertEqual(first['items'][0]['passages'],131)
        self.assertEqual([p['time'] for p in first['items']],sorted([p['time'] for p in first['items']],reverse=True))

    async def test_detail_retains_all_moments_and_authorized_cameras_newest_first(self):
        self.reset();self.second_camera();a,_=self.event(1,age=1);self.event(2,camera='other',age=2);self.event(3,age=3);self.event(4,plate='CD456EF')
        groups=await self.data(group='plate');self.assertEqual([p['passages'] for p in groups['items']],[1,3])
        detail=await self.data(passages=a);self.assertEqual(detail['mode'],'passages');self.assertEqual(detail['plate'],'AB123CD');self.assertEqual([p['camera'] for p in detail['items']],['test','other','test'])
        self.grant(True,{'all':[],'cameras':{'ip:test':['view','recordings']}})
        detail=await self.data(passages=a);self.assertEqual(len(detail['items']),2);self.assertEqual({p['camera'] for p in detail['items']},{'test'})
        self.assertEqual((await self.client.get('/api/plate-events',params={'passages':f'{2:032x}'})).status,403)
        groups=await self.data(group='plate');self.assertEqual(next(p for p in groups['items'] if p['plate']=='AB123CD')['passages'],2)

    async def test_preview_is_latest_stored_video_not_latest_reading_or_an_older_photo(self):
        self.reset();latest,_=self.event(1,age=0);video,stamp=self.event(2,age=60);old,oldstamp=self.event(3,age=120)
        self.video(2,'test',stamp);self.video(3,'test',oldstamp)
        photo=self.plates.archive.save_snapshot('test',oldstamp,b'\xff\xd8fixture\xff\xd9')
        with self.plates.database() as db:db.execute('UPDATE plate_media SET image=? WHERE id=?',(photo,old))
        group=(await self.data(group='plate'))['items'][0]
        self.assertEqual(group['id'],latest);self.assertEqual(group['preview']['id'],video);self.assertIsNone(group['preview']['snapshot']);self.assertTrue(group['preview']['video'])
        photo=self.plates.archive.save_snapshot('test',stamp,b'\xff\xd8fixture\xff\xd9')
        with self.plates.database() as db:db.execute('UPDATE plate_media SET image=? WHERE id=?',(photo,video))
        group=(await self.data(group='plate'))['items'][0];self.assertEqual(group['preview']['snapshot'],'/api/plate-events/'+video+'/snapshot')

    async def test_deleted_video_never_supplies_a_preview_and_no_video_group_remains_visible(self):
        self.reset();a,stamp=self.event(1);path=self.video(1,'test',stamp);path.unlink()
        group=(await self.data(group='plate'))['items'][0];self.assertEqual(group['id'],a);self.assertIsNone(group['preview']);self.assertEqual(group['passages'],1)

    async def test_detail_pagination_and_retention_do_not_erase_or_merge_events(self):
        self.reset()
        for n in range(1,107):self.event(n,age=n)
        self.event(107,age=9*86400)
        first=await self.data(passages=f'{1:032x}');last=await self.data(passages=f'{1:032x}',offset=100)
        self.assertEqual(len(first['items']),100);self.assertEqual(len(last['items']),6);self.assertIsNone(last['next_offset'])
        self.assertEqual(len({p['id'] for p in first['items']+last['items']}),106)
        with self.plates.database() as db:self.assertEqual(db.execute('SELECT COUNT(*) FROM plates').fetchone()[0],107)
        self.assertEqual((await self.client.get('/api/plate-events',params={'passages':f'{107:032x}'})).status,404)

    async def test_filters_limit_group_counts_and_representative(self):
        self.reset();self.second_camera();a,_=self.event(1,age=0);b,_=self.event(2,camera='other',age=30);self.event(3,age=86400)
        data=await self.data(group='plate',camera='other');self.assertEqual(data['items'][0]['id'],b);self.assertEqual(data['items'][0]['passages'],1)
        day=self.now.replace(hour=0,minute=0,second=0);data=await self.data(group='plate',start=day.isoformat(),end=(day+timedelta(days=1)).isoformat());self.assertEqual(data['items'][0]['passages'],2)

    async def test_invalid_or_unknown_selection_and_module_revocation(self):
        self.reset();a,_=self.event(1)
        for query in ({'group':'unknown'},{'group':'plate','passages':a},{'passages':'AB123CD'},{'passages':'../unsafe'}):self.assertEqual((await self.client.get('/api/plate-events',params=query)).status,400)
        self.assertEqual((await self.client.get('/api/plate-events',params={'passages':'f'*32})).status,404)
        self.grant(False)
        for query in ({'group':'plate'},{'passages':a}):self.assertEqual((await self.client.get('/api/plate-events',params=query)).status,403)

    async def test_revocation_during_background_read_does_not_return_old_permissions(self):
        self.reset();_,stamp=self.event(1);self.video(1,'test',stamp);loop=asyncio.get_running_loop();released=threading.Event()
        def revoke():self.grant(False);released.set()
        def lookup(*args):loop.call_soon_threadsafe(revoke);self.assertTrue(released.wait(3));return None
        with patch.object(self.plates.archive,'video_at',side_effect=lookup):self.assertEqual((await self.client.get('/api/plate-events?group=plate')).status,403)



    async def search(self,text,**params):
        response=await self.client.post('/api/plate-events/search',params={'group':'plate',**params},json={'query':text},headers=self.origin);self.assertEqual(response.status,200);return await response.json()

    async def test_partial_search_matches_middle_letters_digits_and_case(self):
        self.reset();self.event(1,'AB123CD',age=10);self.event(2,'XY123ZT',age=20);self.event(3,'BB987ZZ',age=30);self.event(4,'AB123CD',age=40)
        result=await self.search(' 1 2-3 ');self.assertEqual([v['plate'] for v in result['items']],['AB123CD','XY123ZT']);self.assertEqual(result['items'][0]['passages'],2)
        self.assertEqual([v['plate'] for v in (await self.search('cd'))['items']],['AB123CD'])
        self.assertEqual(len((await self.search(''))['items']),3);self.assertEqual((await self.search('ZZZZ'))['items'],[])

    async def test_search_is_applied_before_group_pagination_and_keeps_permissions(self):
        self.reset();self.second_camera()
        for n in range(1,106):self.event(n,f'P{n:03}AA',age=n)
        self.event(106,'XX999ZZ',camera='other',age=0)
        a=await self.search('aa');b=await self.search('AA',offset=100);self.assertEqual(len(a['items']),100);self.assertEqual(len(b['items']),5)
        self.grant(True,{'all':[],'cameras':{'ip:test':['view','recordings']}});self.assertEqual((await self.search('999'))['items'],[])

    async def test_search_requires_origin_and_feature_and_rejects_operators(self):
        self.reset();self.event(1)
        self.assertEqual((await self.client.post('/api/plate-events/search?group=plate',json={'query':'AB'})).status,403)
        for value in ('%', '_', "' OR 1=1",'x'*13,123,None,'é'):
            self.assertEqual((await self.client.post('/api/plate-events/search?group=plate',json={'query':value},headers=self.origin)).status,400)
        self.grant(False);self.assertEqual((await self.client.post('/api/plate-events/search',json={'query':'AB'},headers=self.origin)).status,403)

    async def test_confirmed_corrections_group_variants_without_overwriting_originals(self):
        import json
        self.reset();a,_=self.event(1,'AB123CV',age=10);self.event(2,'AB123CM',age=20);self.event(3,'AB123CW',age=30)
        (self.base/'plate_corrections.json').write_text(json.dumps({'version':1,'aliases':{'AB123CV':'AB123CW','AB123CM':'AB123CW'}}))
        result=await self.search('cw');self.assertEqual(len(result['items']),1);self.assertEqual(result['items'][0]['plate'],'AB123CW');self.assertEqual(result['items'][0]['passages'],3)
        result=await self.data(passages=a);self.assertEqual([v['ocr_plate'] for v in result['items']],['AB123CV','AB123CM','AB123CW']);self.assertEqual({v['plate'] for v in result['items']},{'AB123CW'})
        with self.plates.database() as db:self.assertEqual({r[0] for r in db.execute('SELECT plate FROM plates')},{'AB123CV','AB123CM','AB123CW'})

    async def test_bad_or_cyclic_private_corrections_fail_without_returning_plate_data(self):
        import json
        self.reset();self.event(1)
        for data in ({'version':1,'aliases':{'AB123CD':'XY987ZT','XY987ZT':'AB123CD'}},{'version':1,'aliases':{'bad':'<script>'}}):
            (self.base/'plate_corrections.json').write_text(json.dumps(data))
            response=await self.client.get('/api/plate-events?group=plate');self.assertEqual(response.status,503);self.assertNotIn('AB123CD',await response.text())


    async def test_temporal_one_character_across_cameras_links_only_inside_one_minute(self):
        self.reset();self.second_camera();a,_=self.event(1,'AB123CD',age=1);b,_=self.event(2,'AB123CV',camera='other',age=59)
        with self.plates.database() as db:db.execute('UPDATE plates SET confidence=.99 WHERE id=?',(a,))
        result=await self.data(group='plate');self.assertEqual(len(result['items']),1);self.assertEqual(result['items'][0]['plate'],'AB123CD');self.assertEqual(result['items'][0]['temporal_passages'],1)
        detail=await self.data(passages=b);self.assertEqual(len(detail['items']),2);self.assertEqual(detail['items'][1]['correction_kind'],'temporal')
        self.grant(True,{'all':[],'cameras':{'ip:other':['view','recordings']}})
        result=await self.data(group='plate');self.assertEqual(result['items'][0]['plate'],'AB123CV');self.assertEqual(result['items'][0]['temporal_passages'],0)

    async def test_same_camera_boundary_two_character_and_length_changes_are_not_linked(self):
        self.second_camera()
        for camera,age,value in [('other',60,'AB123CV'),('other',61,'AB123CV'),('test',10,'AB123CV'),('other',10,'AB123VV'),('other',10,'AB123CVD')]:
            with self.subTest(camera=camera,age=age,value=value):
                self.reset();self.event(1,'AB123CD');self.event(2,value,camera=camera,age=age)
                result=await self.data(group='plate');self.assertEqual(len(result['items']),2)

    async def test_temporal_references_cannot_be_reassigned_or_drift_transitively(self):
        self.reset();self.second_camera();a,_=self.event(1,'AB123CD',age=1);b,_=self.event(2,'AB123CV',camera='other',age=10);c,_=self.event(3,'AB124CV',age=20)
        with self.plates.database() as db:
            db.execute('UPDATE plates SET confidence=.99 WHERE id=?',(a,));db.execute('UPDATE plates SET confidence=.9 WHERE id=?',(b,));db.execute('UPDATE plates SET confidence=.8 WHERE id=?',(c,))
        result=await self.data(group='plate');self.assertEqual({v['plate'] for v in result['items']},{'AB123CD','AB124CV'});self.assertEqual(next(v for v in result['items'] if v['plate']=='AB123CD')['passages'],2)

    async def test_confirmed_correction_has_precedence_over_higher_ocr_confidence(self):
        import json
        self.reset();self.second_camera();self.event(1,'AB123CV',age=2);b,_=self.event(2,'AB123CM',camera='other',age=5)
        with self.plates.database() as db:db.execute('UPDATE plates SET confidence=.999 WHERE id=?',(b,))
        (self.base/'plate_corrections.json').write_text(json.dumps({'version':1,'aliases':{'AB123CV':'AB123CW'}}))
        result=await self.data(group='plate');self.assertEqual(len(result['items']),1);self.assertEqual(result['items'][0]['plate'],'AB123CW')

    async def test_repeated_frames_in_one_video_form_one_entry_with_interval_and_count(self):
        self.reset();self.second_camera();latest,stamp=self.event(1,age=1)
        for n in range(2,141):self.event(n,age=n)
        self.video(1,'test',stamp)
        with self.plates.archive.database() as db:db.execute('UPDATE files SET start=?,end=? WHERE id=?',((self.now-timedelta(seconds=300)).strftime('%Y-%m-%dT%H:%M:%SZ'),(self.now+timedelta(seconds=5)).strftime('%Y-%m-%dT%H:%M:%SZ'),f'{1:064x}'))
        _,second=self.event(141,camera='other',age=150);self.video(2,'other',second)
        result=await self.data(passages=latest);self.assertEqual(len(result['items']),2);self.assertIsNone(result['next_offset']);video=result['items'][0]
        self.assertEqual(video['reading_count'],140);self.assertEqual(video['first_reading'],(self.now-timedelta(seconds=140)).isoformat());self.assertEqual(video['last_reading'],stamp)
        self.assertEqual(len({v['video_key'] for v in result['items']}),2)

    async def test_video_deduplication_precedes_pagination(self):
        self.reset();seed=None
        for n in range(1,106):
            ident,stamp=self.event(n*2,age=n*10);self.event(n*2+1,age=n*10);self.video(n,'test',stamp);seed=seed or ident
        first=await self.data(passages=seed);last=await self.data(passages=seed,offset=100)
        self.assertEqual(len(first['items']),100);self.assertEqual(len(last['items']),5);self.assertIsNone(last['next_offset'])
        self.assertEqual(len({v['video_key'] for v in first['items']+last['items']}),105);self.assertTrue(all(v['reading_count']==2 for v in first['items']+last['items']))


    async def test_temporal_scope_has_no_silent_row_limit(self):
        self.reset();self.second_camera();stamp=self.now.isoformat()
        rows=[(f'{n:032x}','test',stamp,'ZZ999ZZ',.95,'[0,0,1,1]') for n in range(100000)]
        with self.plates.database() as db:db.executemany('INSERT INTO plates VALUES (?,?,?,?,?,?)',rows)
        a,_=self.event(100001,'AB123CD',age=172800);self.event(100002,'AB123CV',camera='other',age=172810)
        with self.plates.database() as db:db.execute('UPDATE plates SET confidence=.99 WHERE id=?',(a,))
        result=await self.data(group='plate');self.assertEqual({v['plate'] for v in result['items']},{'ZZ999ZZ','AB123CD'})

if __name__=='__main__':unittest.main()
