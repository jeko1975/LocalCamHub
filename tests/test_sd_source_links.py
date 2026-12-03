"""Synthetic plate/SQLite/video fixtures: no devices, downloads or SDK calls."""
from datetime import datetime,timedelta,timezone
import hashlib
import json
from pathlib import Path
import unittest
from unittest.mock import patch
from localcamhub_app.plates import plate_secondpass
import test_plate_groups as fixtures


class Sources(unittest.IsolatedAsyncioTestCase):
    asyncSetUp=fixtures.Groups.asyncSetUp
    asyncTearDown=fixtures.Groups.asyncTearDown
    grant=fixtures.Groups.grant
    reset=fixtures.Groups.reset
    event=fixtures.Groups.event
    video=fixtures.Groups.video
    data=fixtures.Groups.data
    second_camera=fixtures.Groups.second_camera
    def clip(self,number=500,*,camera='test',lens='1',removed=False):
        archive=self.plates.archive
        if not archive.config['directory']:archive.save({'directory':str(self.base/'archive')})
        ident=f'{number:064x}';begin=(self.now-timedelta(minutes=4)).strftime('%Y-%m-%dT%H:%M:%SZ');end=(self.now+timedelta(minutes=1)).strftime('%Y-%m-%dT%H:%M:%SZ')
        relative=camera+'/20261026/'+ident+'.mp4';path=archive.owned_path(Path(archive.config['directory']),relative)
        path.parent.mkdir(parents=True,exist_ok=True)
        if not removed:path.write_bytes(b'synthetic-video')
        with archive.database() as db:
            db.execute('INSERT INTO files VALUES (?,?,?,?,?,?,?)',(ident,camera,begin,end,relative,15,int(removed)))
            if lens is not None:db.execute('INSERT INTO periodic_sd_files VALUES (?,?)',(ident,lens))
        return ident,path,begin,end
    def bind(self,file_id,event,stamp,*,text='AB123CD',camera='test',lens='1'):
        minute=str(int(datetime.fromisoformat(stamp).timestamp())//60)
        origin=hashlib.sha256((file_id+'cam-ip-'+camera+'-'+lens+text+minute).encode()).hexdigest()
        with self.plates.database() as db:db.execute('INSERT OR REPLACE INTO plate_sources VALUES (?,?)',(origin,event))
    async def test_rotation_retains_positive_source_and_same_video_deduplication(self):
        self.reset();first,a=self.event(1,age=1);second,b=self.event(2,age=81)
        file_id,path,begin,end=self.clip();self.bind(file_id,first,a);self.bind(file_id,second,b)
        before=await self.data(passages=first);self.assertEqual(len(before['items']),1);item=before['items'][0]
        self.assertTrue(item['video']);self.assertEqual(item['video_key'],file_id);self.assertEqual(item['reading_count'],2)
        archive=self.plates.archive
        with archive.database() as db:
            total=archive.usage(db,Path(archive.config['directory']),'sd')
            archive.make_room(db,Path(archive.config['directory']),total-path.stat().st_size,kind='sd')
            self.assertEqual(db.execute('SELECT removed FROM files WHERE id=?',(file_id,)).fetchone()[0],1)
        self.assertFalse(path.exists())
        after=await self.data(passages=first);self.assertEqual(len(after['items']),1);item=after['items'][0]
        self.assertFalse(item['video']);self.assertEqual(item['video_key'],file_id);self.assertEqual(item['reading_count'],2)
        self.assertEqual(item['sd_source'],{'key':file_id,'start':begin,'end':end,'lens':'1'})
        self.assertNotIn(str(path),json.dumps(after))
    async def test_original_ocr_is_used_after_human_alias_and_format_policy_is_unchanged(self):
        self.reset();event,stamp=self.event(1);file_id,*_=self.clip(removed=True);self.bind(file_id,event,stamp)
        (self.base/'plate_corrections.json').write_text(json.dumps({'version':1,'aliases':{'AB123CD':'EF456GH'}}))
        self.plates.config['plate_format']='it_standard'
        result=await self.data(passages=event);item=result['items'][0]
        self.assertEqual(item['plate'],'EF456GH');self.assertEqual(item['ocr_plate'],'AB123CD');self.assertEqual(item['sd_source']['key'],file_id)
        self.assertEqual(self.plates.config['plate_format'],'it_standard')
    async def test_time_overlap_without_hash_or_wrong_camera_lens_does_not_claim_identity(self):
        self.reset();event,stamp=self.event(1)
        self.clip(removed=True)
        wrong_lens,*_=self.clip(501,lens='2',removed=True);self.bind(wrong_lens,event,stamp)
        wrong_camera,*_=self.clip(502,camera='other',removed=True);self.bind(wrong_camera,event,stamp)
        with self.plates.database() as db:
            db.executemany('INSERT INTO plate_recording_sources VALUES (?,?,?)',[(event,wrong_lens,stamp),(event,wrong_camera,stamp)])
        result=await self.data(passages=event);item=result['items'][0]
        self.assertIsNone(item['video_key']);self.assertIsNone(item['sd_source']);self.assertEqual(item['sd_sources'],[])
    async def test_manual_legacy_sd_catalog_without_periodic_lens_still_requires_hash(self):
        self.reset();event,stamp=self.event(1);file_id,*_=self.clip(lens=None,removed=True);self.bind(file_id,event,stamp)
        result=await self.data(passages=event);self.assertEqual(result['items'][0]['sd_source']['key'],file_id)
    async def test_catalog_has_no_silent_candidate_limit_and_multiple_sources_are_distinct(self):
        self.reset();event,stamp=self.event(1)
        for number in range(1000,1120):self.clip(number,removed=True)
        last,*_=self.clip(9998,removed=True);other,*_=self.clip(9999,removed=True)
        self.bind(last,event,stamp);self.bind(other,event,stamp)
        result=await self.data(passages=event);self.assertEqual({v['video_key'] for v in result['items']},{last,other});self.assertEqual(len(result['items']),2)
        self.assertTrue(all(v['sd_source']['key']==v['video_key'] for v in result['items']))
    async def test_retained_live_video_and_original_sd_source_keep_distinct_source_keys(self):
        self.reset();event,stamp=self.event(1);sd_id,*_=self.clip(removed=True);self.bind(sd_id,event,stamp)
        live=self.video(700,'test',stamp);live_id=live.stem
        with self.plates.archive.database() as db:db.execute('INSERT INTO live_files VALUES (?,?,?)',(live_id,'1','mkv'))
        result=await self.data(passages=event);self.assertEqual({v['video_key'] for v in result['items']},{sd_id,live_id})
        source=next(v for v in result['items'] if v['video_key']==sd_id)
        self.assertFalse(source['video']);self.assertEqual(source['sd_source']['key'],sd_id)
        self.assertTrue(next(v for v in result['items'] if v['video_key']==live_id)['video'])
    async def test_revoked_recordings_and_plate_permissions_hide_source_metadata(self):
        self.reset();event,stamp=self.event(1);file_id,*_=self.clip(removed=True);self.bind(file_id,event,stamp)
        self.assertEqual((await self.data(passages=event))['items'][0]['sd_source']['key'],file_id)
        self.grant(True,{'all':['view'],'cameras':{}})
        self.assertEqual((await self.client.get('/api/plate-events',params={'passages':event})).status,403)
        self.assertEqual((await self.client.post('/api/plate-events/'+event+'/video',json={},headers=self.origin)).status,403)
        result=await self.data(group='plate');self.assertEqual(result['items'],[]);self.assertNotIn(file_id,json.dumps(result))
        self.grant(False)
        self.assertEqual((await self.client.get('/api/plate-events')).status,403)

    def sample(self):return [{'plate':'AB123CD','confidence':.95,'box':[.1,.1,.5,.3]}]
    def window(self,file_id,begin,end):
        with self.plates.archive.database() as db:db.execute('UPDATE files SET start=?,end=? WHERE id=?',(begin.isoformat(timespec='seconds'),end.isoformat(timespec='seconds'),file_id))
    def configure_history(self,confirmations=1):
        self.plates.config['confirmations']=confirmations
        self.plates.config['cameras']['cam-ip-test-1']={'enabled':True,'roi':[0,0,1,1],'record_video':False,'postprocess_motion':False}
        return plate_secondpass.AnalysisSpec.from_config('cam-ip-test-1',self.plates.config,requested_profile=plate_secondpass.LEGACY,capabilities={}).pass_token
    def bindings(self):
        with self.plates.database() as db:return db.execute('SELECT event,file_id,time FROM plate_recording_sources ORDER BY file_id').fetchall()
    async def test_confirmation_crosses_midnight_and_keeps_actual_frame_time_from_each_clip(self):
        self.reset();self.configure_history(2)
        midnight=datetime.now(timezone.utc).replace(hour=0,minute=0,second=0,microsecond=0)
        before=midnight-timedelta(seconds=2);after=midnight+timedelta(seconds=2)
        first,*_=self.clip(9000,removed=True);second,*_=self.clip(9001,removed=True);third,*_=self.clip(9002,removed=True)
        self.window(first,midnight-timedelta(minutes=1),midnight)
        self.window(second,midnight,midnight+timedelta(seconds=10))
        self.window(third,midnight+timedelta(seconds=3),midnight+timedelta(seconds=15))
        history={'source':first}
        self.plates.record('cam-ip-test-1',self.sample(),before.isoformat(),history)
        with self.plates.database() as db:self.assertEqual(db.execute('SELECT COUNT(*) FROM plates').fetchone()[0],0)
        history['source']=second;self.plates.record('cam-ip-test-1',self.sample(),after.isoformat(),history)
        history['source']=third;later=after+timedelta(seconds=3);self.plates.record('cam-ip-test-1',self.sample(),later.isoformat(),history)
        bound=self.bindings();self.assertEqual({r[1] for r in bound},{first,second,third});self.assertEqual(len({r[0] for r in bound}),1)
        self.assertEqual(next(r[2] for r in bound if r[1]==first),before.isoformat(timespec='seconds'))
        event=bound[0][0]
        result=await self.data(passages=event,start=midnight.isoformat(),end=(midnight+timedelta(days=1)).isoformat())
        self.assertEqual({row['video_key'] for row in result['items']},{first,second,third})
        original=next(row for row in result['items'] if row['video_key']==first)
        self.assertEqual(original['sd_source']['time'],before.isoformat(timespec='seconds'));self.assertGreater(original['time'],original['sd_source']['end'])
        self.grant(True,{'all':['view'],'cameras':{}})
        self.assertEqual((await self.client.get('/api/plate-events',params={'passages':event})).status,403)
    async def test_duplicate_across_minute_and_existing_origin_keep_durable_all_sources(self):
        self.reset();token=self.configure_history()
        instant=(self.now-timedelta(minutes=2)).replace(second=59,microsecond=0)
        first,*_=self.clip(9100,removed=True);second,*_=self.clip(9101,removed=True)
        self.window(first,instant-timedelta(seconds=30),instant+timedelta(seconds=1))
        self.window(second,instant+timedelta(seconds=1),instant+timedelta(seconds=50))
        self.plates.record('cam-ip-test-1',self.sample(),instant.isoformat(),{'source':first,'analysis_pass':token})
        later=instant+timedelta(seconds=20)
        self.plates.record('cam-ip-test-1',self.sample(),later.isoformat(),{'source':second,'analysis_pass':token})
        rows=self.bindings();self.assertEqual(len(rows),2);self.assertEqual(len({r[0] for r in rows}),1)
        event=rows[0][0]
        with self.plates.database() as db:db.execute('DELETE FROM plate_recording_sources WHERE file_id=?',(second,))
        # Existing origin branch without second-pass dedup must restore its link.
        self.plates.record('cam-ip-test-1',self.sample(),later.isoformat(),{'source':second})
        self.assertEqual({r[1] for r in self.bindings()},{first,second})
        result=await self.data(passages=event);self.assertEqual({row['video_key'] for row in result['items']},{first,second})
    async def test_confirmation_gap_excludes_old_vote_and_purge_removes_associations_without_backup(self):
        self.reset();self.configure_history(2);first,*_=self.clip(9200,removed=True);second,*_=self.clip(9201,removed=True)
        when=self.now-timedelta(minutes=2);history={'source':first}
        self.plates.record('cam-ip-test-1',self.sample(),when.isoformat(),history)
        history['source']=second;self.plates.record('cam-ip-test-1',self.sample(),(when+timedelta(seconds=16)).isoformat(),history)
        self.plates.record('cam-ip-test-1',self.sample(),(when+timedelta(seconds=17)).isoformat(),history)
        self.assertEqual({row[1] for row in self.bindings()},{second})
        through=datetime.now().astimezone().date().isoformat();admin=self.plates.history_admin
        preview=admin.preview(through,actor='synthetic-admin');admin.delete(preview['token'],actor='synthetic-admin')
        self.assertEqual(self.bindings(),[])
        self.assertEqual(list(self.base.glob('*backup*')),[])
    async def test_source_binding_and_reading_commit_roll_back_together(self):
        self.reset();self.configure_history();source,*_=self.clip(9300,removed=True)
        with patch.object(type(self.plates),'bind_recording_source',side_effect=OSError('synthetic-commit-failure')):
            with self.assertRaises(OSError):self.plates.record('cam-ip-test-1',self.sample(),self.now.isoformat(),{'source':source})
        with self.plates.database() as db:self.assertEqual(db.execute('SELECT COUNT(*) FROM plates').fetchone()[0],0)
        self.assertEqual(self.bindings(),[])
    async def check_source_order(self,outside_window):
        self.reset();midnight=self.now.replace(hour=0,minute=0,second=0,microsecond=0)
        if outside_window:self.now=midnight+timedelta(seconds=2)
        event,stamp=self.event(1)
        older,*_=self.clip(9400,removed=True);newer,*_=self.clip(9401,removed=True)
        if outside_window:
            begin=midnight-timedelta(minutes=2);end=midnight
            old_time=midnight-timedelta(seconds=20);new_time=midnight-timedelta(seconds=2)
            self.window(older,begin,end);self.window(newer,begin,end)
        else:
            old_time=self.now-timedelta(seconds=20);new_time=self.now-timedelta(seconds=2)
        with self.plates.database() as db:
            db.executemany('INSERT INTO plate_recording_sources VALUES (?,?,?)',[(event,older,old_time.isoformat()),(event,newer,new_time.isoformat())])
        params={'start':midnight.isoformat(),'end':(midnight+timedelta(days=1)).isoformat()} if outside_window else {}
        data=await self.data(passages=event,**params)
        self.assertEqual([row['video_key'] for row in data['items']],[newer,older])
        self.assertEqual(len({row['video_key'] for row in data['items']}),2)
        self.assertTrue(all([source['key'] for source in row['sd_sources']]==[newer,older] for row in data['items']))
        with self.plates.database() as db:self.assertEqual(db.execute('SELECT time FROM plates WHERE id=?',(event,)).fetchone()[0],stamp)
    async def test_multiple_rotated_sources_are_newest_first_despite_opaque_key_order(self):
        await self.check_source_order(False)
    async def test_explicit_only_sources_outside_legacy_interval_are_also_newest_first(self):
        await self.check_source_order(True)


if __name__=='__main__':unittest.main()
