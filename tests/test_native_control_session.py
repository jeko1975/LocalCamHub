# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Sessione nativa per camera_control contro il percorso SDK, su telecamera finta in loopback."""
import time
import unittest
from unittest.mock import patch
from localcamhub_app.cameras import camera_control as control
from localcamhub_app.cameras.hikvision import camera_native as native
from localcamhub_app.cameras.hikvision import camera_native_ability as ability
from localcamhub_app.cameras.hikvision import camera_native_control_session as control_session
from localcamhub_app.cameras.hikvision import camera_native_errors as errors
from localcamhub_app.cameras.hikvision import camera_native_settings as settings
from localcamhub_app.cameras import sd_recordings as sd
from native_control_test_support import ROW,FakeCamera,FakeSDK,no_vendor_sdk,public

GETS={value[0] for value in settings.GROUPS.values()}
ALLOWED=GETS|{ability.ABILITY_COMMAND,0x10100}

def sdk_run(request,**options):
    fake=FakeSDK(**options)
    with fake.installed():
        try:return public(control.run(dict(ROW),request,_native_settings=False)),fake
        except sd.RecordingError as error:return (type(error).__name__,str(error)),fake

def native_run(request,camera,deadline=control_session.DEADLINE_SECONDS):
    def opened(row):return control_session.session(row,_deadline_seconds=deadline)
    with patch.object(control,'settings_session',side_effect=opened),no_vendor_sdk('SDK caricato o sessione SDK aperta'):
        try:return public(control.run(dict(ROW),request,_native_settings=True))
        except sd.RecordingError as error:return (type(error).__name__,str(error))

class ReadParity(unittest.TestCase):
    def test_full_read_matches_sdk_for_three_models_and_each_lens(self):
        for model,lenses in (('C6N',1),('H8c',1),('C90',2)):
            for lens in range(1,lenses+1):
                request={'action':'read','lens':lens}
                expected,fake=sdk_run(request,model=model)
                with FakeCamera(model=model) as camera:actual=native_run(request,camera)
                with self.subTest(model=model,lens=lens):
                    self.assertEqual(actual,expected);self.assertEqual(expected['lenses'],lenses)
                    self.assertEqual(len(expected['groups']),5 if model=='C90' else 6)
                    self.assertEqual(expected['unavailable'],['Registrazione sulla microSD'] if model=='C90' else [])
                    self.assertEqual((camera.logins,camera.logouts,camera.bad_auth),(1,1,0));self.assertEqual(fake.logouts,1)
                    self.assertLessEqual(set(camera.commands()),ALLOWED)
                    # osd e motion condividono la stessa richiesta di capacita' nella sessione.
                    self.assertEqual(camera.commands().count(ability.ABILITY_COMMAND),3)

    def test_lens_beyond_login_count_is_rejected_like_sdk_before_any_read(self):
        request={'action':'read','lens':2}
        with self.assertRaisesRegex(ValueError,'Obiettivo non disponibile'):sdk_run(request,model='C6N')
        with FakeCamera(model='C6N') as camera,self.assertRaisesRegex(ValueError,'Obiettivo non disponibile'):native_run(request,camera)
        self.assertEqual(camera.commands(),[0x10100])

    def test_camera_closing_one_group_read_affects_only_that_group_like_sdk(self):
        request={'action':'read','lens':1}
        expected,_=sdk_run(request,model='H8c',read_errors={'encoding':9})
        with FakeCamera(model='H8c',close={0x110040}) as camera:actual=native_run(request,camera)
        self.assertEqual(actual,expected);self.assertEqual(expected['errors'],['Qualità video e audio']);self.assertEqual(camera.logouts,1)

    def test_unsupported_read_and_capabilities_become_unavailable_like_sdk(self):
        request={'action':'read','lens':1}
        expected,_=sdk_run(request,model='C6N',abilities={})
        with FakeCamera(model='C6N',abilities={}) as camera:actual=native_run(request,camera)
        self.assertEqual(actual,expected)
        self.assertEqual(expected['unavailable'],['Immagine e visione notturna','Nome, data e sovrimpressioni','Rilevamento movimento','Qualità video e audio'])

class Deadline(unittest.TestCase):
    def test_expired_deadline_fails_like_sdk_timeouts_and_still_logs_out(self):
        request={'action':'read','lens':1}
        expected,_=sdk_run(request,model='C6N',read_error=10)
        self.assertEqual(expected,('RetryableRecordingError','Telecamera occupata: rilettura delle impostazioni necessaria.'))
        started=time.monotonic()
        with FakeCamera(model='C6N',stall={0x111096}) as camera:actual=native_run(request,camera,deadline=2)
        self.assertEqual(actual,expected);self.assertLess(time.monotonic()-started,12)
        self.assertEqual(camera.logouts,1);self.assertEqual(camera.sessions,{})

    def test_settings_session_uses_the_same_80_second_budget(self):
        seen=[]
        class Probe(control_session.ControlSession):
            def login(self):seen.append(self.deadline-time.monotonic());raise native.NativeNetworkError('Collegamento SD non disponibile: riprovare.')
        with patch.object(control_session,'ControlSession',Probe),self.assertRaises(sd.RetryableRecordingError):
            with control_session.session(ROW):pass
        self.assertEqual(control_session.DEADLINE_SECONDS,80);self.assertTrue(79<seen[0]<=80)

class Reuse(unittest.TestCase):
    def test_each_run_opens_and_closes_its_own_session_without_keepalive(self):
        request={'action':'read','lens':1}
        with FakeCamera(model='C6N') as camera:
            first=native_run(request,camera);second=native_run(request,camera)
        self.assertEqual(first,second);self.assertEqual((camera.logins,camera.logouts,camera.bad_auth),(2,2,0))
        # Ogni comando usa una connessione TCP nuova: login, 6 GET (osd e motion separati), 3 capacita', logout.
        self.assertEqual(camera.connections,2*(1+6+3+1));self.assertLessEqual(set(camera.commands()),ALLOWED)

    def test_closed_session_cannot_be_reused_or_silently_relogged(self):
        with FakeCamera(model='C6N') as camera:
            device=control_session.ControlSession(ROW,deadline=time.monotonic()+20).login();device.close();device.close()
            before=len(camera.log)
            with self.assertRaisesRegex(native.NativeError,'Sessione SD non disponibile'):device.command(0x113026)
            # La password e' stata cancellata alla chiusura: un nuovo login viene rifiutato.
            with self.assertRaisesRegex(native.NativeError,'Accesso SD rifiutato'):device.login()
        self.assertEqual(len(camera.log),before);self.assertEqual((camera.logins,camera.logouts),(1,1))

    def test_plain_native_session_logs_out_even_after_its_deadline(self):
        # Diff 3a: camera_native.Session.close ha un margine proprio per il logout, come ControlSession.
        with FakeCamera(model='C6N') as camera:
            device=native.Session(ROW,deadline=time.monotonic()+20).login()
            device.deadline=time.monotonic()-1;device.close()
        self.assertEqual((camera.logins,camera.logouts),(1,1));self.assertEqual(camera.sessions,{})

    def test_login_reports_first_channel_and_count(self):
        for first,count in ((1,1),(1,2),(33,4)):
            with FakeCamera(first=first,count=count) as camera,control_session.session(ROW) as (lib,uid,start,lenses):
                self.assertEqual((uid,start,lenses),(0,first,count));self.assertTrue(lib.native_protocol)
            self.assertEqual(camera.logouts,1)

    def test_rejected_lens_layout_is_definitive_without_sdk_equivalent(self):
        with FakeCamera(first=1,count=0),self.assertRaises(sd.RecordingError) as raised:
            with control_session.session(ROW):pass
        self.assertNotIsInstance(raised.exception,sd.RetryableRecordingError);self.assertEqual(str(raised.exception),'Obiettivi SD non supportati dalla telecamera.')
        self.assertEqual(errors.reason(raised.exception),errors.UNSUPPORTED_LENSES)

    def test_rejected_lens_layout_still_releases_the_camera_session(self):
        # Diff 3b di docs/integration/ability-errors-session.md, applicato a camera_native.Session.login:
        # la sessione gia' aperta dalla telecamera viene chiusa prima di rifiutare la disposizione.
        with FakeCamera(first=1,count=0) as camera:
            try:
                with control_session.session(ROW):pass
            except sd.RecordingError:pass
        self.assertEqual(camera.sessions,{})

if __name__=='__main__':unittest.main()
