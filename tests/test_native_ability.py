# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Capacita' native contro percorso SDK: fixture XML sintetiche, nessuna DLL ne' telecamera."""
from contextlib import contextmanager
import struct
import unittest
from unittest.mock import patch
from xml.etree import ElementTree as ET
from localcamhub_app.cameras import camera_control as control
from localcamhub_app.cameras.hikvision import camera_native as native
from localcamhub_app.cameras.hikvision import camera_native_ability as ability
from localcamhub_app.cameras.hikvision import camera_native_control_session as control_session
from localcamhub_app.cameras.hikvision import camera_native_errors as errors
from localcamhub_app.cameras.hikvision import camera_native_settings as settings
from localcamhub_app.cameras import sd_recordings as sd
from native_control_test_support import ROW,FakeCamera,FakeSDK,model_capabilities,no_vendor_sdk,sdk_view,wire_blobs

MODELS=('C6N','H8c','C90')
ROOTS={9:'CAMERAPARA',8:'AudioVideoCompressInfo',14:'VideoPicAbility'}
GROUPS={'image':9,'encoding':8,'osd':14,'motion':14}

# Vista letta da Settings.read_blob (encoding: vista SDK di camera_native_compresscfg_v30).
def raw(group):return sdk_view(group,wire_blobs()[settings.GROUPS[group][0]])

class Device:
    """Dispositivo in memoria con risposta fissa o eccezione al frame."""
    def __init__(self,reply=None,failure=None):self.reply=reply;self.failure=failure;self.sent=[]
    def command(self,command,body=b''):return struct.pack('!4I',32+len(body),0x63000000,0,command)+b'\0'*16+body
    @contextmanager
    def wire(self):
        device=self
        class Wire:
            def send(self,packet):device.sent.append(packet)
            def frame(self):
                if device.failure:raise device.failure
                return device.reply
        yield Wire()

class Fixtures(unittest.TestCase):
    def test_request_bytes_equal_sdk_request_for_each_root_and_lens(self):
        for code,root in ROOTS.items():
            for channel in (1,2):
                fake=FakeSDK();control.ability(fake.lib,7,code,root,channel)
                tail=ability.request(code,root,channel)
                with self.subTest(root=root,channel=channel):
                    self.assertEqual(fake.requests,[(code,tail[4:])]);self.assertEqual(struct.unpack_from('!I',tail)[0],code)

    def test_native_tree_equals_sdk_tree_for_three_models(self):
        for model in MODELS:
            fake=FakeSDK(model=model)
            for code,root in ROOTS.items():
                xml=model_capabilities()[model][code]
                for prefix in (b'',b'\0\0\0\x10'):
                    with self.subTest(model=model,root=root,prefix=prefix):
                        sdk_tree=control.ability(fake.lib,7,code,root,1);native_tree=ability.parse(prefix+xml+b'\0'*9,root)
                        self.assertEqual(native_tree.tag,root);self.assertEqual(ET.tostring(native_tree),ET.tostring(sdk_tree))

    def test_schema_fields_constraints_and_options_are_identical(self):
        for model in MODELS:
            fake=FakeSDK(model=model)
            for group,code in GROUPS.items():
                root=ROOTS[code];sdk_caps=control.ability(fake.lib,7,code,root,1)
                native_caps=ability.parse(model_capabilities()[model][code],root)
                with self.subTest(model=model,group=group):
                    expected=control.schema(group,raw(group),sdk_caps);actual=control.schema(group,raw(group),native_caps)
                    self.assertEqual(actual,expected);self.assertTrue(expected[0],'fixture senza campi')
                    if group=='encoding':self.assertEqual(set(expected[1]),{'main','sub'})

    def test_fixtures_exercise_model_differences(self):
        def keys(model,group):
            code=GROUPS[group];return {f['key'] for f in control.schema(group,raw(group),ability.parse(model_capabilities()[model][code],ROOTS[code]))[0]}
        self.assertIn('night_schedule',keys('H8c','image'));self.assertNotIn('night_schedule',keys('C6N','image'))
        self.assertNotIn('exposure_us',keys('C90','image'));self.assertNotIn('sub_efficiency',keys('C90','encoding'))
        c90=control.schema('motion',raw('motion'),ability.parse(model_capabilities()['C90'][14],'VideoPicAbility'))[0]
        area=next(f for f in c90 if f['key']=='area');self.assertEqual((area['rows'],area['columns']),(15,20))

class Outcomes(unittest.TestCase):
    def sdk(self,code):
        fake=FakeSDK(ability_error=code)
        try:return control.ability(fake.lib,7,14,'VideoPicAbility',1)
        except sd.RecordingError as error:return error
    def native(self,device):
        try:return ability.ability(device,14,'VideoPicAbility',1)
        except sd.RecordingError as error:return error
    def same(self,expected,actual):
        if isinstance(expected,ET.Element):
            self.assertIsInstance(actual,ET.Element);self.assertEqual(actual.tag,expected.tag)
        else:
            self.assertIs(type(actual),type(expected));self.assertEqual(str(actual),str(expected))

    def test_unsupported_answers_are_unavailable_like_sdk_17_23_1000(self):
        for code,status in ((17,13),(23,13),(1000,13),(23,17),(23,23),(1000,1000)):
            with self.subTest(code=code,status=status):
                self.same(self.sdk(code),self.native(Device(reply=(1,status,0,b''))))
        caps=self.native(Device(reply=(1,13,0,b'')))
        for group in ('image','osd','motion','encoding'):self.assertEqual(control.schema(group,raw(group),caps)[0],[])

    def test_network_failures_are_retryable_capability_errors_like_sdk(self):
        for code,failure in ((10,native.NativeNetworkError('Trasferimento SD in attesa della rete: riprovare.')),(7,native.NativeNetworkError('Collegamento SD non disponibile: riprovare.')),
                             (9,native.NativeNetworkError('La telecamera ha chiuso il trasferimento SD: riprovare.')),(8,native.NativeNetworkError('Invio del comando SD interrotto: riprovare.')),
                             (11,native.NativeError('Intestazione SD non valida.'))):
            with self.subTest(code=code):
                expected=self.sdk(code);self.assertIsInstance(expected,sd.RetryableRecordingError)
                self.same(expected,self.native(Device(failure=failure)))

    def test_unconfirmed_status_is_definitive_like_unknown_sdk_code(self):
        for status,returned in ((0,0),(99,0),(1,5),(13,1)):
            with self.subTest(status=status,returned=returned):
                expected=self.sdk(12);self.assertNotIsInstance(expected,sd.RetryableRecordingError)
                self.same(expected,self.native(Device(reply=(1,status,returned,b'<VideoPicAbility/>'))))

    def test_malformed_xml_is_unavailable_not_an_error(self):
        for data in (b'',b'no xml',b'<VideoPicAbility><OSD>',b'<!DOCTYPE x><VideoPicAbility/>',b'<VideoPicAbility><!-- c --></VideoPicAbility>',b'x'*(1024**2)+b'<VideoPicAbility/>'):
            with self.subTest(data=data[:24]):self.assertEqual(ability.parse(data,'VideoPicAbility').tag,'unavailable')
        # Dopo il NUL l'SDK non guarda piu': nemmeno il parser nativo.
        self.assertEqual(ability.parse(b'<VideoPicAbility><OSD/></VideoPicAbility>\0<!DOCTYPE>','VideoPicAbility').find('OSD').tag,'OSD')

    def test_wrong_root_is_a_deliberate_divergence_from_sdk(self):
        xml=b'<Other><OSD/></Other>';fake=FakeSDK(abilities={14:xml})
        self.assertEqual(control.ability(fake.lib,7,14,'VideoPicAbility',1).tag,'Other')
        self.assertEqual(ability.parse(xml,'VideoPicAbility').tag,'unavailable')

    def test_cache_shares_osd_and_motion_but_not_failures(self):
        cache={};device=Device(failure=native.NativeNetworkError('Lettura SD interrotta: riprovare.'))
        with self.assertRaises(sd.RetryableRecordingError):ability.ability(device,14,'VideoPicAbility',1,cache)
        self.assertEqual(cache,{})
        device.failure=None;device.reply=(1,1,0,model_capabilities()['C6N'][14])
        first=ability.ability(device,14,'VideoPicAbility',1,cache);self.assertIs(ability.ability(device,14,'VideoPicAbility',1,cache),first)
        self.assertEqual(len(device.sent),2)

    def test_invalid_requests_never_contact_the_device(self):
        device=Device(reply=(1,1,0,b'<CAMERAPARA/>'))
        for code,root in ((9,'VideoPicAbility'),(1,'BasicCapability'),(9,'CAMERAPARA"/><x')):
            with self.assertRaises(ValueError):ability.ability(device,code,root,1)
        for channel in (0,65,True,'1'):
            with self.assertRaises(sd.RecordingError) as raised:ability.ability(device,9,'CAMERAPARA',channel)
            self.assertEqual(str(raised.exception),errors.MESSAGES[errors.ABILITY])
        self.assertEqual(device.sent,[])

class Loopback(unittest.TestCase):
    def test_settings_ability_over_tcp_loopback_equals_sdk_for_each_lens(self):
        for model in MODELS:
            fake=FakeSDK(model=model)
            with FakeCamera(model=model,ability_prefix=b'\0\0\0\x2a') as camera,no_vendor_sdk():
                with control_session.session(ROW) as (lib,uid,first,count):
                    for lens in range(1,count+1):
                        for code,root in ROOTS.items():
                            with self.subTest(model=model,lens=lens,root=root):
                                self.assertEqual(ET.tostring(lib.ability(code,root,first+lens-1)),ET.tostring(control.ability(fake.lib,7,code,root,first+lens-1)))
                abilities=[entry for entry in camera.log if entry[0]==ability.ABILITY_COMMAND]
            self.assertTrue(all(valid for *_,valid in camera.log));self.assertEqual(len(abilities),3*count)
            self.assertEqual([tail[4:] for _,tail,_ in abilities],[request for _,request in fake.requests])

    def test_existing_settings_ability_agrees_on_successful_replies(self):
        # Sulle risposte valide il percorso attuale gia' coincide: il nuovo modulo cambia solo gli esiti d'errore.
        for model in MODELS:
            with FakeCamera(model=model),control_session.session(ROW) as (lib,uid,first,count):
                plain=settings.Settings(lib.device)
                for code,root in ROOTS.items():
                    with self.subTest(model=model,root=root):self.assertEqual(ET.tostring(plain.ability(code,root,first)),ET.tostring(lib.ability(code,root,first)))

if __name__=='__main__':unittest.main()
