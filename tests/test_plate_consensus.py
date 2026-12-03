"""Multi-frame consensus and opt-in format decoding, only with synthetic readings."""
import base64
from datetime import datetime,timedelta,timezone
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from localcamhub_app.server import camera_archive
from localcamhub_app.plates import plate_recognition as plates
from localcamhub_app.plates import plate_secondpass
from test_recordings import ROW

NAME='cam-ip-fixture-1'
JPEG=b'\xff\xd8synthetic-frame\xff\xd9'
VALID='AB123CD'
SOURCE='a'*64

def config(**kwargs):
    value={'plate_format':'it_standard','retention_days':14,'interval':1,'confidence':.8,'confirmations':2,'decision':'consensus',
           'cameras':{NAME:{'enabled':True,'roi':[0,0,1,1],'record_video':False,'postprocess_motion':True}}}
    value.update(kwargs);return value

def item(text=VALID,confidence=.95,box=(.1,.2,.5,.3),**kwargs):
    return {'plate':text,'confidence':confidence,'box':list(box),'snapshot':base64.b64encode(JPEG).decode(),**kwargs}

def alternatives(text,probability=.99,**positions):
    """Top-k per position; `positions` maps 'p<index>' to explicit pairs."""
    return [positions.get('p'+str(index),[[character,probability]]) for index,character in enumerate(text)]


class PureFunctionTests(unittest.TestCase):
    def test_defaults_choose_the_criterion_from_the_worker_without_decoding(self):
        # auto = exact for an older worker (unchanged), consensus for OCR-scored readings.
        value=plates.normalize({})
        self.assertEqual(value['decision'],'auto');self.assertIs(value['format_decode'],False)
        self.assertEqual(plates.normalize({'decision':'exact'})['decision'],'exact')
        for key,bad in (('decision','vote'),('decision',None),('decision',1),('format_decode',1),('format_decode','true'),('format_decode',None)):
            with self.subTest(key=key,bad=bad),self.assertRaises(ValueError):plates.normalize({key:bad})

    def test_old_worker_without_optional_fields_uses_the_frame_score_per_character(self):
        distributions,source,invalid=plates.character_distributions(item(),VALID,.7)
        self.assertEqual(source,'score');self.assertEqual(invalid,[])
        self.assertEqual(distributions,[{character:.7} for character in VALID])

    def test_char_probs_and_alternatives_are_preferred_in_order(self):
        reading=item(char_probs=[.9]*7)
        self.assertEqual(plates.character_distributions(reading,VALID,.5)[1],'char_probs')
        reading['alternatives']=alternatives(VALID,p6=[['D',.6],['0',.3],['_',.05]])
        distributions,source,invalid=plates.character_distributions(reading,VALID,.5)
        self.assertEqual(source,'alternatives');self.assertEqual(invalid,[])
        # Padding/symbols never vote; their mass only becomes residual.
        self.assertEqual(distributions[6],{'D':.6,'0':.3})

    def test_malformed_optional_fields_fall_back_and_are_reported(self):
        bad=(
            alternatives(VALID)[:6],
            alternatives(VALID,p0=[['X',.9]]),
            alternatives(VALID,p0=[['A',.4],['B',.5]]),
            alternatives(VALID,p0=[['A',.9],['B',.3]]),
            alternatives(VALID,p0=[['A',True]]),
            alternatives(VALID,p0=[['A',.6],['A',.3]]),
            alternatives(VALID,p0=[['AB',.6]]),
            alternatives(VALID,p0=[['A',float('nan')]]),
            alternatives(VALID,p0=[]),
            'AB123CD',{},
        )
        for value in bad:
            with self.subTest(value=repr(value)[:40]):
                _,source,invalid=plates.character_distributions(item(alternatives=value,char_probs=[.9]*7),VALID,.5)
                self.assertEqual(source,'char_probs');self.assertEqual(invalid,['alternatives'])
        for value in ([.9]*6,[.9]*6+[1.2],[.9]*6+[None],'x'):
            _,source,invalid=plates.character_distributions(item(char_probs=value),VALID,.5)
            self.assertEqual(source,'score');self.assertEqual(invalid,['char_probs'])

    def test_vote_is_per_position_mean_and_confidence_is_the_weakest_position(self):
        frames=[([{c:.99} for c in VALID],VALID),([{c:.99} for c in VALID],VALID),
                ([{c:.99} for c in 'AB1'] +[{'8':.5,'2':.48}]+[{c:.99} for c in '3CD'],'AB183CD')]
        text,confidence,masses=plates.consensus(frames)
        self.assertEqual(text,VALID)
        self.assertAlmostEqual(confidence,round((.99+.99+.48)/3,6))
        self.assertAlmostEqual(masses[3]['8'],.5/3)

    def test_format_decoding_conditions_on_allowed_characters_only(self):
        masses=[{c:.99} for c in 'AB123C']+[{'0':.6,'D':.38,'O':.01}]
        text,confidence=plates.decode_it_standard(masses)
        self.assertEqual(text,VALID)
        self.assertAlmostEqual(confidence,round(.38/(.38+.01),6),places=6)
        # No allowed candidate in a position: no guess at all.
        self.assertIsNone(plates.decode_it_standard([{c:.99} for c in 'AB123C']+[{'0':.99}]))
        self.assertIsNone(plates.decode_it_standard([{c:.99} for c in 'AB123CDE']))


class ConsensusRecordTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup)
        self.base=Path(self.temp.name);self.cameras=lambda:{'fixture':ROW}
        self.archive=camera_archive.Archive(self.base,self.cameras);self.addCleanup(self.archive.close)
        self.archive.save({'enabled':True,'directory':str(self.base/'archive'),'sd_cameras':['fixture']})
        self.now=datetime(2026,10,26,12,0,tzinfo=timezone.utc)
        self.service=plates.Recognition(self.base,self.cameras,lambda path:None,self.archive,clock=lambda:self.now)
        self.addCleanup(self.service.job.close)
        self.service.save(config())

    def table(self,table='plates'):
        with self.service.database() as db:return db.execute('SELECT * FROM '+table).fetchall()

    def metric(self,key):return self.service.metrics.get(key+':'+NAME,0)

    def history(self,kind=None):
        value={'source':SOURCE}
        if kind:
            spec=plate_secondpass.AnalysisSpec.from_config(NAME,self.service.config,requested_profile=plate_secondpass.DETAIL,capabilities={'_historical_detail':True})
            value.update(analysis_pass=spec.pass_token,live_config_revision=self.service.config_revision);value[kind]=True
        return value

    def stamp(self,seconds):return (self.now-timedelta(minutes=5)+timedelta(seconds=seconds)).isoformat()

    def test_old_worker_identical_frames_are_saved_once_with_both_images(self):
        self.service.record(NAME,[item()],frame=JPEG)
        self.assertEqual(self.table(),[]);self.assertEqual(self.metric('consensus_waiting'),1)
        self.service.record(NAME,[item()],frame=JPEG)
        saved=self.table();self.assertEqual(len(saved),1);self.assertEqual(saved[0][3],VALID)
        self.assertEqual(len(self.table('plate_media')),1);self.assertEqual(len(self.table('plate_frames')),1)
        self.assertEqual(self.table('plate_decodings'),[])
        for _ in range(3):self.service.record(NAME,[item()],frame=JPEG)
        self.assertEqual(len(self.table()),1);self.assertEqual(self.metric('deduplicated'),3)

    def test_parked_car_is_saved_once_while_it_stays_in_view(self):
        # 2026-11-30: a car standing in front of the camera was saved again every minute.
        tick=[1000.0]
        with patch.object(plates.time,'monotonic',side_effect=lambda:tick[0]):
            for _ in range(19):
                self.service.record(NAME,[item()],frame=JPEG)
                tick[0]+=10;self.now+=timedelta(seconds=10)
            self.assertEqual(len(self.table()),1)
            # 2026-12-02: back in the same spot a minute later it is still the same stay (find_stay).
            tick[0]+=61;self.now+=timedelta(seconds=61)
            for _ in range(2):self.service.record(NAME,[item()],frame=JPEG)
            self.assertEqual(len(self.table()),1)
            # More than an hour later the next passage is a new reading.
            tick[0]+=3700;self.now+=timedelta(seconds=3700)
            for _ in range(2):self.service.record(NAME,[item()],frame=JPEG)
            self.assertEqual(len(self.table()),2)

    def test_one_frame_never_confirms_twice(self):
        self.service.record(NAME,[item(),item()],frame=JPEG)
        self.assertEqual(self.table(),[]);self.assertEqual(self.metric('consensus_same_frame'),1)

    def test_character_probabilities_separate_the_detector_from_the_threshold(self):
        # Frame score .7 is capped by the detector; characters are confident.
        frames=[item(confidence=.7,char_probs=[.95]*7) for _ in range(2)]
        self.service.save(config(decision='exact'))
        for value in frames:self.service.record(NAME,[value],frame=JPEG)
        self.assertEqual(self.table(),[])
        self.service.save(config(decision='consensus'))
        for value in frames:self.service.record(NAME,[value],frame=JPEG)
        saved=self.table();self.assertEqual(len(saved),1);self.assertAlmostEqual(saved[0][4],.95)

    def test_weak_character_is_not_hidden_by_the_mean(self):
        weak=item(confidence=.9,char_probs=[.99]*6+[.5])
        for _ in range(3):self.service.record(NAME,[weak],frame=JPEG)
        self.assertEqual(self.table(),[]);self.assertEqual(self.metric('consensus_rejected_confidence'),2)

    def test_misread_frames_vote_instead_of_creating_a_second_plate(self):
        # Legacy exact matching saves both variants of the same vehicle.
        self.service.save(config(decision='exact',plate_format='international',confirmations=2))
        variant='AB128CD'
        for text in (VALID,variant,VALID,variant):self.service.record(NAME,[item(text)],frame=JPEG)
        self.assertEqual(sorted(row[3] for row in self.table()),[VALID,variant])
        other=tempfile.TemporaryDirectory();self.addCleanup(other.cleanup)
        base=Path(other.name);archive=camera_archive.Archive(base,self.cameras);self.addCleanup(archive.close)
        archive.save({'enabled':True,'directory':str(base/'archive'),'sd_cameras':['fixture']})
        service=plates.Recognition(base,self.cameras,lambda path:None,archive,clock=lambda:self.now);self.addCleanup(service.job.close)
        service.save(config(plate_format='international',confirmations=2))
        strong=lambda text,low:item(text,alternatives=alternatives(text,p3=[[text[3],.99]] if not low else [[text[3],.55],['2',.44]]))
        for text,low in ((VALID,False),('AB183CD',True),(VALID,False),('AB183CD',True),(VALID,False)):
            service.record(NAME,[strong(text,low)],frame=JPEG)
        with service.database() as db:texts=[row[0] for row in db.execute('SELECT plate FROM plates')]
        self.assertEqual(texts,[VALID])
        self.assertGreater(service.metrics.get('consensus_disagreeing_frames:'+NAME,0),0)

    def test_distant_boxes_are_different_vehicles(self):
        other='CD456EF'
        for _ in range(2):self.service.record(NAME,[item(),item(other,box=(.7,.7,.9,.8))],frame=JPEG)
        self.assertEqual(sorted(row[3] for row in self.table()),[VALID,other])

    def test_voted_text_must_still_match_the_format_without_decoding(self):
        zero=VALID[:6]+'0'
        reading=item(zero,alternatives=alternatives(zero,p6=[['0',.6],['D',.38],['O',.01]]))
        with patch.object(self.archive,'save_snapshot',side_effect=AssertionError('No media')):
            for _ in range(3):self.service.record(NAME,[reading],frame=JPEG)
        self.assertEqual(self.table(),[]);self.assertEqual(self.metric('consensus_rejected_format'),2)
        self.assertEqual(self.metric('format_decode_attempts'),0)

    def test_opt_in_format_decoding_keeps_the_ocr_text_and_marks_the_reading(self):
        self.service.save(config(format_decode=True))
        zero=VALID[:6]+'0'
        reading=item(zero,alternatives=alternatives(zero,p6=[['0',.6],['D',.38],['O',.01]]))
        for _ in range(2):self.service.record(NAME,[reading],frame=JPEG)
        saved=self.table();self.assertEqual(len(saved),1);self.assertEqual(saved[0][3],VALID)
        self.assertAlmostEqual(saved[0][4],round(.38/.39,6))
        decoding=self.table('plate_decodings')
        self.assertEqual([(row[0],row[1],row[3]) for row in decoding],[(saved[0][0],zero,'it_standard')])
        self.assertAlmostEqual(decoding[0][2],.6)
        for key in ('format_decode_attempts','format_decode_accepted','format_decode_changed','format_decoded_saved'):
            self.assertEqual(self.metric(key),1,key)
        # Purge removes the marking together with the reading.
        self.service.history_admin.delete_rows([(saved[0][0],saved[0][2],'','')])
        self.assertEqual(self.table('plate_decodings'),[]);self.assertEqual(self.service.consensus,{})

    def test_format_decoding_needs_alternatives_from_the_worker(self):
        self.service.save(config(format_decode=True))
        zero=VALID[:6]+'0'
        for _ in range(2):self.service.record(NAME,[item(zero,char_probs=[.99]*7)],frame=JPEG)
        self.assertEqual(self.table(),[]);self.assertEqual(self.metric('format_decode_unavailable'),1)

    def test_format_decoding_only_applies_to_the_italian_policy(self):
        self.service.save(config(format_decode=True,plate_format='international'))
        reading=item('AB12C0D',alternatives=alternatives('AB12C0D'))
        for _ in range(2):self.service.record(NAME,[reading],frame=JPEG)
        self.assertEqual([row[3] for row in self.table()],['AB12C0D']);self.assertEqual(self.table('plate_decodings'),[])

    def test_format_decoding_does_not_lower_the_threshold(self):
        self.service.save(config(format_decode=True))
        zero=VALID[:6]+'0'
        reading=item(zero,alternatives=alternatives(zero,p6=[['0',.6],['D',.2],['8',.1]]))
        for _ in range(3):self.service.record(NAME,[reading],frame=JPEG)
        self.assertEqual(self.table(),[]);self.assertEqual(self.metric('format_decode_rejected'),2)

    def test_a_track_never_yields_a_second_different_plate(self):
        self.service.save(config(confirmations=1))
        with patch.object(plates,'CONSENSUS_MAX_FRAMES',1):
            self.service.record(NAME,[item()],frame=JPEG)
            self.service.record(NAME,[item('AB123CB')],frame=JPEG)
        self.assertEqual([row[3] for row in self.table()],[VALID]);self.assertEqual(self.metric('consensus_conflict'),1)

    def test_historical_consensus_binds_every_contributing_source(self):
        history=self.history();other='b'*64
        self.service.record(NAME,[item()],self.stamp(0),history,frame=JPEG)
        history['source']=other
        self.service.record(NAME,[item()],self.stamp(1),history,frame=JPEG)
        self.assertEqual(len(self.table()),1)
        self.assertEqual(sorted(row[1] for row in self.table('plate_recording_sources')),[SOURCE,other])
        self.assertEqual(self.metric('historical_saved'),1)
        self.assertEqual(self.service.consensus,{})

    def test_decision_change_bumps_revision_and_revokes_postprocess(self):
        history=self.history('live_postprocess');before=self.service.config_revision
        self.service.save(config(decision='exact'))
        self.assertEqual(self.service.config_revision,before+1)
        with patch.object(self.archive,'save_snapshot',side_effect=AssertionError('Revoked work must not create images')):
            with self.assertRaises(ValueError):self.service.record(NAME,[item()],self.stamp(0),history,frame=JPEG)
        self.assertEqual(self.table(),[])

    def test_older_client_omission_preserves_decision_and_decoding(self):
        self.service.save(config(format_decode=True));revision=self.service.config_revision
        value=config();value.pop('decision')
        self.service.save(value)
        self.assertEqual(self.service.config['decision'],'consensus');self.assertIs(self.service.config['format_decode'],True)
        self.assertEqual(self.service.config_revision,revision)

    def test_postprocess_consensus_saves_once_with_source_fingerprint(self):
        history=self.history('live_postprocess')
        for second in (0,1,2):self.service.record(NAME,[item()],self.stamp(second),history,frame=JPEG)
        self.assertEqual(len(self.table()),1);self.assertEqual(len(self.table('plate_sources')),1)

    def test_diagnostics_have_policy_and_counters_but_no_plate_text(self):
        self.service.save(config(format_decode=True))
        zero=VALID[:6]+'0'
        for _ in range(2):self.service.record(NAME,[item(zero,alternatives=alternatives(zero,p6=[['0',.6],['D',.38],['O',.01]]))],frame=JPEG)
        with self.assertLogs(plates.LOG.name,level='INFO') as logs:self.service.report(True)
        payload=json.loads((self.base/'plate_diagnostics.json').read_text())
        self.assertEqual(payload['settings']['decision'],'consensus');self.assertIs(payload['settings']['format_decode'],True)
        self.assertEqual(payload['metrics']['format_decoded_saved:'+NAME],1)
        for text in (VALID,zero):
            self.assertNotIn(text,json.dumps(payload));self.assertNotIn(text,'\n'.join(logs.output))



import test_plate_access as fixtures


class DecodedPayload(unittest.IsolatedAsyncioTestCase):
    asyncSetUp=fixtures.Routes.asyncSetUp
    asyncTearDown=fixtures.Routes.asyncTearDown
    grant=fixtures.Routes.grant

    async def test_history_marks_format_decoded_readings_and_keeps_the_ocr_text(self):
        self.grant(True);now=datetime.now(timezone.utc).replace(microsecond=0)-timedelta(seconds=2)
        with self.plates.database() as db:
            for ident,text in (('1'*32,VALID),('2'*32,'EF456GH')):
                db.execute('INSERT INTO plates VALUES (?,?,?,?,?,?)',(ident,'test',now.isoformat(timespec='seconds'),text,.9,'[0,0,1,1]'))
                db.execute('INSERT INTO plate_media VALUES (?,?,?)',(ident,'','1'))
            db.execute('INSERT INTO plate_decodings VALUES (?,?,?,?)',('1'*32,VALID[:6]+'0',.6,'it_standard'))
        response=await self.client.get('/api/plate-events');self.assertEqual(response.status,200)
        items={item['id']:item for item in (await response.json())['items']}
        self.assertEqual(items['1'*32]['plate'],VALID);self.assertEqual(items['1'*32]['ocr_plate'],VALID)
        self.assertEqual(items['1'*32]['format_decoded'],{'ocr_text':VALID[:6]+'0','ocr_confidence':.6,'policy':'it_standard'})
        self.assertIsNone(items['2'*32]['format_decoded'])


if __name__=='__main__':unittest.main()
