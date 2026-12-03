# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Tabella esiti nativi -> messaggi SDK: stessi testi e stessa classe di ripetizione."""
from contextlib import contextmanager
from pathlib import Path
import re
import struct
import unittest
from unittest.mock import patch
from localcamhub_app.cameras import camera_control as control
from localcamhub_app.cameras.hikvision import camera_native as native
from localcamhub_app.cameras.hikvision import camera_native_control_session as control_session
from localcamhub_app.cameras.hikvision import camera_native_errors as errors
from localcamhub_app.cameras import sd_recordings as sd
from native_control_test_support import ROW,FakeCamera,FakeSDK,frame,no_vendor_sdk,wire_blobs
from runtime_test_support import runtime_source

# Testi usati solo da ricerca/scaricamento microSD, mai da camera_control.
SD_ONLY={
    'Lettura della telecamera SD non disponibile.','Ora della telecamera SD non valida.','Ricerca SD rifiutata dalla telecamera.',
    'Troppi filmati: scegliere un intervallo minore.','Elenco SD non valido.','Elenco SD incompleto.','Metadati del filmato SD non validi.',
    'Richiesta SD temporaneamente rifiutata dalla telecamera: riprovare.','La telecamera non consente il download SD.',
    'Intestazione video SD non supportata.','La telecamera non ha completato il filmato SD: riprovare.','Filmato oltre lo spazio disponibile.',
    'Salvataggio non confermato.'}  # interno a write_blob, sempre riconvertito in RecordingError
# Testi di camera_native_settings non legati al trasporto: restano invariati e coincidono con camera_control.
UNCHANGED={'Tipo di flusso non supportato: nessuna modifica eseguita.','Versione dei parametri non compatibile: nessuna modifica eseguita.',
           'Revisione dei parametri non valida: nessuna modifica eseguita.','Impostazioni da rileggere prima del salvataggio.',
           'Impostazioni cambiate da un altro accesso. Rileggere prima di salvare.'}

class Device:
    """Dispositivo in memoria: GET con risposta fissa o eccezione; SET con conferma o eccezione propria."""
    def __init__(self,reply=(1,1,0,bytes(68)),failure=None,ack=(1,1,0,b''),set_failure=None):
        self.reply=reply;self.failure=failure;self.ack=ack;self.set_failure=set_failure;self.sent=[]
    def command(self,command,body=b''):return struct.pack('!4I',32+len(body),0x63000000,0,command)+b'\0'*16+body
    @contextmanager
    def wire(self):
        device=self
        class Wire:
            def send(self,packet):self.packet=packet;device.sent.append(packet)
            def frame(self):
                command=struct.unpack_from('!I',self.packet,12)[0]
                if command==0x113027:
                    if device.set_failure:raise device.set_failure
                    return device.ack
                if device.failure:raise device.failure
                return device.reply
        yield Wire()

def outcome_of(call):
    try:return ('ok',call())
    except sd.RecordingError as error:return (type(error).__name__,str(error))

class Table(unittest.TestCase):
    def test_every_native_error_text_is_classified(self):
        found=set()
        for name in ('camera_native.py','camera_native_settings.py'):
            source=runtime_source(name).read_text(encoding='utf-8')
            found|=set(re.findall(r"(?:Native\w*Error|RecordingError)\('([^']+)'\)",source))
        self.assertTrue(found)
        self.assertEqual({text for text in found if text not in errors.NATIVE_MESSAGES}-SD_ONLY-UNCHANGED,set())

    def test_retry_class_matches_sdk_error_list(self):
        sdk=lambda code:sd.sdk_error(type('L',(),{'NET_DVR_GetLastError':staticmethod(lambda:code)})(),'x')
        for code in errors.SDK_CODES:
            for context in (errors.READ,errors.ABILITY,errors.LOGIN):
                result=errors.error(errors.sdk_outcome(code,context),context)
                with self.subTest(code=code,context=context):
                    if isinstance(result,errors.UnsupportedReply):self.assertIn(code,errors.SDK_UNAVAILABLE.get(context,()));continue
                    self.assertEqual(isinstance(result,sd.RetryableRecordingError),code in errors.SDK_RETRYABLE)
                    self.assertIs(type(result),type(sdk(code)));self.assertEqual(str(result),errors.MESSAGES[context])

    def test_save_errors_are_never_retryable(self):
        for outcome in errors.OUTCOMES:
            if outcome!=errors.UNSUPPORTED:self.assertNotIsInstance(errors.error(outcome,errors.SAVE),sd.RetryableRecordingError)

    def test_short_reasons_agree_with_sd_error_reason(self):
        for text,outcome in errors.NATIVE_MESSAGES.items():
            reason=sd.error_reason(native.NativeError(text))
            if reason!='unclassified':
                with self.subTest(text=text):self.assertEqual(outcome,reason)
        translated=errors.translate(native.NativeNetworkError('Lettura SD interrotta: riprovare.'),errors.READ)
        self.assertEqual(errors.reason(translated),'network_read');self.assertEqual(errors.reason(ValueError('private')),'unclassified')

    def test_unknown_native_text_keeps_its_retry_class_but_not_its_text(self):
        for kind,retry in ((native.NativeNetworkError,True),(native.NativeError,False)):
            result=errors.translate(kind('testo inatteso con dati privati 192.0.2.1'),errors.READ)
            self.assertEqual(isinstance(result,sd.RetryableRecordingError),retry);self.assertEqual(str(result),errors.MESSAGES[errors.READ])

    def test_credentials_already_sent_are_never_retried(self):
        for text in ('La telecamera ha chiuso il trasferimento SD: riprovare.','Trasferimento SD in attesa della rete: riprovare.','Lettura SD interrotta: riprovare.'):
            before=errors.login_error(native.NativeNetworkError(text),credentials_sent=False)
            after=errors.login_error(native.NativeNetworkError(text),credentials_sent=True)
            self.assertIsInstance(before,sd.RetryableRecordingError);self.assertNotIsInstance(after,sd.RetryableRecordingError)
            self.assertEqual(str(before),str(after));self.assertEqual(str(after),errors.MESSAGES[errors.LOGIN])

class ReadParity(unittest.TestCase):
    """Per ogni codice SDK, l'esito nativo corrispondente da' lo stesso risultato a camera_control."""
    CASES=[(10,{'failure':native.NativeNetworkError('Trasferimento SD in attesa della rete: riprovare.')}),
           (7,{'failure':native.NativeNetworkError('Collegamento SD non disponibile: riprovare.')}),
           (9,{'failure':native.NativeNetworkError('La telecamera ha chiuso il trasferimento SD: riprovare.')}),
           (8,{'failure':native.NativeNetworkError('Invio del comando SD interrotto: riprovare.')}),
           (11,{'failure':native.NativeError('Intestazione SD non valida.')}),
           (23,{'reply':(1,13,0,b'')}),(12,{'reply':(1,99,0,b'')}),(2,{'reply':(1,0,0,b'')})]
    def test_settings_read_matches_sdk(self):
        for code,native_case in self.CASES:
            fake=FakeSDK(read_error=code);lib=control_session.ControlSettings(Device(**native_case))
            with self.subTest(code=code):
                expected=outcome_of(lambda:control.read_blob(fake.lib,7,'speaker',1))
                self.assertEqual(outcome_of(lambda:control.read_blob(lib,0,'speaker',1)),expected)
                self.assertNotIn(('speaker',1),lib.blobs)
        self.assertEqual(outcome_of(lambda:control.read_blob(FakeSDK(read_error=23).lib,7,'speaker',1)),('ok',None))

    def test_invalid_channel_matches_sdk_error_4_without_network(self):
        fake=FakeSDK(read_error=4);device=Device();lib=control_session.ControlSettings(device)
        expected=outcome_of(lambda:control.read_blob(fake.lib,7,'speaker',65))
        self.assertEqual(outcome_of(lambda:control.read_blob(lib,0,'speaker',65)),expected);self.assertEqual(device.sent,[])

    def test_group_network_failure_is_a_recording_error_caught_per_group(self):
        # camera_control.run mette in "errors" solo i RecordingError: con l'SDK gli altri gruppi si leggono.
        lib=control_session.ControlSettings(Device(failure=native.NativeNetworkError('Lettura SD interrotta: riprovare.')))
        with self.assertRaises(sd.RetryableRecordingError) as raised:control.group_state(lib,0,'speaker',1)
        self.assertEqual(str(raised.exception),errors.MESSAGES[errors.READ])

def another_value(field):
    """Un valore valido diverso da quello letto, per un campo numerico o a scelta."""
    if 'options' in field:return next(o['value'] for o in field['options'] if o['value']!=field['value'])
    return next(v for v in (field['min'],field['min']+1) if v!=field['value'])

# Un campo per gruppo, modificabile con le capacita' sintetiche del C6N.
SAVE_FIELDS={'image':'brightness','osd':'show_name','motion':'enabled','encoding':'main_keyframe','speaker':'volume','recording':'pre'}

class SaveParity(unittest.TestCase):
    def test_rejected_or_uncertain_save_shows_sdk_message_once(self):
        fake=FakeSDK(set_error=10);sdk_lib=fake.lib;control.signatures(sdk_lib)
        sdk_state=control.group_state(sdk_lib,7,'speaker',1)
        expected=outcome_of(lambda:control.save_group(sdk_lib,7,1,'speaker',sdk_state['revision'],{'volume':sdk_state['fields'][0]['value']+1}))
        self.assertEqual(expected,('RecordingError',errors.MESSAGES[errors.SAVE]))
        # Risposte al SET senza conferma positiva: negativa misurata (stato 0), dati non misurati,
        # chiusura dopo l'invio. Per ogni gruppo: un solo SET e lo stesso testo fisso dell'SDK.
        for group,key in SAVE_FIELDS.items():
            for ack in (frame(1,0),frame(1,1,b'x'),'close'):
                with FakeCamera(model='C6N',set_script=[{'ack':ack,'store':False}]) as camera,no_vendor_sdk(),control_session.session(ROW) as (lib,uid,first,count):
                    state=control.group_state(lib,0,group,first);field=next(f for f in state['fields'] if f['key']==key)
                    with self.subTest(group=group,ack=ack):
                        self.assertEqual(outcome_of(lambda:control.save_group(lib,0,first,group,state['revision'],{key:another_value(field)})),expected)
                        self.assertEqual(len(camera.sets),1)
                        self.assertNotIn((group,first),lib.blobs)

    def test_local_refusal_keeps_its_own_message_and_sends_nothing(self):
        # Byte riservati non nulli nella GET del volume: profilo non misurato, rifiutato prima dell'invio.
        blobs=wire_blobs();speaker=bytearray(blobs[0x113026]);speaker[10]=1;blobs[0x113026]=bytes(speaker)
        with FakeCamera(model='C6N',blobs=blobs) as camera,no_vendor_sdk(),control_session.session(ROW) as (lib,uid,first,count):
            state=control.group_state(lib,0,'speaker',first)
            result=outcome_of(lambda:control.save_group(lib,0,first,'speaker',state['revision'],{'volume':another_value(state['fields'][0])}))
        self.assertEqual(result,('RecordingError','Byte riservati non nulli: profilo non misurato, nessuna modifica inviata.'));self.assertEqual(camera.sets,[])

class LoginParity(unittest.TestCase):
    def sdk(self,code):
        fake=FakeSDK(login_error=code)
        with fake.installed():
            try:
                with sd.session(ROW):return ('ok',None)
            except sd.RecordingError as error:return (type(error).__name__,str(error))
    def native(self,deadline=80,**options):
        with FakeCamera(**options) as camera,no_vendor_sdk():
            try:
                with control_session.session(ROW,_deadline_seconds=deadline):result=('ok',None)
            except sd.RecordingError as error:result=(type(error).__name__,str(error))
        return result,camera
    def test_login_outcomes_match_sdk_messages_and_retry_class(self):
        for code,options in ((1,{'password':'other-synthetic'}),(153,{'login':'locked'}),(9,{'login':'close_before_challenge'}),
                             (10,{'login':'stall_before_challenge','deadline':1.5}),(1,{'login':'close_after_credentials'}),
                             (1,{'login':'stall_after_credentials','deadline':1.5})):
            with self.subTest(code=code,options=options):
                result,camera=self.native(**options)
                self.assertEqual(result,self.sdk(code));self.assertEqual(camera.logouts,0);self.assertEqual(camera.logins,0)
    def test_unreachable_camera_matches_sdk_connect_failure(self):
        with patch.object(native.socket,'create_connection',side_effect=ConnectionRefusedError()):
            try:
                with control_session.session(ROW):result=('ok',None)
            except sd.RecordingError as error:result=(type(error).__name__,str(error))
        self.assertEqual(result,self.sdk(7))
    def test_misconfigured_row_never_connects(self):
        with patch.object(native.socket,'create_connection',side_effect=AssertionError('rete')):
            for row in ({**ROW,'host':'127.0.0.1'},{**ROW,'username':''},{k:v for k,v in ROW.items() if k!='password'}):
                with self.subTest(row=row),self.assertRaises(sd.RecordingError) as raised:
                    with control_session.session(row):pass
                self.assertNotIsInstance(raised.exception,sd.RetryableRecordingError);self.assertEqual(str(raised.exception),errors.MESSAGES[errors.CONFIG])

if __name__=='__main__':unittest.main()
