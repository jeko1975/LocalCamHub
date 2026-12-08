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
# The validator Job allows exactly one process (ActiveProcessLimit=1), as for ffmpeg.exe.
# In a Windows venv sys.executable is a launcher that starts the real interpreter as a
# second process, which the Job refuses: run the base interpreter directly instead.
PYTHON=getattr(sys,'_base_executable',None) or sys.executable
RESULTS=[]
from localcamhub_app.cameras.hikvision.camera_native_sd_by_name import download_verified

@process_tests
class ProcessControl(unittest.TestCase):
    def run_process(self,source,*,stop=None,seconds=3,check=lambda:None,stderr_limit=65536):
        self.children=[]
        def factory(*args,**kwargs):
            child=subprocess.Popen(*args,**kwargs);self.children.append(child);return child
        began=time.monotonic()
        try:return _run_bounded([PYTHON,'-c',source],deadline=began+seconds,stop=stop,check=check,
            stderr_limit=stderr_limit,_popen=factory)
        finally:
            RESULTS.append({'test':self.id().split('.')[-1],'elapsed_s':time.monotonic()-began,
                'child_reaped':all(child.poll() is not None for child in self.children)})
    def test_running_decoder_process_cancellation_kills_and_reaps(self):
        stop=threading.Event();timer=threading.Timer(.2,stop.set);timer.start();self.addCleanup(timer.cancel)
        began=time.monotonic()
        with self.assertRaises(MediaValidationCancelled):self.run_process('import time; time.sleep(30)',stop=stop)
        self.assertLess(time.monotonic()-began,2);self.assertTrue(all(p.poll() is not None for p in self.children))
    def test_running_decoder_deadline_kills_and_reaps(self):
        began=time.monotonic()
        with self.assertRaises(MediaValidationDeadline):self.run_process('import time; time.sleep(30)',seconds=.2)
        self.assertLess(time.monotonic()-began,2);self.assertTrue(all(p.poll() is not None for p in self.children))
    def test_stderr_flood_is_bounded_and_reaped_without_retaining_text(self):
        with self.assertRaises(MediaValidationError):self.run_process('import sys,time; sys.stderr.write("x"*1000000); sys.stderr.flush(); time.sleep(30)',stderr_limit=1024)
        self.assertTrue(all(p.poll() is not None for p in self.children))
    def test_access_revoked_during_decode_process_is_reaped(self):
        began=time.monotonic()
        def check():
            if time.monotonic()-began>.2:raise PermissionError('Synthetic access revoked')
        with self.assertRaises(PermissionError):self.run_process('import time; time.sleep(30)',check=check)
        self.assertTrue(all(p.poll() is not None for p in self.children))
    def test_successful_short_process_no_spurious_job_race(self):self.run_process('pass')
    def test_zero_exit_with_error_level_diagnostics_is_not_accepted(self):
        with self.assertRaises(MediaValidationError):self.run_process('import sys; sys.stderr.write("synthetic-error"); sys.stderr.flush()')
    def test_schema_stdout_flood_is_bounded_and_reaped(self):
        children=[]
        def factory(*args,**kwargs):
            child=subprocess.Popen(*args,**kwargs);children.append(child);return child
        with self.assertRaises(MediaValidationError):
            _run_bounded([PYTHON,'-c','import sys,time; sys.stdout.write("x"*1000000); sys.stdout.flush(); time.sleep(30)'],
                deadline=time.monotonic()+3,stop=None,check=lambda:None,_popen=factory,_capture_stdout=True)
        self.assertTrue(children);self.assertTrue(all(p.poll() is not None for p in children))
    def real_ffmpeg(self,*,stop=None,seconds=3):
        children=[]
        def factory(*args,**kwargs):
            process=subprocess.Popen(*args,**kwargs);children.append(process);return process
        command=[BINARY,'-nostdin','-hide_banner','-loglevel','error','-re','-i',str(fixture_path('av-complete.ts')),
            '-map','0:v','-map','0:a?','-f','null','NUL']
        began=time.monotonic()
        try:_run_bounded(command,deadline=began+seconds,stop=stop,check=lambda:None,_popen=factory)
        finally:
            RESULTS.append({'test':self.id().split('.')[-1],'actual_ffmpeg':True,'elapsed_s':time.monotonic()-began,'child_reaped':all(p.poll() is not None for p in children)})
            self.assertTrue(children);self.assertTrue(all(p.poll() is not None for p in children))
    @unittest.skipUnless(MEDIA_AVAILABLE,MEDIA_REASON)
    def test_actual_ffmpeg_decode_cancelled_and_reaped_without_sound_output(self):
        stop=threading.Event();timer=threading.Timer(.2,stop.set);timer.start();self.addCleanup(timer.cancel)
        with self.assertRaises(MediaValidationCancelled):self.real_ffmpeg(stop=stop)
    @unittest.skipUnless(MEDIA_AVAILABLE,MEDIA_REASON)
    def test_actual_ffmpeg_decode_deadline_kills_and_reaps(self):
        with self.assertRaises(MediaValidationDeadline):self.real_ffmpeg(seconds=.2)
    def test_decoder_deadline_scales_with_duration_not_fixed30(self):
        # Inspect captured launch policy only; no wait or invented large fixture.
        seen=[]
        from localcamhub_app.cameras.hikvision import camera_native_sd_validation as validation
        def capture(command,**kwargs):seen.append((command,kwargs))
        began=time.monotonic()
        with patch.object(validation,'_run_bounded',side_effect=capture):validation.validate_full_decode(BINARY,'unused',300)
        self.assertGreaterEqual(seen[0][1]['deadline']-began,1799)
        command=seen[0][0];self.assertEqual(command[command.index('-map')+1],'0:v');self.assertIn('0:a?',command)
        self.assertNotIn('framehash',command)

class FinitePreflight(unittest.TestCase):
    INVALID=(True,False,float('nan'),float('inf'),-float('inf'),'60',object(),[],{},complex(1,0),10**400)
    def test_bounded_runner_invalid_deadline_cannot_start_process_or_check(self):
        from unittest.mock import Mock
        launch=Mock();check=Mock()
        for index,value in enumerate(self.INVALID+(None,)):
            with self.subTest(case=index),self.assertRaises(ValueError):
                _run_bounded(['unused'],deadline=value,stop=None,check=check,_popen=launch)
        launch.assert_not_called();check.assert_not_called()
    def test_full_decoder_invalid_duration_or_deadline_cannot_launch(self):
        with patch.object(validation,'_run_bounded') as launch:
            for index,value in enumerate(self.INVALID+(0,-1,301,None)):
                with self.subTest(duration=index),self.assertRaises(ValueError):validation.validate_full_decode(BINARY,'unused',value)
            for index,value in enumerate(self.INVALID):
                with self.subTest(deadline=index),self.assertRaises(ValueError):validation.validate_full_decode(BINARY,'unused',8,deadline=value)
            launch.assert_not_called()
    def test_duration_probe_invalid_timeout_and_deadline_cannot_launch(self):
        with patch.object(validation,'_run_bounded') as launch:
            for index,value in enumerate(self.INVALID+(0,-1,None)):
                with self.subTest(timeout=index),self.assertRaises(ValueError):validation.run_duration_probe(['unused'],value,lambda:None,deadline=time.monotonic()+20,stop=None)
            for index,value in enumerate(self.INVALID+(None,)):
                with self.subTest(deadline=index),self.assertRaises(ValueError):validation.run_duration_probe(['unused'],20,lambda:None,deadline=value,stop=None)
            launch.assert_not_called()
    def test_schema_and_fingerprint_invalid_limits_cannot_launch(self):
        with patch.object(streams,'_run_bounded') as launch:
            for index,value in enumerate(self.INVALID+(None,)):
                with self.subTest(deadline=index),self.assertRaises(ValueError):read_schema(BINARY,'unused',deadline=value)
            for index,value in enumerate(self.INVALID+(0,-1,None)):
                with self.subTest(timeout=index),self.assertRaises(ValueError):read_schema(BINARY,'unused',deadline=time.monotonic()+20,timeout=value)
            for index,value in enumerate(self.INVALID+(0,-1,None,301)):
                with self.subTest(duration=index),self.assertRaises(ValueError):fingerprints(BINARY,'unused',value,deadline=time.monotonic()+20)
            for index,value in enumerate(self.INVALID+(None,)):
                with self.subTest(fp_deadline=index),self.assertRaises(ValueError):fingerprints(BINARY,'unused',8,deadline=value)
            launch.assert_not_called()
    def test_private_all_streams_policy_rejects_non_boolean_before_provider(self):
        from unittest.mock import Mock
        provider=Mock()
        for index,value in enumerate((1,0,None,'true',float('nan'))):
            with self.subTest(case=index),self.assertRaises(pipeline.RecordingError):
                pipeline._download({}, {},'unused','unused',10000,native=True,_raw_provider=provider,_preserve_av_streams=value)
        provider.assert_not_called()
    @windows_tests
    def test_driver_invalid_deadline_or_session_deadline_never_uses_network_or_pipeline(self):
        from unittest.mock import Mock
        access=Mock();run=Mock()
        event={'native_size':2000,'channel':1,'start':'2026-01-01T00:00:00Z','end':'2026-01-01T00:00:08Z'}
        with tempfile.TemporaryDirectory() as folder,patch.object(native.socket,'create_connection') as connect:
            for index,value in enumerate(self.INVALID):
                with self.subTest(deadline=index),self.assertRaises(ValueError):
                    download_verified(protocol.session(),b'fixture',event,Path(folder)/'out.mp4',BINARY,10000,download_pipeline=run,check_access=access,deadline=value)
            for index,value in enumerate(self.INVALID+(None,)):
                session=protocol.session();session.deadline=value
                with self.subTest(session_deadline=index),self.assertRaises(ValueError):
                    download_verified(session,b'fixture',event,Path(folder)/'out.mp4',BINARY,10000,download_pipeline=run,check_access=access)
            connect.assert_not_called();run.assert_not_called();access.assert_not_called()

@windows_tests
class HandleOwnership(unittest.TestCase):
    def test_delete_disposition_is_bound_to_owned_file_not_replacement_name(self):
        with tempfile.TemporaryDirectory() as folder:
            target=Path(folder)/'owned';moved=Path(folder)/'moved'
            target.write_bytes(b'owned');lease=OwnedFile(target)
            try:
                target.rename(moved);target.write_bytes(b'foreign')
                self.assertFalse(lease.matches(target));self.assertTrue(lease.matches(moved));lease.discard()
            finally:lease.close()
            self.assertEqual(target.read_bytes(),b'foreign');self.assertFalse(moved.exists())
