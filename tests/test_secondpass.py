# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Only fake SQLite rows and temporary files; no worker, SD or external network."""
from pathlib import Path
from datetime import datetime,timezone,timedelta
from contextlib import contextmanager
from unittest.mock import patch
import hashlib,json,sqlite3,tempfile,unittest
from localcamhub_app.plates import plate_secondpass as second
from localcamhub_app.plates import plate_recognition
from localcamhub_app.server import camera_archive

CHANNEL='cam-ip-one-1'
CONFIG={'interval':1,'confidence':.8,'confirmations':2,'retention_days':14,'cameras':{CHANNEL:{'enabled':True,'roi':[0,0,1,1]}}}
def spec(channel=CHANNEL,config=None,caps=None):
    return second.AnalysisSpec.from_config(channel,config or CONFIG,requested_profile=second.DETAIL,capabilities={'_historical_detail':True} if caps is None else caps)
def events_schema(db):
    db.executescript('CREATE TABLE plate_replay_files(id TEXT PRIMARY KEY,completed_at TEXT);CREATE TABLE plate_replay_pending(job TEXT,id TEXT PRIMARY KEY,camera TEXT,lens TEXT);')
def archive_schema(db):db.executescript('CREATE TABLE files(id TEXT PRIMARY KEY,camera TEXT,start TEXT,end TEXT,path TEXT,size INTEGER,removed INTEGER);CREATE TABLE live_files(id TEXT PRIMARY KEY,lens TEXT,format TEXT);')

class VersionBookkeeping(unittest.TestCase):
    def setUp(self):
        self.db=sqlite3.connect(':memory:');events_schema(self.db)
        self.db.execute('INSERT INTO plate_replay_files VALUES (?,?)',('a'*64,'2026-10-24T00:00:00Z'))
        self.db.execute('INSERT INTO plate_replay_pending VALUES (?,?,?,?)',('job-fixture','b'*64,'one','1'));self.db.commit()
        self.addCleanup(self.db.close)
    def mark(self,value,**changes):
        args={'reached_eof':True,'cancelled':False,'error_count':0,'capabilities':{'_historical_detail':True},'detail_executed':True,'completed_at':datetime.now(timezone.utc)};args.update(changes)
        with self.db:
            self.db.execute('BEGIN IMMEDIATE')
            return second.mark_completed(self.db,'a'*64,value,**args)
    def test_migration_is_additive_idempotent_and_legacy_is_not_detail(self):
        second.migrate(self.db);second.migrate(self.db)
        self.assertFalse(second.completed(self.db,'a'*64,spec()))
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM plate_replay_files').fetchone()[0],1)
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM plate_replay_pending').fetchone()[0],1)
        self.assertTrue(self.mark(spec()));self.assertTrue(self.mark(spec()))
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM plate_replay_versions').fetchone()[0],1)
    def test_completion_requires_eof_no_cancel_no_errors_and_actual_detail(self):
        second.migrate(self.db)
        for change in ({'reached_eof':False},{'cancelled':True},{'error_count':1},{'detail_executed':False},{'capabilities':{}},{'capabilities':{'_historical_detail':1}}):
            with self.subTest(change=change):self.assertFalse(self.mark(spec(),**change))
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM plate_replay_versions').fetchone()[0],0)
    def test_old_worker_can_only_record_actual_legacy_version(self):
        second.migrate(self.db);legacy=spec(caps={})
        self.assertEqual(legacy.profile,second.LEGACY)
        self.assertTrue(self.mark(legacy,capabilities={},detail_executed=False))
        self.assertFalse(second.completed(self.db,'a'*64,spec()))
    def test_hash_is_derived_validated_and_retention_does_not_change_analysis(self):
        changed={**CONFIG,'retention_days':7};self.assertEqual(spec().parameters_hash,spec(config=changed).parameters_hash)
        changed={**CONFIG,'confidence':.9};self.assertNotEqual(spec().parameters_hash,spec(config=changed).parameters_hash)
        for kwargs in ({'confidence':float('nan')},{'interval':True},{'confirmations':0},{'profile':'invented'},{'roi':(0,0,float('inf'),1)}):
            args={'channel':CHANNEL,'profile':second.DETAIL,'interval':1,'confidence':.8,'confirmations':2,'roi':(0,0,1,1)};args.update(kwargs)
            with self.subTest(kwargs=kwargs),self.assertRaises(ValueError):second.AnalysisSpec(**args)
        with self.assertRaises(TypeError):second.AnalysisSpec(CHANNEL,second.DETAIL,1,.8,2,(0,0,1,1),parameters_hash='forged')
    def test_failed_transaction_never_advances_version(self):
        second.migrate(self.db)
        try:
            with self.db:
                self.db.execute('BEGIN IMMEDIATE');second.mark_completed(self.db,'a'*64,spec(),reached_eof=True,cancelled=False,error_count=0,capabilities={'_historical_detail':True},detail_executed=True,completed_at=datetime.now(timezone.utc))
                raise sqlite3.OperationalError('fixture rollback')
        except sqlite3.OperationalError:pass
        self.assertFalse(second.completed(self.db,'a'*64,spec()))

class Selector(unittest.TestCase):
    def setUp(self):
        self.archive=sqlite3.connect(':memory:');self.plates=sqlite3.connect(':memory:');archive_schema(self.archive);events_schema(self.plates)
        self.addCleanup(self.archive.close);self.addCleanup(self.plates.close)
        self.now=datetime.now(timezone.utc).replace(microsecond=0)
    def row(self,char,*,camera='one',age=1,removed=0,live=False,done=True,pending=False):
        ident=char*64;start=self.now-timedelta(days=age)
        self.archive.execute('INSERT INTO files VALUES (?,?,?,?,?,?,?)',(ident,camera,start.isoformat(),(start+timedelta(minutes=1)).isoformat(),camera+'/20261024/'+ident+'.mp4',8,removed))
        if live:self.archive.execute('INSERT INTO live_files VALUES (?,?,?)',(ident,'1','mp4'))
        if done:self.plates.execute('INSERT INTO plate_replay_files VALUES (?,?)',(ident,self.now.isoformat()))
        if pending:self.plates.execute('INSERT INTO plate_replay_pending VALUES (?,?,?,?)',('other-job',ident,camera,'1'))
    def plan(self,**changes):
        args={'specs':{'one':spec()},'single_lens_cameras':{'one'},'recovery_state':{'phase':'completed'},'recovery_executing':False,'worker_capabilities':{'_historical_detail':True},'now':self.now,'retention_days':14,'limit':2};args.update(changes)
        return second.select_candidates(self.archive,self.plates,**args)
    def test_selector_reads_legacy_without_migrating_and_excludes_unsafe_files(self):
        self.row('a');self.row('b',live=True);self.row('c',removed=1);self.row('d',done=False);self.row('e',pending=True);self.row('f',age=15)
        self.archive.commit();self.plates.commit();before=self.plates.total_changes
        self.archive.execute('PRAGMA query_only=ON');self.plates.execute('PRAGMA query_only=ON')
        result=self.plan();self.assertEqual([candidate.ident for candidate in result['candidates']],['a'*64])
        self.assertEqual(self.plates.total_changes,before);self.assertFalse(second.has_table(self.plates,'plate_replay_versions'))
        self.assertFalse(result['cross_database_snapshot_atomic']);self.assertTrue(result['requires_lease_and_revalidation'])
    def test_queued_paused_prerestore_unknown_and_executing_recovery_are_blocked(self):
        self.row('a')
        for phase in second.BUSY|{'unknown',None}:
            with self.subTest(phase=phase):self.assertFalse(self.plan(recovery_state={'phase':phase})['runnable'])
        for phase in second.FINISHED:self.assertTrue(self.plan(recovery_state={'phase':phase})['runnable'])
        self.assertFalse(self.plan(recovery_executing=True)['runnable'])
    def test_cursor_reaches_candidate_after_first_thousand_non_candidates(self):
        for n in range(1001):
            ident=f'{n:064x}';camera='aaa' if n<1000 else 'one';start=(self.now-timedelta(days=1)).isoformat()
            self.archive.execute('INSERT INTO files VALUES (?,?,?,?,?,?,0)',(ident,camera,start,start,camera+'/'+ident+'.mp4',8))
            self.plates.execute('INSERT INTO plate_replay_files VALUES (?,?)',(ident,start))
        first=self.plan();self.assertEqual(first['scanned'],1000);self.assertEqual(first['candidates'],[]);self.assertIsNotNone(first['cursor'])
        last=self.plan(cursor=first['cursor']);self.assertEqual(last['scanned'],1);self.assertEqual(last['candidates'][0].ident,f'{1000:064x}');self.assertIsNone(last['cursor'])
    def test_worker_strict_capability_and_unknown_lens_are_not_eligible(self):
        self.row('a')
        for caps in ({},{'_historical_detail':False},{'_historical_detail':1},{'_historical_detail':'true'}):self.assertEqual(self.plan(worker_capabilities=caps)['reason'],'worker_unsupported')
        self.assertEqual(self.plan(single_lens_cameras=set())['candidates'],[])
    def test_only_matching_version_signature_is_completed(self):
        self.row('a');self.plates.commit();second.migrate(self.plates)
        with self.plates:
            self.plates.execute('BEGIN IMMEDIATE');second.mark_completed(self.plates,'a'*64,spec(),reached_eof=True,cancelled=False,error_count=0,capabilities={'_historical_detail':True},detail_executed=True,completed_at=self.now)
        self.assertEqual(self.plan()['candidates'],[])
        changed=spec(config={**CONFIG,'confidence':.9});self.assertEqual(len(self.plan(specs={'one':changed})['candidates']),1)

class Lease(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup);self.base=Path(self.temp.name)
        self.archive=camera_archive.Archive(self.base,lambda:{});self.addCleanup(self.archive.close)
        self.archive.save({'directory':str(self.base/'archive'),'max_gb':1});self.root=Path(self.archive.config['directory'])
        self.ident='a'*64;self.relative='one/20261024/'+self.ident+'.mp4';self.path=self.archive.owned_path(self.root,self.relative);self.path.parent.mkdir(parents=True);self.path.write_bytes(b'12345678')
        self.start='2026-10-24T00:00:00Z';self.end='2026-10-24T00:01:00Z'
        with self.archive.database() as db:db.execute('INSERT INTO files VALUES (?,?,?,?,?,?,0)',(self.ident,'one',self.start,self.end,self.relative,8))
        self.candidate=second.Candidate(self.ident,'one',self.start,self.end,self.relative,8,spec())
        self.directory_hash=hashlib.sha256(str(self.root.resolve()).encode()).hexdigest()
    def leased(self):return second.leased_candidate(self.archive,self.candidate,expected_directory_hash=self.directory_hash,recovery_state={'phase':'completed'},recovery_executing=False)
    def test_active_file_is_quota_protected_and_lease_released_on_exception(self):
        with self.assertRaises(RuntimeError):
            with self.leased() as path:
                self.assertEqual(path,self.path.resolve())
                with self.archive.database() as db:
                    with self.assertRaises(camera_archive.ArchiveError):self.archive.make_room(db,self.root,0)
                raise RuntimeError('fixture consumer failure')
        self.assertEqual(self.archive.read_leases,{})
    def test_stale_cross_database_plan_is_revalidated_before_read(self):
        self.path.write_bytes(b'changed')
        with self.assertRaises(ValueError):
            with self.leased():pass
        self.assertEqual(self.archive.read_leases,{})

class EventDedup(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup)
        self.service=plate_recognition.Recognition(Path(self.temp.name),lambda:{},lambda path:None);self.addCleanup(self.service.job.close)
        self.service.config=plate_recognition.normalize(CONFIG)
        self.anchor=datetime.now(timezone.utc).replace(second=0,microsecond=0)-timedelta(hours=1)
    def clear(self):
        with self.service.database() as db:
            for table in ('plate_sources','plate_media','plates'):db.execute('DELETE FROM '+table)
        self.service.metrics.clear()
    def confirm(self,source,stamp,*,text='AB123CD',channel=CHANNEL,versioned=False,history=None,box=(.1,.1,.4,.3)):
        history=history or {'source':source}
        if versioned:history['analysis_pass']=spec(channel,self.service.config).pass_token
        item={'plate':text,'confidence':.95,'box':list(box)}
        self.service.record(channel,[item],(stamp-timedelta(seconds=1)).isoformat(),history)
        self.service.record(channel,[item],stamp.isoformat(),history)
        return history
    def counts(self):
        with self.service.database() as db:return db.execute('SELECT COUNT(*) FROM plates').fetchone()[0],db.execute('SELECT COUNT(*) FROM plate_sources').fetchone()[0]
    def test_exact_same_source_is_idempotent_and_version_not_in_origin(self):
        self.confirm('a'*64,self.anchor);self.confirm('a'*64,self.anchor,versioned=True)
        self.assertEqual(self.counts(),(1,1))
    def test_anticipated_confirmation_crossing_minute_adds_alias_not_event(self):
        self.confirm('a'*64,self.anchor);self.confirm('a'*64,self.anchor-timedelta(seconds=1),versioned=True)
        self.assertEqual(self.counts(),(1,2))
    def test_changed_confirming_clip_adds_alias_not_event(self):
        self.confirm('a'*64,self.anchor);self.confirm('b'*64,self.anchor+timedelta(seconds=1),versioned=True)
        self.assertEqual(self.counts(),(1,2))
    def test_duplicate_never_allocates_snapshot_or_rotates_quota(self):
        self.confirm('a'*64,self.anchor)
        from unittest.mock import Mock
        archive=Mock();self.service.archive=archive
        history={'source':'b'*64,'analysis_pass':spec().pass_token};item={'plate':'AB123CD','confidence':.95,'box':[.1,.1,.4,.3],'snapshot':'eA=='}
        for offset in (0,1):self.service.record(CHANNEL,[item],(self.anchor+timedelta(seconds=offset)).isoformat(),history)
        self.assertEqual(self.counts(),(1,2));archive.save_snapshot.assert_not_called();archive.remove_snapshot.assert_not_called()
    def test_strict_symmetric_59_60_61_seconds_boundaries(self):
        for seconds in (-61,-60,-59,59,60,61):
            # Second reading elsewhere in the frame, so the parked-car stay (find_stay) does not apply.
            self.clear();self.confirm('a'*64,self.anchor);self.confirm('b'*64,self.anchor+timedelta(seconds=seconds),versioned=True,box=(.6,.6,.9,.8))
            self.assertEqual(self.counts()[0],1 if abs(seconds)<60 else 2,seconds)
    def test_parked_car_seen_in_many_clips_is_one_stay(self):
        # 2026-12-02: a car parked in front of the camera was saved once per SD clip (212 times).
        start=datetime.now(timezone.utc).replace(second=0,microsecond=0)-timedelta(hours=8)
        for n,minutes in enumerate((0,30,80,125,-50)):  # gaps under an hour, also out of order
            # SD clips are analysed as a versioned pass, the only path that deduplicates by history.
            self.confirm(f'{n:064x}',start+timedelta(minutes=minutes),box=(.1+n*.003,.1,.4,.3),versioned=True)
        self.assertEqual(self.counts(),(1,5))
        self.assertEqual(self.service.metrics.get('historical_stay_merged:'+CHANNEL),4)
        with self.service.database() as db:
            first,last=db.execute('SELECT first,last FROM plate_stays').fetchone()
        self.assertEqual((first,last),((start-timedelta(minutes=50)).isoformat(),(start+timedelta(minutes=125)).isoformat()))
        # More than an hour after the last sighting the car counts as a new passage.
        self.confirm('f'*64,start+timedelta(minutes=190),versioned=True)
        self.assertEqual(self.counts()[0],2)
    def test_same_plate_elsewhere_in_the_frame_is_a_new_reading(self):
        start=datetime.now(timezone.utc).replace(second=0,microsecond=0)-timedelta(hours=3)
        self.confirm('a'*64,start,versioned=True);self.confirm('b'*64,start+timedelta(minutes=5),box=(.13,.1,.43,.3),versioned=True)
        self.assertEqual(self.counts()[0],2)
        with self.service.database() as db:self.assertEqual(db.execute('SELECT COUNT(*) FROM plate_stays').fetchone()[0],0)
    def test_distinct_plate_camera_or_lens_is_not_collapsed(self):
        for text,channel in (('CD456EF',CHANNEL),('AB123CD','cam-ip-two-1'),('AB123CD','cam-ip-one-2')):
            self.clear();self.service.config['cameras'][channel]={'enabled':True,'roi':[0,0,1,1],'record_video':False}
            self.confirm('a'*64,self.anchor);self.confirm('b'*64,self.anchor+timedelta(seconds=1),text=text,channel=channel,versioned=True)
            self.assertEqual(self.counts()[0],2)
    def test_reprocessing_file_still_saves_a_new_plate(self):
        self.confirm('a'*64,self.anchor);history={'source':'a'*64,'analysis_pass':spec().pass_token}
        items=[{'plate':text,'confidence':.95,'box':[.1,.1,.4,.3]} for text in ('AB123CD','CD456EF')]
        for offset in (0,1):self.service.record(CHANNEL,items,(self.anchor+timedelta(seconds=offset)).isoformat(),history)
        self.assertEqual(self.counts()[0],2)
    def test_alias_and_ram_dedup_are_not_committed_on_database_rollback(self):
        self.confirm('a'*64,self.anchor);history={'source':'b'*64,'analysis_pass':spec().pass_token};item={'plate':'AB123CD','confidence':.95,'box':[.1,.1,.4,.3]}
        self.service.record(CHANNEL,[item],self.anchor.isoformat(),history);database=self.service.database
        @contextmanager
        def failed_commit():
            with database() as db:yield db;raise sqlite3.OperationalError('fixture commit failure')
        with patch.object(self.service,'database',side_effect=failed_commit):
            with self.assertRaises(sqlite3.OperationalError):self.service.record(CHANNEL,[item],(self.anchor+timedelta(seconds=1)).isoformat(),history)
        self.assertEqual(self.counts(),(1,1));self.assertNotIn((CHANNEL,'AB123CD'),history['saved'])
        self.service.record(CHANNEL,[item],(self.anchor+timedelta(seconds=2)).isoformat(),history);self.assertEqual(self.counts(),(1,2))
    def test_non_versioned_legacy_behavior_is_unchanged(self):
        self.confirm('a'*64,self.anchor);self.confirm('b'*64,self.anchor+timedelta(seconds=1))
        self.assertEqual(self.counts()[0],2)
    def test_forged_or_stale_config_pass_token_is_rejected(self):
        for token in ('unknown:'+'a'*64,second.DETAIL+':'+'0'*64):
            with self.assertRaises(ValueError):self.service.record(CHANNEL,[],self.anchor.isoformat(),{'source':'a'*64,'analysis_pass':token})
