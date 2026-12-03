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
from localcamhub_app.cameras.hikvision.camera_native_sd_by_time import download_verified as by_time
from localcamhub_app.cameras.hikvision.camera_native_sd_by_name import download_verified as by_name
from localcamhub_app.cameras.hikvision.camera_native_sd_sealed import validate_initial,seal_prepared
SHARING={}

@media_tests
class BothDrivers(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.assertTrue(Path(self.tmp.name).resolve().is_relative_to(Path(tempfile.gettempdir()).resolve()));self.addCleanup(self.tmp.cleanup)
        self.base=Path(self.tmp.name);self.data=fixture('av-complete.ts')
    def run_driver(self,kind,*,override=None,access=lambda:None):
        target=self.base/(kind+'.mp4');self.target=target
        if kind=='by-time':
            record={'commands':[],'ranges':[],'peers':[]}
            return by_time(ROW,event(self.data),target,BINARY,10*1024**2,download_pipeline=override or pipeline._download,native_provider=provider,check_access=access,_wire_type=wire_factory(self.data,record))
        return by_name(NameSession(self.data),b'synthetic01.mp4',event(self.data),target,BINARY,10*1024**2,download_pipeline=override or pipeline._download,check_access=access)
    def test_both_complete_receipts_bind_byte_count_and_hash_to_sealed_object(self):
        for kind in ('by-time','by-name'):
            with self.subTest(kind=kind):
                result=self.run_driver(kind)
                self.assertEqual(result.bytes_written,self.target.stat().st_size);self.assertEqual(result.sha256,hashlib.sha256(self.target.read_bytes()).hexdigest())
                self.assertTrue(result.recorded_av_streams_preserved);self.assertFalse(result.source_frame_completeness_proven)
    def test_root_prelease_wrong_length_mutation_rejected_by_both(self):
        for kind in ('by-time','by-name'):
            evidence={}
            def changed(*args,**kwargs):
                size=pipeline._download(*args,**kwargs);path=Path(args[2])
                with ReadSeal(path) as seal:before=seal.identity
                path.write_bytes(b'synthetic-invalid-after-validation-'*100)
                with ReadSeal(path) as seal:evidence['same_id']=seal.identity==before
                return size
            with self.subTest(kind=kind),self.assertRaises(StreamPreservationError):self.run_driver(kind,override=changed)
            self.assertTrue(evidence['same_id']);self.assertFalse(self.target.exists())
    def test_root_prelease_same_length_mutation_rejected_by_both(self):
        for kind in ('by-time','by-name'):
            evidence={}
            def changed(*args,**kwargs):
                size=pipeline._download(*args,**kwargs);path=Path(args[2])
                with ReadSeal(path) as seal:before=seal.identity;length=seal.size()
                path.write_bytes((b'synthetic-corrupt-same-length-'*((length//30)+2))[:length])
                with ReadSeal(path) as seal:evidence.update(same_id=seal.identity==before,same_length=seal.size()==length)
                return size
            with self.subTest(kind=kind),self.assertRaises(MediaValidationError):self.run_driver(kind,override=changed)
            self.assertTrue(evidence['same_id']);self.assertTrue(evidence['same_length']);self.assertFalse(self.target.exists())
    def test_replacement_in_validation_lease_gap_is_preserved_by_both(self):
        for kind in ('by-time','by-name'):
            evidence={}
            def replaced(*args,**kwargs):
                size=pipeline._download(*args,**kwargs);path=Path(args[2]);moved=path.with_name('moved-original.mp4')
                path.rename(moved);path.write_bytes(b'unrelated replacement')
                evidence.update(replacement=path,original=moved);return size
            with self.subTest(kind=kind),self.assertRaises(StreamPreservationError):self.run_driver(kind,override=replaced)
            self.assertEqual(evidence['replacement'].read_bytes(),b'unrelated replacement');self.assertFalse(self.target.exists())
    def test_replacement_after_publication_is_not_deleted_by_either(self):
        for kind in ('by-time','by-name'):
            target=self.base/(kind+'.mp4');moved=self.base/(kind+'-owned-moved.mp4')
            def replace():
                if target.exists():target.rename(moved);target.write_bytes(b'unrelated final');raise PermissionError('Synthetic revoke')
            with self.subTest(kind=kind),self.assertRaises(PermissionError):self.run_driver(kind,access=replace)
            self.assertEqual(target.read_bytes(),b'unrelated final');self.assertFalse(moved.exists())

@media_tests
class RealSharing(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.assertTrue(Path(self.tmp.name).resolve().is_relative_to(Path(tempfile.gettempdir()).resolve()));self.addCleanup(self.tmp.cleanup)
        self.path=Path(self.tmp.name)/'raw.ts';self.path.write_bytes(fixture('av-complete.ts'))
    def test_actual_ffmpeg_path_read_under_read_seal_and_measure_delete_lease(self):
        with ReadSeal(self.path) as seal:
            schema=read_schema(BINARY,self.path,deadline=time.monotonic()+20)
            hashes=fingerprints(BINARY,self.path,8,deadline=time.monotonic()+20)
            self.assertEqual(len(schema),3);self.assertEqual(len(hashes),3)
            with self.assertRaises(OSError):self.path.rename(self.path.with_suffix('.moved'))
            SHARING['ffmpeg_read_seal_readable']=True
        with OwnedFile(self.path):
            try:read_schema(BINARY,self.path,deadline=time.monotonic()+20)
            except MediaValidationError:SHARING['ffmpeg_delete_lease_readable']=False
            else:SHARING['ffmpeg_delete_lease_readable']=True
    def test_same_object_upgrade_hash_size_and_handle_publication(self):
        target=self.path.with_name('published.ts')
        seal=ReadSeal(self.path);identity=seal.identity;digest=seal.sha256();size=seal.size()
        lease=seal.upgrade()
        try:
            self.assertEqual(lease.identity,identity);self.assertEqual(lease.sha256(),digest);self.assertEqual(lease.size(),size)
            lease.publish(target);self.assertTrue(lease.matches(target));self.assertFalse(self.path.exists())
        finally:lease.close();seal.close()
    def test_publication_refuses_existing_target(self):
        target=self.path.with_name('existing.ts');target.write_bytes(b'unrelated')
        lease=ReadSeal(self.path).upgrade()
        try:
            with self.assertRaises(OSError):lease.publish(target)
            self.assertEqual(target.read_bytes(),b'unrelated')
        finally:lease.close()
