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
from localcamhub_app.cameras.hikvision.camera_native_sd_by_time import download_verified,ScopedWire

@media_tests
class Composition(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.assertTrue(Path(self.tmp.name).resolve().is_relative_to(Path(tempfile.gettempdir()).resolve()))
        self.addCleanup(self.tmp.cleanup);self.target=Path(self.tmp.name)/'output.mp4';self.records={'commands':[],'ranges':[],'peers':[]};self.calls=0
    def execute(self,name='av-complete.ts',duration=8,*,eof=True,max_bytes=10*1024**2,access=None,stop=None,deadline=None,override=None,channel=1,tail=0,delay=0,on_receive=None,event_override=None):
        data=fixture(name);e=event_override or event(data,duration,channel,tail=tail);self.original=dict(e)
        def authorize():
            self.calls+=1
            if access:access()
        return download_verified(ROW,e,self.target,BINARY,max_bytes,download_pipeline=override or pipeline._download,native_provider=provider,
             check_access=authorize,stop=stop,deadline=deadline,_wire_type=wire_factory(data,self.records,eof=eof,delay=delay,on_receive=on_receive))
    def assert_clean(self):
        self.assertEqual(list(Path(self.tmp.name).iterdir()),[])
        self.assertTrue(all(p.closed for p in self.records['peers']))
    def test_existing_bytime_login_clock_download_and_eof_are_reused(self):
        receipt=self.execute();self.assertTrue(receipt.recorded_av_streams_preserved);self.assertTrue(receipt.protocol_end_received)
        self.assertFalse(receipt.source_frame_completeness_proven);self.assertEqual(receipt.sha256,hashlib.sha256(self.target.read_bytes()).hexdigest())
        self.assertIn(0x20500,self.records['commands']);self.assertEqual(self.records['commands'].count(0x30102),1);self.assertIn(0x30103,self.records['commands'])
        self.assertGreater(self.calls,50);self.assertTrue(all(p.closed for p in self.records['peers']))
        schema=read_schema(BINARY,self.target,deadline=time.monotonic()+20);self.assertEqual([x[0] for x in schema],['video','audio','audio'])
    def test_two_video_and_two_audio_preserved(self):
        self.execute('two-video-two-audio.ts',duration=3)
        self.assertEqual([x[0] for x in read_schema(BINARY,self.target,deadline=time.monotonic()+20)],['video','video','audio','audio'])
    def test_logical_id_bounds_unchanged_and_tail_limited_to_native_end(self):
        data=fixture('av-complete.ts');e=event(data,tail=3);before=dict(e);self.execute(event_override=e)
        self.assertEqual(e,before);channel,start,end=self.records['ranges'][0]
        a=provider.instant(e['start']).astimezone();b=(provider.instant(e['end'])+timedelta(seconds=3)).astimezone()
        self.assertEqual(channel,1);self.assertEqual(start,(a.year,a.month,a.day,a.hour,a.minute,a.second));self.assertEqual(end,(b.year,b.month,b.day,b.hour,b.minute,b.second))
    def test_transport_tail_never_exceeds_five_seconds(self):
        data=fixture('av-complete.ts');e=event(data,tail=20);self.execute(event_override=e)
        b=(provider.instant(e['end'])+timedelta(seconds=5)).astimezone();self.assertEqual(self.records['ranges'][0][2],(b.year,b.month,b.day,b.hour,b.minute,b.second))
    def test_wrong_catalog_identity_cannot_connect(self):
        e=event(fixture('av-complete.ts'));e['id']='0'*64
        with self.assertRaises(ValueError):self.execute(event_override=e)
        self.assertEqual(self.records['peers'],[]);self.assert_clean()
    def test_invalid_channel_or_naive_time_cannot_connect(self):
        for change in ({'channel':True},{'channel':65},{'start':'2026-01-01T00:00:00'}):
            e=event(fixture('av-complete.ts'));e.update(change)
            with self.assertRaises(ValueError):self.execute(event_override=e)
        self.assertEqual(self.records['peers'],[]);self.assert_clean()
    def test_logged_in_lens_range_is_still_enforced(self):
        with self.assertRaises(provider.RecordingError):self.execute(channel=3)
        self.assertNotIn(0x30102,self.records['commands']);self.assert_clean()
    def test_missing_eof_never_publishes(self):
        with self.assertRaises(provider.RetryableRecordingError):self.execute(eof=False)
        self.assert_clean()
    def test_truncated_tail_with_eof_is_refused(self):
        with self.assertRaises((MediaValidationError,pipeline.RecordingError)):self.execute('av-truncated.ts')
        self.assert_clean()
    def test_false_duration_is_refused_by_unchanged_gate(self):
        with self.assertRaises(pipeline.RetryableRecordingError):self.execute(duration=12)
        self.assert_clean()
    def test_corrupt_video_and_each_audio_track_are_refused(self):
        for name in ('av-damaged-video.ts','av-corrupt-audio.ts','av-corrupt-second-audio.ts'):
            with self.subTest(name=name),self.assertRaises(MediaValidationError):self.execute(name)
            self.assert_clean()
    def test_lost_audio_or_video_never_publishes(self):
        def dropping(*args,**kwargs):kwargs['_preserve_av_streams']=False;return pipeline._download(*args,**kwargs)
        for name,duration in (('av-complete.ts',8),('two-video-two-audio.ts',3)):
            with self.assertRaises(StreamPreservationError):self.execute(name,duration,override=dropping)
            self.assert_clean()
    def test_quota_is_enforced_during_raw_and_combined_output(self):
        for limit in (260000,600000):
            with self.assertRaises((provider.RecordingError,pipeline.RecordingError)):self.execute(max_bytes=limit)
            self.assert_clean()
    def test_access_revoked_during_native_read_cleans(self):
        def deny():
            if 0x30103 in self.records['commands']:raise PermissionError('Synthetic revocation')
        with self.assertRaises(PermissionError):self.execute(access=deny)
        self.assert_clean()
    def test_cancel_during_native_read_cleans(self):
        stop=threading.Event()
        with self.assertRaises(MediaValidationCancelled):self.execute(stop=stop,on_receive=stop.set)
        self.assert_clean()
    def test_deadline_during_native_read_cleans(self):
        with self.assertRaises(MediaValidationDeadline):self.execute(deadline=time.monotonic()+.2,delay=.1)
        self.assert_clean()
    def test_invalid_numeric_deadline_does_not_connect(self):
        for deadline in (True,float('nan'),float('inf'),'later'):
            with self.assertRaises(ValueError):self.execute(deadline=deadline)
        self.assertEqual(self.records['peers'],[]);self.assert_clean()
    def test_preexisting_target_remains_untouched(self):
        self.target.write_bytes(b'original')
        with self.assertRaises(FileExistsError):self.execute()
        self.assertEqual(self.target.read_bytes(),b'original');self.assertEqual(self.records['peers'],[])
    def test_replacement_after_publication_preserved_and_owned_payload_deleted(self):
        moved=self.target.with_name('owned-renamed.mp4')
        def replace():
            if self.target.exists():
                self.target.rename(moved);self.target.write_bytes(b'unrelated');raise PermissionError('Synthetic revocation')
        with self.assertRaises(PermissionError):self.execute(access=replace)
        self.assertEqual(self.target.read_bytes(),b'unrelated');self.assertFalse(moved.exists())
    def test_second_authenticated_lens_uses_original_channel_and_token(self):
        self.execute(channel=2);self.assertEqual(self.records['ranges'][0][0],2)
    def test_lens_token_tampering_cannot_request_media(self):
        e=event(fixture('av-complete.ts'),channel=2);e['token']='NativeRecording_1'
        with self.assertRaises(provider.RecordingError):self.execute(event_override=e)
        self.assertNotIn(0x30102,self.records['commands']);self.assert_clean()
    def test_access_denied_before_login_does_not_connect(self):
        with self.assertRaises(PermissionError):self.execute(access=lambda:(_ for _ in ()).throw(PermissionError('Synthetic denial')))
        self.assertEqual(self.records['peers'],[]);self.assert_clean()

@windows_tests
class WriteSharing(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.assertTrue(Path(self.tmp.name).resolve().is_relative_to(Path(tempfile.gettempdir()).resolve()));self.addCleanup(self.tmp.cleanup)
        self.path=Path(self.tmp.name)/'owned.bin';self.path.write_bytes(b'owned-original')
        self.kernel=C.WinDLL('kernel32',use_last_error=True)
        self.kernel.CreateFileW.argtypes=[W.LPCWSTR,W.DWORD,W.DWORD,C.c_void_p,W.DWORD,W.DWORD,W.HANDLE];self.kernel.CreateFileW.restype=W.HANDLE
        self.kernel.WriteFile.argtypes=[W.HANDLE,C.c_void_p,W.DWORD,C.POINTER(W.DWORD),C.c_void_p];self.kernel.WriteFile.restype=W.BOOL
        self.kernel.CloseHandle.argtypes=[W.HANDLE];self.kernel.CloseHandle.restype=W.BOOL
    def writer(self):return self.kernel.CreateFileW(str(self.path),0x40000000,1|2|4,None,3,0,None)
    def test_win32_share_delete_writer_denied_while_lease_and_allowed_after_close(self):
        lease=OwnedFile(self.path)
        try:
            self.assertEqual(self.writer(),C.c_void_p(-1).value);self.assertEqual(C.get_last_error(),32)
            self.assertEqual(lease.sha256(),hashlib.sha256(b'owned-original').hexdigest())
            self.assertTrue(lease.matches(self.path))
        finally:lease.close()
        handle=self.writer();self.assertNotEqual(handle,C.c_void_p(-1).value)
        try:
            count=W.DWORD();self.assertTrue(self.kernel.WriteFile(handle,b'new',3,C.byref(count),None));self.assertEqual(count.value,3)
        finally:self.kernel.CloseHandle(handle)
        self.assertTrue(self.path.read_bytes().startswith(b'new'))
    def test_held_handle_hash_repeats_and_revocation_can_delete_own_file(self):
        lease=OwnedFile(self.path)
        try:
            self.assertEqual(lease.sha256(),lease.sha256())
            with self.assertRaises(PermissionError):lease.sha256(lambda:(_ for _ in ()).throw(PermissionError('Synthetic revoke')))
            lease.discard()
        finally:lease.close()
        self.assertFalse(self.path.exists())
    def test_existing_writer_prevents_sealing_publication(self):
        handle=self.writer();self.assertNotEqual(handle,C.c_void_p(-1).value)
        try:
            with self.assertRaises(OSError):OwnedFile(self.path)
        finally:self.kernel.CloseHandle(handle)
