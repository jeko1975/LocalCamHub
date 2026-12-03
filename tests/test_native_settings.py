# Copyright (C) 2026 LocalCamHub contributors; SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Native camera settings: synthetic packets only, no devices or vendor library."""
from contextlib import contextmanager
import hashlib
import struct
import unittest
from unittest.mock import patch
from xml.etree import ElementTree as ET
from localcamhub_app.cameras import camera_control as control
from localcamhub_app.cameras.hikvision import camera_native as protocol
from localcamhub_app.cameras.hikvision import camera_native_settings as native
from localcamhub_app.cameras import sd_recordings as sd
from native_control_test_support import PHYSICAL_ACK,ROW,FakeCamera,frame,no_vendor_sdk,wire_blobs

class Codec(unittest.TestCase):
    def test_osd_endian_offsets_motion_bit_order_and_unknown_bytes(self):
        wire=bytearray(1968);wire[1376:1379]=bytes([4,1,0]);wire[608]=0x81;wire[620]=2
        struct.pack_into('!IHH',wire,104,1,320,240);struct.pack_into('!IHH',wire,1932,1,500,250);wire[1940:1944]=bytes([8,1,4,0]);wire[-1]=123
        before=native.view('osd',wire)
        self.assertEqual(struct.unpack_from('<IHH',before,104),(1,320,240));self.assertEqual(struct.unpack_from('<IHH',before,7676),(1,500,250))
        self.assertEqual([before[i] for i in (768,775,865)],[1,1,1]);self.assertEqual(before[6912:6915],bytes([4,1,0]))
        field={'_format':'H','_offset':7680};after=bytearray(before);struct.pack_into('<H',after,7680,600)
        result=native.update('osd',wire,before,after,[field]);expected=bytearray(wire);struct.pack_into('!H',expected,1936,600)
        self.assertEqual(result,expected)
    def test_motion_grid_patches_only_exposed_cells_and_schedule(self):
        wire=bytearray([0xa5]*1968);before=native.view('motion',wire);after=bytearray(before)
        grid={'_offset':768,'_format':'grid','rows':2,'columns':2};control.encode(after,grid,[[False,True],[True,False]])
        schedule={'_offset':7016,'_format':'schedule'};value=[['00:00-00:00']*8 for _ in range(7)];value[0][0]='09:00-17:00';control.encode(after,schedule,value)
        result=native.update('motion',wire,before,after,[grid,schedule]);expected=bytearray(wire);expected[608]=0xa6;expected[620]=0xa5;expected[1400:1624]=after[7016:7240]
        self.assertEqual(result,expected)
    def test_image_exposure_is_big_endian_and_preserves_reserved_fields(self):
        wire=bytearray([7]*152);struct.pack_into('!I',wire,32,12345);before=native.view('image',wire);self.assertEqual(struct.unpack_from('<I',before,32)[0],12345)
        field={'_format':'I','_offset':32};after=bytearray(before);struct.pack_into('<I',after,32,54321);expected=bytearray(wire);struct.pack_into('!I',expected,32,54321)
        self.assertEqual(native.update('image',wire,before,after,[field]),expected)
    def test_encoding_types_bitrate_fps_and_keyframe_match_wire_contract(self):
        wire=bytearray(116)
        for base,value in zip((4,32,60,88),(3,0,1,2)):
            wire[base]=value;struct.pack_into('!IIH',wire,base+4,2048,17,25)
        before=native.view('encoding',wire);self.assertEqual([before[i] for i in (4,32,60,88)],[1,1,0,2]);self.assertEqual(struct.unpack_from('<IIH',before,8),(2048,17,25))
        after=bytearray(before);after[4]=0;struct.pack_into('<I',after,12,18)
        fields=[{'_format':'B','_offset':4,'_mask':1},{'_format':'I','_offset':12}]
        result=native.update('encoding',wire,before,after,fields);expected=bytearray(wire);expected[4]=1;expected[32]=3;struct.pack_into('!I',expected,12,18)
        self.assertEqual(result,expected)
    def test_recording_schedule_preserves_padding_and_endian_fields(self):
        wire=bytearray(508);wire[40:44]=bytes([5,6,7,8]);wire[-1]=99;struct.pack_into('!I',wire,4,1);struct.pack_into('!H',wire,8,1);struct.pack_into('!II',wire,484,10,20)
        before=native.view('recording',wire);self.assertEqual(struct.unpack_from('<II',before,484),(10,20));self.assertEqual(struct.unpack_from('<H',before,8)[0],1)
        after=bytearray(before);field={'_format':'schedule','_offset':36,'_stride':8};values=[['00:00-00:00/0']*8 for _ in range(7)];values[0][0]='01:00-02:00/1';control.encode(after,field,values)
        result=native.update('recording',wire,before,after,[field]);self.assertEqual(result[36:40],bytes([1,0,2,0]));self.assertEqual(result[40],1);self.assertEqual(result[41:44],wire[41:44]);self.assertEqual(result[484:],wire[484:])
    def test_unknown_wire_versions_and_stream_types_are_rejected(self):
        for group in native.GROUPS:
            with self.subTest(group=group),self.assertRaises(sd.RecordingError):native.view(group,b'bad')
        wire=bytearray(116);wire[4]=99
        with self.assertRaises(sd.RecordingError):native.view('encoding',wire)

class Device:
    def __init__(self):self.blob=bytearray(68);self.blob[4]=50;self.blob[-1]=123;self.sent=[];self.failure=None;self.ack=(1,1,0,b'')
    def command(self,command,body=b''):return struct.pack('!4I',32+len(body),0x63000000,0,command)+b'\0'*16+body
    @contextmanager
    def wire(self):
        device=self
        class Wire:
            def send(self,packet):self.packet=packet;device.sent.append(packet)
            def frame(self):
                command=struct.unpack_from('!I',self.packet,12)[0]
                if command==0x113026:return sum(device.blob)+1,1,0,bytes(device.blob)
                if command==0x113027:
                    device.blob[:]=self.packet[36:]
                    if device.failure:raise device.failure
                    return device.ack
                return 0x68,1,command,b''
        yield Wire()

@contextmanager
def loopback(**options):
    """Sessione nativa legacy (camera_native_settings.session) verso la telecamera finta su 127.0.0.1."""
    with FakeCamera(**options) as camera,no_vendor_sdk(),native.session(ROW) as (lib,uid,first,count):yield camera,lib,first

def speaker_after(current,volume):
    after=bytearray(current['_raw']);after[4]=volume;return after

class Transport(unittest.TestCase):
    def test_native_save_rereads_and_sends_the_measured_serializer_once(self):
        with loopback() as (camera,lib,first):
            current=control.group_state(lib,0,'speaker',first)
            self.assertEqual(current['revision'],hashlib.sha256(camera.blobs[0x113026]).hexdigest())
            result=control.save_group(lib,0,first,'speaker',current['revision'],{'volume':65})
        self.assertTrue(result['verified']);self.assertEqual(camera.blobs[0x113026][4],65);self.assertEqual(len(camera.sets),1)
        packet=camera.sets[0]
        # Forma dell'SDK (fixture SET3238): famiglia 0x63000002, canale nell'intestazione 30:32 e in testa al corpo,
        # WORD68, volume al byte 4 e riservati a zero. La build della prova fisica di ottobre lasciava 24:32 a zero.
        self.assertEqual(struct.unpack_from('!I',packet,4)[0],0x63000002);self.assertEqual(struct.unpack_from('!H',packet,30)[0],first)
        self.assertEqual(packet[32:],struct.pack('!IH',first,68)+bytes(2)+bytes([65])+bytes(63))
        self.assertNotIn('_raw',result['group']);self.assertNotIn('_offset',result['group']['fields'][0])
    def test_nonzero_reserved_bytes_are_an_unmeasured_profile_and_send_nothing(self):
        # Le GET reali avevano i 63 riservati a zero e il serializzatore SDK li azzera: il ripristino
        # esatto sarebbe impossibile, quindi niente SET (prima la build di prova li conservava).
        blobs=wire_blobs();blob=bytearray(blobs[0x113026]);blob[-1]=123;blobs[0x113026]=bytes(blob)
        with loopback(blobs=blobs) as (camera,lib,first):
            current=control.group_state(lib,0,'speaker',first)
            with self.assertRaises(sd.RecordingError) as raised:lib.write_blob('speaker',first,current,speaker_after(current,65))
        self.assertIn('nessuna modifica inviata',str(raised.exception));self.assertEqual(camera.sets,[]);self.assertEqual(camera.blobs[0x113026][-1],123)
    def test_changed_wire_byte_blocks_a_stale_write(self):
        with loopback() as (camera,lib,first):
            current=control.group_state(lib,0,'speaker',first)
            blob=bytearray(camera.blobs[0x113026]);blob[2]=1;camera.blobs[0x113026]=bytes(blob)
            with self.assertRaisesRegex(sd.RecordingError,'cambiate da un altro accesso'):lib.write_blob('speaker',first,current,speaker_after(current,65))
        self.assertEqual(camera.sets,[])
    def test_uncertain_save_is_sent_once_and_is_never_retryable(self):
        # Chiusura dopo l'invio, negativa misurata (stato 0), stato non misurato, dati o quarta parola non misurati.
        for ack in ('close',frame(1,0),frame(1,7),frame(1,1,b'unexpected'),frame(1,1,command=42)):
            with self.subTest(ack=ack),loopback(set_script=[{'ack':ack,'store':False}]) as (camera,lib,first):
                current=control.group_state(lib,0,'speaker',first);after=speaker_after(current,65)
                with self.assertRaises(sd.RecordingError) as raised:lib.write_blob('speaker',first,current,after)
                self.assertNotIsInstance(raised.exception,sd.RetryableRecordingError)
                self.assertEqual(getattr(raised.exception,'native_outcome',None),native.NOT_CONFIRMED)
                self.assertEqual(len(camera.sets),1);self.assertNotIn(('speaker',first),lib.blobs)
                # La revisione e' invalidata: un secondo tentativo con la vecchia lettura non parte.
                with self.assertRaises(sd.RecordingError):lib.write_blob('speaker',first,current,after)
                self.assertEqual(len(camera.sets),1)
    def test_physical_ack_form_and_opaque_second_word_confirm_the_save(self):
        # (16,1,1,0) e' la conferma vista sulle tre famiglie nella prova fisica di ottobre; la seconda
        # parola varia nelle fixture SDK (0x2a, 0x12345678) e nelle GET, quindi non e' un controllo.
        self.assertEqual(PHYSICAL_ACK,struct.pack('!4I',16,1,1,0))
        for ack in (PHYSICAL_ACK,struct.pack('!4I',16,2,1,0),struct.pack('!4I',16,0x12345678,1,0)):
            with self.subTest(ack=ack),loopback(set_script=[{'ack':ack}]) as (camera,lib,first):
                current=control.group_state(lib,0,'speaker',first)
                saved=control.save_group(lib,0,first,'speaker',current['revision'],{'volume':65})
                self.assertTrue(saved['verified']);self.assertEqual(len(camera.sets),1)
    def test_xml_capabilities_are_cached_and_reject_declarations(self):
        lib=native.Settings(Device())
        with patch.object(lib,'read',return_value=b'prefix<VideoPicAbility><OSD/></VideoPicAbility>\0') as read:
            first=lib.ability(14,'VideoPicAbility',1);self.assertIs(first,lib.ability(14,'VideoPicAbility',1));self.assertIsNotNone(first.find('OSD'));read.assert_called_once()
        lib=native.Settings(Device())
        with patch.object(lib,'read',return_value=b'<!DOCTYPE d><d/>'):self.assertEqual(lib.ability(14,'VideoPicAbility',1).tag,'unavailable')
    def test_control_worker_uses_no_vendor_library_for_read_or_save(self):
        with FakeCamera() as camera,no_vendor_sdk('vendor SDK loaded or vendor session opened'):
            result=control.run(dict(ROW),{'action':'read','lens':1},_native_settings=True)
            self.assertEqual([g['key'] for g in result['groups']],list(control.GROUPS))
            revision=next(g['revision'] for g in result['groups'] if g['key']=='speaker')
            saved=control.run(dict(ROW),dict(action='save',lens=1,group='speaker',revision=revision,changes={'volume':60}),_native_settings=True)
        self.assertTrue(saved['verified']);self.assertEqual(len(camera.sets),1);self.assertEqual(camera.blobs[0x113026][4],60)

    def test_production_default_and_request_body_cannot_change_the_settings_path(self):
        # Default (NATIVE_DEFAULT_GROUPS): la lettura apre prima la sessione nativa; se fallisce
        # l'errore arriva all'interfaccia e l'SDK non viene aperto. I campi della richiesta non contano.
        for request in ({'action':'read','lens':1},{'action':'read','lens':1,'_native_settings':False},{'action':'read','lens':1,'_native_settings':True}):
            with patch.object(control,'settings_session',side_effect=sd.RecordingError('native settings selected')) as prototype,patch.object(sd,'session',side_effect=sd.RecordingError('vendor settings selected')) as vendor:
                with self.subTest(request=sorted(request)),self.assertRaisesRegex(sd.RecordingError,'native settings selected'):control.run({},request)
                prototype.assert_called_once();vendor.assert_not_called()
            # osd e' nativo per default dal 2026-11-30, anche con i campi della richiesta.
            save={**request,'action':'save','group':'osd','revision':'x','changes':{'date_x':1}}
            with patch.object(control,'settings_session',side_effect=sd.RecordingError('native settings selected')) as prototype,patch.object(sd,'session',side_effect=AssertionError('vendor settings used')) as vendor:
                with self.subTest(save=sorted(save)),self.assertRaisesRegex(sd.RecordingError,'native settings selected'):control.run({},save)
                prototype.assert_called_once();vendor.assert_not_called()
        # La via SDK si raggiunge solo con l'argomento Python privato degli strumenti.
        with patch.object(control,'settings_session',side_effect=AssertionError('native settings used')) as prototype,patch.object(sd,'session',side_effect=sd.RecordingError('vendor settings selected')) as vendor:
            with self.assertRaisesRegex(sd.RecordingError,'vendor settings selected'):control.run({},{'action':'read','lens':1},_native_settings=False)
            vendor.assert_called_once();prototype.assert_not_called()

    def test_read_rejects_status_and_reply_command_before_caching(self):
        for reply in ((0x9f,0,0,b'x'*68),(0x9f,1,1,b'x'*68)):
            device=Device();lib=native.Settings(device);lib.read_blob('speaker',1)
            @contextmanager
            def wire():
                class Rejected:
                    def send(self,packet):pass
                    def frame(self):return reply
                yield Rejected()
            with self.subTest(reply=reply[:3]),patch.object(device,'wire',side_effect=wire),self.assertRaises(sd.RecordingError):lib.read_blob('speaker',1)
            self.assertNotIn(('speaker',1),lib.blobs)

    def test_read_cannot_send_write_or_unknown_commands(self):
        device=Device();lib=native.Settings(device)
        for command in (0x113027,0x111095,0xdeadbeef):
            with self.assertRaises(ValueError):lib.read(command)
        self.assertEqual(device.sent,[])

    def test_changed_reply_header_word_with_valid_payload_remains_readable(self):
        device=Device();lib=native.Settings(device);before=lib.read_blob('speaker',1)
        device.blob[4]=75;after=lib.read_blob('speaker',1)
        self.assertEqual((before[4],after[4]),(50,75))

    def test_invalid_group_and_channel_never_contact_a_device(self):
        device=Device();lib=native.Settings(device)
        for group,channel in [('other',1),('speaker',0),('speaker',65),('speaker',True),('speaker','1')]:
            with self.assertRaises(ValueError):lib.read_blob(group,channel)
        self.assertEqual(device.sent,[])

    def test_cross_group_revision_and_modified_before_are_rejected_before_transport(self):
        device=Device();lib=native.Settings(device);current=control.group_state(lib,0,'speaker',1)
        after=bytearray(current['_raw']);after[4]=65;count=len(device.sent)
        for other in (dict(current,key='image'),dict(current,revision='stale'),dict(current,_raw=b'x'*68)):
            with self.assertRaises(sd.RecordingError):lib.write_blob('speaker',1,other,after)
        self.assertEqual(len(device.sent),count)

    def test_xml_wrong_root_or_oversize_is_not_capability_evidence(self):
        for response in (b'<Wrong><OSD/></Wrong>',b'x'*(1024**2)+b'<VideoPicAbility/>'):
            lib=native.Settings(Device())
            with patch.object(lib,'read',return_value=response):self.assertEqual(lib.ability(14,'VideoPicAbility',1).tag,'unavailable')


class AllFamilies(unittest.TestCase):
    """Ogni gruppo passa dalla propria apply protetta, su telecamera finta in loopback (capacita' C6N sintetiche)."""
    CASES={'image':('exposure_us',2000), 'osd':('date_x',600), 'motion':('sensitivity',60),
           'encoding':('main_bitrate',4096),'speaker':('volume',65),'recording':('pre',5)}
    def test_each_family_roundtrips_and_restores_original_wire_bytes(self):
        for group,(key,value) in self.CASES.items():
            with self.subTest(group=group),loopback() as (camera,lib,first):
                get,setcommand,_,_=native.GROUPS[group];original=camera.blobs[get]
                current=control.group_state(lib,0,group,first);old=next(field['value'] for field in current['fields'] if field['key']==key)
                self.assertNotEqual(old,value)
                # La conferma di default della telecamera finta e' la forma della prova fisica (PHYSICAL_ACK).
                saved=control.save_group(lib,0,first,group,current['revision'],{key:value})
                self.assertTrue(saved['verified']);self.assertNotEqual(camera.blobs[get],original)
                restored=control.save_group(lib,0,first,group,saved['group']['revision'],{key:old})
                self.assertTrue(restored['verified']);self.assertEqual(camera.blobs[get],original)
                self.assertEqual([struct.unpack_from('!I',packet,12)[0] for packet in camera.sets],[setcommand]*2)

    def test_recording_wire_alias_9_stays_editable_and_preserved(self):
        # docs/integration/recording.md: la vista nativa lascia l'alias 9; prima encode rifiutava tutto il calendario.
        blobs=wire_blobs();raw=bytearray(blobs[0x110020]);raw[36+4]=9;blobs[0x110020]=bytes(raw)
        with loopback(blobs=blobs) as (camera,lib,first):
            current=control.group_state(lib,0,'recording',first);schedule=next(f['value'] for f in current['fields'] if f['key']=='schedule')
            self.assertTrue(schedule[0][0].endswith('/9'))
            edited=[list(day) for day in schedule];edited[0][1]=edited[0][1][:-1]+('1' if edited[0][1][-1]!='1' else '0')
            saved=control.save_group(lib,0,first,'recording',current['revision'],{'schedule':edited})
            with self.assertRaisesRegex(ValueError,'HH:MM-HH:MM/tipo'):
                introduced=[list(day) for day in edited];introduced[0][2]=introduced[0][2][:-1]+'9'
                control.save_group(lib,0,first,'recording',saved['group']['revision'],{'schedule':introduced})
        self.assertTrue(saved['verified']);self.assertEqual(camera.blobs[0x110020][40],9);self.assertEqual(len(camera.sets),1)

    def test_ignored_change_is_reported_and_restored_at_most_once(self):
        # ACK positivo ma la telecamera non applica: la apply rilegge, al massimo un ripristino, errore
        # definitivo con il proprio messaggio (non "rifiutato": la telecamera ha confermato).
        for group,(key,value) in self.CASES.items():
            with self.subTest(group=group),loopback(set_script=[{'store':False},{'store':False}]) as (camera,lib,first):
                get=native.GROUPS[group][0];original=camera.blobs[get]
                current=control.group_state(lib,0,group,first)
                with self.assertRaises(sd.RecordingError) as raised:control.save_group(lib,0,first,group,current['revision'],{key:value})
                self.assertNotIsInstance(raised.exception,sd.RetryableRecordingError)
                self.assertIsNone(getattr(raised.exception,'native_outcome',None))
                self.assertLessEqual(len(camera.sets),2);self.assertEqual(camera.blobs[get],original)
                self.assertNotIn((group,first),lib.blobs)

    def test_invalid_after_size_never_builds_a_partial_set(self):
        for group in native.GROUPS:
            wire=bytes(native.GROUPS[group][2]);before=native.view(group,wire)
            for after in (before[:-1],before+b'x'):
                with self.subTest(group=group),self.assertRaises(sd.RecordingError):native.update(group,wire,before,after,[])

if __name__=='__main__':unittest.main()
