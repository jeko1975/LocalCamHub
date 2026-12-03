# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Protezione osd/motion del 2026-11-27: controllo dopo il salvataggio e conferma prima.

La C6N CS-C6N-R200-1Q5WFL spegne a ogni SET1003 la "registrazione collegata" del movimento sul
canale 1 (vista SDK byRelRecordChan[0], filo GET1002 bit 0 del byte 1624). Qui la imitano una
telecamera finta in loopback e un SDK finto in memoria: nessuna telecamera reale, nessuna DLL.
"""
import struct
import unittest
from localcamhub_app.cameras import camera_control as control
from localcamhub_app.cameras.hikvision import camera_native_piccfg_v30 as picture_v30
from native_control_test_support import ROW,FakeCamera,FakeSDK,no_vendor_sdk,wire_blobs

GET,SET=0x110010,0x110011
RELREC_WIRE,RELREC_ABI=1624,7240
FAULTY='CS-C6N-R200-1Q5WFL'
UNKNOWN_WIRE=1910   # rettangolo privacy 2: non e' un campo del pannello
UNKNOWN_ABI=7654    # lo stesso byte nella vista ABI SDK

def picture_wire(flag=True):
    wire=bytearray(wire_blobs()[GET])
    wire[RELREC_WIRE]=(wire[RELREC_WIRE]|1) if flag else (wire[RELREC_WIRE]&~1)
    return bytes(wire)

def blobs(flag=True):
    data=wire_blobs();data[GET]=picture_wire(flag);return data

class FaultyCamera(FakeCamera):
    """Dopo ogni SET1003 la camera rilegge il flag spento, oppure cambia un byte non toccato."""
    def __init__(self,*,mutate=RELREC_WIRE,**kwargs):
        super().__init__(**kwargs);self.mutate=mutate
    def _command(self,family,auth,command,body):
        reply=super()._command(family,auth,command,body)
        if command==SET and self.mutate is not None:
            with self.lock:
                wire=bytearray(self.blobs[GET])
                if self.mutate==RELREC_WIRE:wire[RELREC_WIRE]&=~1
                else:wire[self.mutate]^=0x01
                self.blobs[GET]=bytes(wire)
        return reply

class FaultySDK(FakeSDK):
    """SDK finto con la vista ABI completa (byRelRecordChan compreso) e la stessa reazione della camera."""
    def __init__(self,*,flag=True,mutate=RELREC_ABI,**kwargs):
        super().__init__(**kwargs)
        view=picture_v30.sdk_view(picture_wire(flag));self.views['osd']=self.views['motion']=view
        original=self.lib.NET_DVR_SetDVRConfig
        def set_config(uid,command,channel,buffer,size):
            result=original(uid,command,channel,buffer,size)
            if result and command==1003 and mutate is not None:
                for group in ('osd','motion'):
                    data=bytearray(self.views[group])
                    if mutate==RELREC_ABI:data[RELREC_ABI]=0
                    else:data[mutate]^=0x01
                    self.views[group]=bytes(data)
            return result
        self.lib.NET_DVR_SetDVRConfig=set_config

CHANGES={'osd':('week',0),'motion':('sensitivity',60)}  # nella fixture week=1, sensibilita'=3

class Protection(unittest.TestCase):
    def row(self,model='synthetic'):return dict(ROW,model=model)
    def read(self,row,group,native):
        options={'_native_settings':bool(native)}
        result=control.run(row,{'action':'read','lens':1},**options)
        return next(g for g in result['groups'] if g['key']==group)
    def save(self,row,group,revision,native,**extra):
        options={'_native_settings':bool(native)}
        key,value=CHANGES[group]
        return control.run(row,{'action':'save','lens':1,'group':group,'revision':revision,'changes':{key:value},**extra},**options)
    def run_case(self,group,native,*,model='synthetic',flag=True,mutate='relrec',**extra):
        """Una lettura e un salvataggio; ritorna (esito, numero di SET ricevute)."""
        row=self.row(model)
        if native:
            camera=FaultyCamera(blobs=blobs(flag),mutate=None if mutate is None else RELREC_WIRE if mutate=='relrec' else UNKNOWN_WIRE)
            with camera,no_vendor_sdk():
                revision=self.read(row,group,True)['revision'];result=self.save(row,group,revision,True,**extra)
            return result,len(camera.sets)
        fake=FaultySDK(flag=flag,mutate=None if mutate is None else RELREC_ABI if mutate=='relrec' else UNKNOWN_ABI)
        # Via SDK forzata (_native_settings=False): dal 2026-11-30 il default e' nativo per tutti i gruppi.
        with FakeCamera() as camera,fake.installed():
            revision=self.read(row,group,False)['revision'];result=self.save(row,group,revision,False,**extra)
        self.assertEqual(camera.sets,[])
        return result,len(fake.writes)

    def test_default_osd_and_motion_go_to_the_native_path(self):
        # Decisione del proprietario del 2026-11-30; la protezione resta su entrambe le vie.
        self.assertEqual({control.settings_path(g,lens) for g in ('osd','motion') for lens in (1,2)},{'native'})

    def test_flag_cleared_by_the_set_is_a_warning_not_verified_on_both_paths(self):
        for group in CHANGES:
            for native in (False,True):
                with self.subTest(group=group,native=native):
                    result,sets=self.run_case(group,native)
                    self.assertEqual(sets,1)
                    self.assertIs(result['verified'],False);self.assertNotIn('verificate',result['message'])
                    self.assertIn(control.RELREC_OFF[1:],result['message']);self.assertIn('byRelRecordChan[0]',result['message'])
                    self.assertEqual([c['name'] for c in result['changed_outside']],['byRelRecordChan[0]'])
                    change=result['changed_outside'][0]
                    self.assertEqual((change['view'],change['offset'],change['before'],change['after']),('wire',RELREC_WIRE,True,False) if native else ('abi',RELREC_ABI,True,False))
                    # Il campo richiesto e' comunque salvato e mostrato riletto.
                    key,value=CHANGES[group];self.assertEqual(next(f['value'] for f in result['group']['fields'] if f['key']==key),value)

    def test_known_model_with_flag_on_asks_confirmation_and_sends_nothing(self):
        for group in CHANGES:
            for native in (False,True):
                for model in (FAULTY,' cs-c6n-r200-1q5wfl '):
                    for extra in ({},{'confirm_relrec_loss':False},{'confirm_relrec_loss':'true'},{'confirm_relrec_loss':1}):
                        with self.subTest(group=group,native=native,model=model,extra=extra):
                            result,sets=self.run_case(group,native,model=model,**extra)
                            self.assertEqual(sets,0)
                            self.assertIs(result['confirmation_required'],True);self.assertEqual(result['code'],control.CONFIRM_RELREC_LOSS)
                            self.assertIs(result['verified'],False);self.assertIs(result['saved'],False);self.assertNotIn('group',result)
                            self.assertIn('Salva comunque',result['message']);self.assertIn('app EZVIZ',result['message']);self.assertIn('Nessuna modifica inviata',result['message'])

    def test_confirmation_sends_one_set_and_then_warns(self):
        for group in CHANGES:
            for native in (False,True):
                with self.subTest(group=group,native=native):
                    result,sets=self.run_case(group,native,model=FAULTY,confirm_relrec_loss=True)
                    self.assertEqual(sets,1);self.assertNotIn('confirmation_required',result)
                    self.assertIs(result['verified'],False);self.assertIn(control.RELREC_OFF[1:],result['message'])

    def test_flag_already_off_needs_no_confirmation(self):
        for native in (False,True):
            with self.subTest(native=native):
                result,sets=self.run_case('osd',native,model=FAULTY,flag=False)
                self.assertEqual(sets,1);self.assertNotIn('confirmation_required',result)
                self.assertIs(result['verified'],True);self.assertEqual(result['message'],'Impostazioni salvate e verificate.')

    def test_model_not_in_table_never_asks_but_keeps_the_check(self):
        for model in ('synthetic','','C6N','CS-C6N-R200-8H8WFL','CS-H8c-R200-8H8WKFL'):
            for native in (False,True):
                with self.subTest(model=model,native=native):
                    result,sets=self.run_case('motion',native,model=model)
                    self.assertEqual(sets,1);self.assertNotIn('confirmation_required',result);self.assertIs(result['verified'],False)
                    clean,sets=self.run_case('motion',native,model=model,mutate=None)
                    self.assertEqual(sets,1);self.assertIs(clean['verified'],True);self.assertNotIn('changed_outside',clean)

    def test_unknown_offset_gives_a_generic_warning(self):
        for native in (False,True):
            with self.subTest(native=native):
                result,sets=self.run_case('osd',native,mutate='unknown')
                self.assertEqual(sets,1);self.assertIs(result['verified'],False)
                offset=UNKNOWN_WIRE if native else UNKNOWN_ABI
                self.assertEqual(result['changed_outside'],[{'view':'wire' if native else 'abi','offset':offset,'name':None}])
                self.assertIn(('filo GET1002, byte ' if native else 'vista SDK, offset ')+str(offset),result['message'])
                self.assertNotIn('byRelRecordChan',result['message']);self.assertNotIn('verificate',result['message'])

    def test_save_without_changes_needs_no_confirmation_and_sends_nothing(self):
        for native in (False,True):
            row=self.row(FAULTY)
            with self.subTest(native=native):
                if native:
                    camera=FaultyCamera(blobs=blobs(True))
                    with camera,no_vendor_sdk():
                        group=self.read(row,'osd',True);week=next(f['value'] for f in group['fields'] if f['key']=='week')
                        result=control.run(row,{'action':'save','lens':1,'group':'osd','revision':group['revision'],'changes':{'week':week}},_native_settings=True)
                    sets=len(camera.sets)
                else:
                    fake=FaultySDK()
                    with FakeCamera(),fake.installed():
                        group=self.read(row,'osd',False);week=next(f['value'] for f in group['fields'] if f['key']=='week')
                        result=control.run(row,{'action':'save','lens':1,'group':'osd','revision':group['revision'],'changes':{'week':week}},_native_settings=False)
                    sets=len(fake.writes)
                self.assertEqual(sets,0);self.assertNotIn('confirmation_required',result);self.assertIs(result['verified'],True)

    def test_other_groups_are_not_compared_or_confirmed(self):
        fake=FakeSDK()
        with FakeCamera() as camera,fake.installed():
            result=control.run(self.row(FAULTY),{'action':'read','lens':1})
            revision=next(g['revision'] for g in result['groups'] if g['key']=='speaker')
            saved=control.run(self.row(FAULTY),{'action':'save','lens':1,'group':'speaker','revision':revision,'changes':{'volume':65}})
        self.assertIs(saved['verified'],True);self.assertEqual(len(camera.sets),1);self.assertNotIn('changed_outside',saved)

class Helpers(unittest.TestCase):
    def test_wire_table_matches_the_native_view(self):
        from localcamhub_app.cameras.hikvision import camera_native_settings as settings
        wire=bytes(range(256))*8;wire=struct.pack('!I',1968)+wire[4:1968]
        view=settings.view('osd',wire)
        fields={'name':(4,'text'),'show_name':(104,'I'),'name_x':(108,'H'),'name_y':(110,'H'),'show_date':(7676,'I'),'date_x':(7680,'H'),'date_y':(7682,'H'),
                'date_format':(7684,'B'),'week':(7685,'B'),'style':(7686,'B'),'sensitivity':(6912,'B'),'enabled':(6913,'B'),'show_motion':(6914,'B'),'schedule':(7016,'schedule')}
        self.assertEqual(set(fields),set(control.PICTURE_WIRE))
        for key,(offset,fmt) in fields.items():
            with self.subTest(key=key):
                field={'key':key,'_offset':offset,'_format':fmt}
                abi=sorted(control.field_bytes(field));on_wire=sorted(control.wire_bytes(field))
                self.assertEqual(len(abi),len(on_wire))
                if fmt in ('text','B','schedule'):self.assertEqual(bytes(view[i] for i in abi),bytes(wire[i] for i in on_wire))
                else:self.assertEqual(bytes(view[i] for i in abi),bytes(reversed([wire[i] for i in on_wire])))
        grid={'key':'area','_offset':768,'_format':'grid','rows':18,'columns':22}
        self.assertEqual(control.wire_bytes(grid),{608+y*12+x for y in range(18) for x in range(3)})
        self.assertEqual(len(control.field_bytes(grid)),18*22)

    def test_known_offsets_table(self):
        name,abi,byte,mask,message=control.KNOWN_OUTSIDE[0]
        self.assertEqual((name,abi,byte,mask),('byRelRecordChan[0]',7240,1624,1))
        self.assertEqual(message,"la camera ha disattivato la registrazione su movimento: riattivala dall'app EZVIZ")
        self.assertEqual(control.RELREC_CLEARED_BY_SET1003,frozenset({'CS-C6N-R200-1Q5WFL'}))
        wire=bytearray(1968);wire[1624]=1
        self.assertEqual(picture_v30.sdk_view(struct.pack('!I',1968)+bytes(wire[4:]))[7240],1)

if __name__=='__main__':unittest.main()
