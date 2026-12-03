# Copyright (C) 2026 LocalCamHub contributors; SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Desktop regressions shared with the original launcher, using only local fixtures."""
from pathlib import Path
import hashlib,json,shutil,sys,tempfile,unittest
from unittest.mock import patch,MagicMock
import pywintypes
from localcamhub_app.client import avvia_vid
from localcamhub_app.client import avvia_vid_update
from localcamhub_app.shared import video_certificate
from localcamhub_app.server import video_server as video

class LocalUpdate(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.root=Path(self.temp.name)
        video.init_config('127.0.0.1',self.root/'server')
        self.source=self.root/'source';self.source.mkdir()
        cert=self.root/'server'/'server.crt'
        import ssl
        fp=hashlib.sha256(ssl.PEM_cert_to_DER_cert(cert.read_text('ascii'))).hexdigest()
        shutil.copyfile(cert,self.source/'video-server.crt')
        (self.source/'avvia_vid.ini').write_text('[video]\nurl=https://127.0.0.1:9443\ncertificate=video-server.crt\ncertificate_sha256='+fp,encoding='utf8')
        (self.source/'avvia_vid.exe').write_bytes(b'version-one')
        self.patch=patch.object(avvia_vid_update,'local_root',return_value=self.root/'local')
        self.patch.start();self.publish()
    def tearDown(self): self.patch.stop();self.temp.cleanup()
    def publish(self):
        hashes={name:hashlib.sha256((self.source/name).read_bytes()).hexdigest() for name in avvia_vid_update.FILES}
        (self.source/'avvia_vid.release.json').write_text(json.dumps({'schema':1,'files':hashes}),encoding='utf-8-sig')
    def test_verified_release_uses_local_copy(self):
        first=avvia_vid_update.prepare(self.source)
        self.assertEqual((first/'avvia_vid.exe').read_bytes(),b'version-one')
        (self.source/'avvia_vid.exe').write_bytes(b'version-two');self.publish()
        second=avvia_vid_update.prepare(self.source)
        self.assertNotEqual(first,second)
        self.assertEqual((first/'avvia_vid.exe').read_bytes(),b'version-one')
    def test_incomplete_sync_preserves_current_release(self):
        first=avvia_vid_update.prepare(self.source)
        (self.source/'avvia_vid.exe').write_bytes(b'version-two');self.publish()
        (self.source/'video-server.crt').write_bytes(b'incomplete-sync')
        with self.assertRaises(ValueError): avvia_vid_update.prepare(self.source)
        self.assertEqual((first/'avvia_vid.exe').read_bytes(),b'version-one')
        self.assertFalse(any(p.name.startswith('incoming_') for p in (self.root/'local'/'versions').iterdir()))

class CertificateAccess(unittest.TestCase):
    def test_existing_user_trust_survives_managed_store_access_denied(self):
        def lookup(der,provider,location):
            if location==video_certificate.STORE_LOCATION:
                raise pywintypes.error(5,'CertOpenStore','Access denied')
            self.assertEqual(location,video_certificate.constants.CERT_SYSTEM_STORE_CURRENT_USER)
            self.assertEqual(provider,video_certificate.constants.CERT_STORE_PROV_SYSTEM)
            return True
        with patch.object(video_certificate,'_contains_certificate',side_effect=lookup):
            self.assertTrue(video_certificate.user_has_certificate(b'verified-leaf'))

    def test_access_denied_uses_official_user_import_for_same_leaf(self):
        written=[]
        def register(der,provider,location):
            if location==video_certificate.STORE_LOCATION:
                raise pywintypes.error(5,'CertOpenStore','Access denied')
            written.append((der,provider,location))
        with patch.object(video_certificate,'_register_certificate',side_effect=register), \
             patch.object(video_certificate,'user_has_certificate',return_value=True):
            video_certificate.register_user_certificate(b'verified-leaf')
        self.assertEqual(written,[(b'verified-leaf',video_certificate.constants.CERT_STORE_PROV_SYSTEM,
                                   video_certificate.constants.CERT_SYSTEM_STORE_CURRENT_USER)])

    def test_unrelated_crypto_errors_are_not_silently_ignored(self):
        with patch.object(video_certificate,'_register_certificate',
                          side_effect=pywintypes.error(13,'CertOpenStore','Invalid data')) as register:
            with self.assertRaises(pywintypes.error):
                video_certificate.register_user_certificate(b'verified-leaf')
            self.assertEqual(register.call_count,1)

class ClientApproval(unittest.TestCase):
    def test_pending_access_does_not_claim_joined_or_restart_watchdog(self):
        for status in ('pending','rejected','blocked','login_required','disconnected','expired','unregistered','unavailable','offline'):
            driver=MagicMock();driver.execute_script.return_value={'joined':False,'accessState':status,'videoMuted':True}
            self.assertFalse(avvia_vid.check_state(driver)['joined'])
    def test_permission_reconnect_has_bounded_grace_without_claiming_joined(self):
        driver=MagicMock();state={'joined':False,'accessState':'allowed','accessConnectingAt':1000000,'videoMuted':True};driver.execute_script.return_value=state
        with patch.object(avvia_vid.time,'time',return_value=1050):self.assertFalse(avvia_vid.check_state(driver)['joined'])
        with patch.object(avvia_vid.time,'time',return_value=1091),self.assertRaises(RuntimeError):avvia_vid.check_state(driver)
    def test_allowed_but_disconnected_media_still_triggers_watchdog(self):
        driver=MagicMock();driver.execute_script.return_value={'joined':False,'accessState':'allowed','videoMuted':True}
        with self.assertRaises(RuntimeError):avvia_vid.check_state(driver)

class ClientExit(unittest.TestCase):
    def run_exit(self,delay=0):
        opened=MagicMock();opened.is_set.return_value=False
        closing=MagicMock();closing.is_set.return_value=True
        log=MagicMock()
        with patch.object(sys,'argv',['avvia_vid','--pilot-seconds','60','--startup-delay',str(delay)]), \
             patch.object(avvia_vid,'read_config',return_value=('https://example.invalid',Path('certificate'), '0'*64)), \
             patch.object(avvia_vid,'verify_certificate_file',return_value=b'leaf'), \
             patch.object(avvia_vid,'acquire_mutex',return_value=1), \
             patch.object(avvia_vid,'verify_endpoint',side_effect=RuntimeError('offline')) as endpoint, \
             patch.object(avvia_vid.threading,'Event',side_effect=[opened,closing]), \
             patch.object(avvia_vid.ctypes,'WinDLL',return_value=MagicMock()):
            result=avvia_vid.main()
        return result,endpoint.call_count
    def test_exit_in_reconnect_backoff_is_success(self):
        result,calls=self.run_exit()
        self.assertEqual(result,0);self.assertEqual(calls,1)
    def test_delayed_start_can_exit_before_camera_or_network(self):
        result,calls=self.run_exit(120)
        self.assertEqual(result,0);self.assertEqual(calls,0)
    def test_left_meeting_does_not_raise_previous_camera_error(self):
        driver=MagicMock();driver.execute_script.return_value={'exitRequested':True,'joined':False,'error':'previous camera error'}
        self.assertTrue(avvia_vid.check_state(driver)['exitRequested'])
