"""Format policies, using only synthetic observations and temporary media."""
import base64
from datetime import datetime,timezone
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
GENERIC='AB12CDE'

def config(mode='it_standard',**kwargs):
    return {'plate_format':mode,'retention_days':14,'interval':1,'confidence':.8,'confirmations':2,
            'cameras':{NAME:{'enabled':True,'roi':[0,0,1,1],'record_video':False,'postprocess_motion':True}},**kwargs}

def item(text=VALID,**kwargs):
    return {'plate':text,'confidence':.95,'box':[.1,.2,.5,.3],
            'snapshot':base64.b64encode(JPEG).decode(),**kwargs}

class PlateFormatPolicyTests(unittest.TestCase):
    def test_legacy_default_is_international(self):
        self.assertEqual(plates.normalize({})['plate_format'],'international')
        self.assertTrue(plates.plate_matches_format(GENERIC,'international'))

    def test_supported_modes_are_exact_strings(self):
        for mode in ('international','it_standard'):
            self.assertEqual(plates.normalize({'plate_format':mode})['plate_format'],mode)
        for mode in ('','italy','IT_STANDARD',True,False,0,1,None,[],{},('it_standard',)):
            with self.subTest(kind=type(mode).__name__),self.assertRaises(ValueError):plates.normalize({'plate_format':mode})

    def test_it_standard_accepts_ordinary_pattern_only(self):
        for text in ('AA000AA','AB123CD','ZZ999ZZ'):
            self.assertTrue(plates.plate_matches_format(text,'it_standard'))
        for text in ('A1234BC','AB12CCD','AB1234C','AB123CD0','AB1234','AB12345'):
            self.assertFalse(plates.plate_matches_format(text,'it_standard'))

    def test_it_alphabet_is_checked_in_all_four_letter_slots(self):
        for character in 'ABCDEFGHJKLMNPRSTVWXYZ':
            for index in (0,1,5,6):
                text=list(VALID);text[index]=character
                self.assertTrue(plates.plate_matches_format(''.join(text),'it_standard'))
        for character in 'IOQU':
            for index in (0,1,5,6):
                text=list(VALID);text[index]=character
                self.assertFalse(plates.plate_matches_format(''.join(text),'it_standard'))

    def test_no_automatic_character_substitution_or_unicode_normalization(self):
        for text in ('AB12LCD','ABI23CD','AB１２３CD','ab123cd',' AB123CD','AB123CD\n'):
            self.assertFalse(plates.plate_matches_format(text,'it_standard'))

    def test_generic_policy_preserves_original_character_and_length_limits(self):
        for text in ('ABCDE','AB12CDE','123456789012'):
            self.assertTrue(plates.plate_matches_format(text,'international'))
        for text in ('AB12','1234567890123','ab123cd','AB-123CD',None,{},True):
            self.assertFalse(plates.plate_matches_format(text,'international'))
        for mode in ('unknown',None,True,[]):
            self.assertFalse(plates.plate_matches_format(VALID,mode))

class PlateFormatRecordTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup)
        self.base=Path(self.temp.name);self.rows=lambda:{'fixture':ROW}
        self.archive=camera_archive.Archive(self.base,self.rows);self.addCleanup(self.archive.close)
        self.archive.save({'enabled':True,'directory':str(self.base/'archive'),'sd_cameras':['fixture']})
        self.now=datetime(2026,10,26,12,0,tzinfo=timezone.utc)
        self.service=plates.Recognition(self.base,self.rows,lambda path:None,self.archive,clock=lambda:self.now)
        self.addCleanup(self.service.job.close)
        self.service.save(config())

    def count(self,table='plates'):
        with self.service.database() as db:return db.execute('SELECT COUNT(*) FROM '+table).fetchone()[0]

    def history(self,kind):
        value={'source':'synthetic-'+kind}
        if kind in ('live_postprocess','sd_postprocess'):
            spec=plate_secondpass.AnalysisSpec.from_config(NAME,self.service.config,requested_profile=plate_secondpass.DETAIL,
                capabilities={'_historical_detail':True})
            value.update(analysis_pass=spec.pass_token,live_config_revision=self.service.config_revision)
            value[kind]=True
            if kind=='sd_postprocess':value['sd_config_revision']=self.archive.sd_revision
        return value

    def test_invalid_live_text_never_creates_confirmations_media_or_database_rows(self):
        with patch.object(self.archive,'save_snapshot',side_effect=AssertionError('No media for invalid format')):
            for _ in range(4):self.service.record(NAME,[item(GENERIC)],frame=JPEG)
        self.assertEqual(self.service.observed,{})
        self.assertEqual(self.count(),0);self.assertEqual(self.count('plate_media'),0);self.assertEqual(self.count('plate_frames'),0)
        self.assertEqual(self.service.metrics['rejected_format:'+NAME],4)
        self.assertEqual(self.service.state['detections'],0)

    def test_invalid_historical_SD_text_is_rejected_before_confirmation_and_media(self):
        history=self.history('SD')
        with patch.object(self.archive,'save_snapshot',side_effect=AssertionError('No media for invalid format')):
            for _ in range(3):self.service.record(NAME,[item(GENERIC)],self.now.isoformat(),history,frame=JPEG)
        self.assertEqual(history['observed'],{});self.assertEqual(self.count(),0)
        self.assertEqual(self.service.metrics['historical_rejected_format:'+NAME],3)

    def test_invalid_live_postprocess_and_periodic_SD_text_use_the_same_policy(self):
        for kind in ('live_postprocess','sd_postprocess'):
            history=self.history(kind)
            with patch.object(self.archive,'save_snapshot',side_effect=AssertionError('No media for invalid format')):
                for _ in range(3):self.service.record(NAME,[item(GENERIC)],self.now.isoformat(),history,frame=JPEG)
            self.assertEqual(history['observed'],{})
        self.assertEqual(self.count(),0);self.assertEqual(self.count('plate_sources'),0)

    def test_valid_text_still_requires_distinct_frames_and_saves_both_images(self):
        self.service.record(NAME,[item(),item()],frame=JPEG)
        self.assertEqual(self.count(),0)
        self.service.record(NAME,[item()],frame=JPEG)
        self.assertEqual(self.count(),1);self.assertEqual(self.count('plate_media'),1);self.assertEqual(self.count('plate_frames'),1)
        with self.service.database() as db:
            crop,full=db.execute('SELECT m.image,f.image FROM plate_media m JOIN plate_frames f ON f.id=m.id').fetchone()
        self.assertTrue(self.archive.snapshot_path(crop).is_file());self.assertTrue(self.archive.snapshot_path(full).is_file())

    def test_international_can_still_store_generic_observations(self):
        self.service.save(config('international',confirmations=1))
        self.service.record(NAME,[item(GENERIC)],frame=JPEG)
        self.assertEqual(self.count(),1)

    def test_format_filter_does_not_relax_confidence_or_confirmation_thresholds(self):
        self.service.record(NAME,[item(confidence=.79)],frame=JPEG)
        self.assertEqual(self.service.observed,{})
        self.service.record(NAME,[item()],frame=JPEG)
        self.assertEqual(self.count(),0)
        self.service.record(NAME,[item()],frame=JPEG)
        self.assertEqual(self.count(),1)
        self.assertEqual(self.service.config['confidence'],.8);self.assertEqual(self.service.config['confirmations'],2)

    def test_saved_mode_round_trips_without_changing_other_configuration(self):
        restored=plates.Recognition(self.base,self.rows,lambda path:None,self.archive,clock=lambda:self.now)
        self.addCleanup(restored.job.close)
        self.assertEqual(restored.config,self.service.config)
        self.assertEqual(restored.config['plate_format'],'it_standard')
        self.assertEqual(restored.config['retention_days'],14)
        self.assertEqual(restored.config['cameras'][NAME]['record_video'],False)
        self.assertEqual(restored.config['cameras'][NAME]['postprocess_motion'],True)

    def test_older_client_omission_preserves_active_policy_and_its_revision(self):
        value=config();value.pop('plate_format');revision=self.service.config_revision
        self.service.save(value)
        self.assertEqual(self.service.config['plate_format'],'it_standard')
        self.assertEqual(self.service.config_revision,revision)
        self.assertEqual(json.loads(self.service.path.read_text())['plate_format'],'it_standard')

    def test_explicit_mode_change_increments_revision_and_revokes_old_postprocess(self):
        history=self.history('live_postprocess');before=self.service.config_revision
        self.service.save(config('international'))
        self.assertEqual(self.service.config_revision,before+1)
        with patch.object(self.archive,'save_snapshot',side_effect=AssertionError('Revoked work must not create images')):
            with self.assertRaises(ValueError):self.service.record(NAME,[item()],self.now.isoformat(),history,frame=JPEG)
        self.assertEqual(self.count(),0)

    def test_explicit_mode_change_revokes_old_SD_postprocess(self):
        history=self.history('sd_postprocess');self.service.save(config('international'))
        with patch.object(self.archive,'save_snapshot',side_effect=AssertionError('Revoked work must not create images')):
            with self.assertRaises(ValueError):self.service.record(NAME,[item()],self.now.isoformat(),history,frame=JPEG)
        self.assertEqual(self.count(),0)

    def test_invalid_mode_does_not_change_persisted_configuration_or_revision(self):
        before=self.service.path.read_bytes();revision=self.service.config_revision
        with self.assertRaises(ValueError):self.service.save(config(True))
        self.assertEqual(self.service.path.read_bytes(),before);self.assertEqual(self.service.config_revision,revision)

    def test_mode_is_diagnostic_but_rejected_text_is_not(self):
        self.service.record(NAME,[item(GENERIC)],frame=JPEG)
        with self.assertLogs(plates.LOG.name,level='INFO') as logs:self.service.report(True)
        payload=json.loads((self.base/'plate_diagnostics.json').read_text())
        self.assertEqual(payload['settings']['plate_format'],'it_standard')
        self.assertNotIn(GENERIC,json.dumps(payload));self.assertNotIn(GENERIC,'\n'.join(logs.output))

    def test_rejected_format_does_not_allocate_source_binding(self):
        self.service.config['confirmations']=1
        history=self.history('live_postprocess')
        for _ in range(2):self.service.record(NAME,[item(GENERIC)],self.now.isoformat(),history,frame=JPEG)
        self.assertEqual(self.count(),0);self.assertEqual(self.count('plate_sources'),0)
        self.assertEqual(history['saved'],{})

if __name__=='__main__':unittest.main()
