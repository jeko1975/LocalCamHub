# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Offline regression: generated media only; no camera access or audio playback."""
from pathlib import Path
from datetime import datetime,timedelta
import ctypes as C
from ctypes import wintypes as W
import dataclasses,hashlib,os,struct,subprocess,sys,tempfile,threading,time,unittest
from unittest.mock import patch
from localcamhub_app.cameras.hikvision import camera_native as native
from localcamhub_app.cameras import native_recordings as provider
from localcamhub_app.cameras import sd_recordings as pipeline
import native_sd_test_support as protocol
from native_sd_test_support import (BINARY,ROW,fixture,fixture_path,event,wire_factory,frame,block,SYSTEM,NameSession,decode_evidence,exact_fixture_check,FixtureMismatch,media_tests,windows_tests,process_tests,MEDIA_AVAILABLE,MEDIA_REASON)
from localcamhub_app.cameras.hikvision.camera_native_sd_publication import OwnedFile,ReadSeal
from localcamhub_app.cameras.hikvision.camera_native_sd_validation import validate_full_decode,_run_bounded,hash_file,MediaValidationError,MediaValidationCancelled,MediaValidationDeadline
from localcamhub_app.cameras.hikvision.camera_native_sd_streams import read_schema,fingerprints,StreamPreservationError
from localcamhub_app.cameras.hikvision import camera_native_sd_validation as validation
from localcamhub_app.cameras.hikvision import camera_native_sd_streams as streams
ROOT=Path(__file__).resolve().parents[1]
RESULTS=[]
from localcamhub_app.cameras.hikvision.camera_native_sd_by_name import download_verified

def media_stream(data,end=True,trailing=b''):
    header=struct.pack('!4I',0,0,0,len(protocol.SYSTEM))+protocol.SYSTEM
    result=protocol.ACK+protocol.block(19,header)
    for offset in range(0,len(data),4096):result+=protocol.block(20,data[offset:offset+4096])
    return result+(protocol.block(21) if end else b'')+trailing

@media_tests
class Composition(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup)
        self.target=Path(self.tmp.name)/'output.mp4'
    def execute(self,fixture='av-complete.ts',duration=8,end=True,access=None,stop=None,trailing=b'',max_bytes=10*1024**2,pipeline_override=None):
        source=fixture_path(fixture)
        data=source.read_bytes();self.fake=protocol.Socket(media_stream(data,end,trailing),fragment=173);calls=[]
        def authorize():
            calls.append(1)
            if access:access()
        event={'native_size':len(data)+40,'channel':1,'start':'2026-01-01T00:00:00Z','end':f'2026-01-01T00:00:{duration:02d}Z'}
        record={'test':self.id().split('.')[-1],'fixture':fixture,'declared_duration_s':duration,'protocolEOF':end}
        try:
            with patch.object(native.socket,'create_connection',return_value=self.fake):
                receipt=download_verified(protocol.session(stop),b'fixture01.mp4',event,self.target,BINARY,max_bytes,
                    download_pipeline=pipeline_override or pipeline._download,check_access=authorize,stop=stop)
            record['accepted']=True;record['receipt']=dataclasses.asdict(receipt);return receipt
        except BaseException as error:
            record['accepted']=False;record['error_class']=type(error).__name__;record['duration_diagnostic']=getattr(error,'validation',None);raise
        finally:
            record['access_check_calls']=len(calls);record['socket_closed']=self.fake.closed
            record['remaining_paths']=[p.name for p in Path(self.tmp.name).iterdir()]
            RESULTS.append(record)
    def assert_clean(self):self.assertEqual(list(Path(self.tmp.name).iterdir()),[]);self.assertTrue(self.fake.closed)
    def test_complete_av_validates_both_raw_audio_tracks_and_retained_av_output(self):
        receipt=self.execute();self.assertTrue(receipt.all_raw_video_and_audio_decoded);self.assertTrue(receipt.all_output_video_and_audio_decoded)
        self.assertFalse(receipt.source_frame_completeness_proven);self.assertEqual(receipt.sha256,hash_file(self.target))
        evidence=decode_evidence(BINARY,self.target);self.assertEqual(evidence['decoded_frames'],80);self.assertEqual(evidence['decoded_span_s'],8)
        self.assertEqual([p.name for p in Path(self.tmp.name).iterdir()],['output.mp4'])
        schema=read_schema(BINARY,self.target,deadline=time.monotonic()+20)
        self.assertEqual([item[0] for item in schema],['video','audio','audio'])
        self.assertTrue(receipt.recorded_av_streams_preserved)
    def test_two_video_two_audio_all_preserved_with_equal_stream_fingerprints(self):
        receipt=self.execute('two-video-two-audio.ts',duration=3)
        schema=read_schema(BINARY,self.target,deadline=time.monotonic()+20)
        self.assertEqual([item[0] for item in schema],['video','video','audio','audio'])
        self.assertEqual([item[2:] for item in schema[:2]],[(160,96),(112,80)])
        self.assertTrue(receipt.recorded_av_streams_preserved)
    def test_lost_recorded_audio_stream_never_publishes(self):
        def dropping(*args,**kwargs):
            kwargs['_preserve_av_streams']=False
            return pipeline._download(*args,**kwargs)
        with self.assertRaises(StreamPreservationError):self.execute(pipeline_override=dropping)
        self.assert_clean()
    def test_lost_recorded_video_stream_never_publishes(self):
        def dropping(*args,**kwargs):
            kwargs['_preserve_av_streams']=False
            return pipeline._download(*args,**kwargs)
        with self.assertRaises(StreamPreservationError):self.execute('two-video-two-audio.ts',duration=3,pipeline_override=dropping)
        self.assert_clean()
    def test_unsupported_audio_codec_is_explicitly_refused(self):
        with self.assertRaises(StreamPreservationError):self.execute('unsupported-mp2.ts',duration=3)
        self.assert_clean()
    def test_replacement_target_survives_revocation_after_publication(self):
        moved=Path(self.tmp.name)/'moved-original.mp4'
        def revoke():
            if self.target.exists():
                self.target.rename(moved);self.target.write_bytes(b'unrelated-replacement')
                raise PermissionError('Synthetic post-publication revocation')
        with self.assertRaises(PermissionError):self.execute(access=revoke)
        self.assertEqual(self.target.read_bytes(),b'unrelated-replacement');self.assertFalse(moved.exists())
        self.assertEqual([p.name for p in Path(self.tmp.name).iterdir()],['output.mp4'])
    def test_replacement_target_is_not_certified_even_without_revocation(self):
        moved=Path(self.tmp.name)/'moved-original.mp4';changed=[]
        def replace():
            if self.target.exists() and not changed:
                changed.append(True);self.target.rename(moved);self.target.write_bytes(b'unrelated-replacement')
        with self.assertRaisesRegex(RuntimeError,'identity changed'):self.execute(access=replace)
        self.assertEqual(self.target.read_bytes(),b'unrelated-replacement');self.assertFalse(moved.exists())
    def test_revocation_after_publication_deletes_only_own_file(self):
        def revoke():
            if self.target.exists():raise PermissionError('Synthetic post-publication revocation')
        with self.assertRaises(PermissionError):self.execute(access=revoke)
        self.assert_clean()
    def test_missing_eof_cannot_publish_even_valid_av_bytes(self):
        with self.assertRaises(native.NativeNetworkError):self.execute(end=False)
        self.assert_clean()
    def test_raw_transfer_quota_failure_removes_owned_partial(self):
        with self.assertRaises(native.NativeError):self.execute(max_bytes=260000)
        self.assert_clean()
    def test_original_combined_raw_and_output_quota_is_preserved(self):
        with self.assertRaises(pipeline.RecordingError):self.execute(max_bytes=600000)
        self.assert_clean()
    def test_truncated_av_with_eof_rejected_and_cleaned(self):
        with self.assertRaises((MediaValidationError,pipeline.RecordingError)):self.execute('av-truncated.ts')
        self.assert_clean()
    def test_false_duration_original_gate_rejects_without_threshold_change(self):
        with self.assertRaises(pipeline.RetryableRecordingError) as caught:self.execute(duration=12)
        self.assertEqual(caught.exception.validation['expected_s'],12);self.assert_clean()
    def test_corrupt_video_payload_refused(self):
        with self.assertRaises(MediaValidationError):self.execute('av-damaged-video.ts')
        self.assert_clean()
    def test_silently_discarded_corrupt_video_is_not_certified_complete(self):
        receipt=self.execute('av-corrupt-video.ts')
        self.assertFalse(receipt.source_frame_completeness_proven)
        evidence=decode_evidence(BINARY,self.target)
        self.assertLess(evidence['decoded_frames'],80)
        with self.assertRaises(FixtureMismatch):exact_fixture_check(evidence,80,[i/10 for i in range(80)])
    def test_corrupt_first_audio_payload_refused_before_transcode(self):
        with self.assertRaises(MediaValidationError):self.execute('av-corrupt-audio.ts')
        self.assert_clean()
    def test_corrupt_second_audio_payload_also_refused(self):
        with self.assertRaises(MediaValidationError):self.execute('av-corrupt-second-audio.ts')
        self.assert_clean()
    def test_missing_frames_generic_decode_is_separate_from_fixture_oracle(self):
        receipt=self.execute('missing-frames.ts');self.assertFalse(receipt.source_frame_completeness_proven)
        evidence=decode_evidence(BINARY,self.target);self.assertEqual(evidence['decoded_frames'],64)
        with self.assertRaises(FixtureMismatch):exact_fixture_check(evidence,80,[i/10 for i in range(80)])
    def test_access_revoked_during_raw_reads_removes_owned_output(self):
        calls=[]
        def access():
            calls.append(1)
            if len(calls)>20:raise PermissionError('Synthetic access revoked')
        with self.assertRaises(PermissionError):self.execute(access=access)
        self.assert_clean()
    def test_preexisting_output_and_unrelated_raw_preserved(self):
        self.target.write_bytes(b'existing');raw=self.target.with_suffix('.sdk.part');raw.write_bytes(b'unrelated')
        with self.assertRaises(FileExistsError):self.execute()
        self.assertEqual(self.target.read_bytes(),b'existing');self.assertEqual(raw.read_bytes(),b'unrelated')
        self.assertEqual(self.fake.sent,[])
    def test_true_posteof_bytes_gap_stays_explicit(self):
        receipt=self.execute(trailing=b'UNINSPECTED-TRAILING-BYTES');self.assertFalse(receipt.source_frame_completeness_proven)
        self.assertEqual(bytes(self.fake.data),b'UNINSPECTED-TRAILING-BYTES')
