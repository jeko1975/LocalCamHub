# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Guarded speaker-group writes against an owned fake device on TCP loopback.

No camera, no host other than 127.0.0.1, no SDK/DLL, no audio. The fake peer
is started by each test on an ephemeral loopback port and stopped afterwards.
"""
from contextlib import contextmanager
from pathlib import Path
import json
import socket
import struct
import subprocess
import sys
import threading
import time
import unittest
from unittest.mock import patch

from localcamhub_app.cameras.hikvision import camera_native as native
from localcamhub_app.cameras.hikvision.camera_native_auth import auth_word
from localcamhub_app.cameras.hikvision import camera_native_audioout_volume_set as speaker
from localcamhub_app.cameras.hikvision import camera_native_audio_input_set as audio_input

HERE=Path(__file__).resolve().parents[1]
FIXTURE_DIR = Path(__file__).resolve().parent / 'fixtures'
OUT=json.loads((FIXTURE_DIR/'test_audioout_sdk_contract_fixtures.json').read_text(encoding='utf-8'))['cases']
IN=json.loads((FIXTURE_DIR/'test_audioinput_sdk_contract_fixtures.json').read_text(encoding='utf-8'))['cases']
REAL_CONNECT=socket.create_connection
GETS=(speaker.WIRE_GET,audio_input.WIRE_GET);SETS=(speaker.WIRE_SET,audio_input.WIRE_SET)

def frame(status=1,returned=0,payload=b'',opaque=0):
    return struct.pack('!4I',16+len(payload),opaque,status,returned)+payload
ACK=frame()

def speaker_blob(volume=30):
    raw=bytearray(68);struct.pack_into('!H',raw,0,68);raw[4]=volume;return raw

def loopback_only(address,*args,**kwargs):
    if address[0]!='127.0.0.1':raise AssertionError('Non-loopback destination refused by test guard')
    return REAL_CONNECT(address,*args,**kwargs)

class FakeCamera:
    """Owned single-request-per-connection peer that keeps its own config bytes."""
    def __init__(self,*,volume=30,audio=bytes([0,30,1,0,0,0,0,0])):
        self.blobs={speaker.WIRE_GET:speaker_blob(volume),audio_input.WIRE_GET:bytearray(audio)}
        self.requests=[];self.set_plan=[];self.get_plan=[];self.errors=[]
        self.listener=socket.socket(socket.AF_INET,socket.SOCK_STREAM)
        self.listener.bind(('127.0.0.1',0));self.listener.listen(8);self.listener.settimeout(.05)
        self.port=self.listener.getsockname()[1];self.closing=threading.Event()
        self.thread=threading.Thread(target=self.serve,daemon=True);self.thread.start()
    def commands(self):return [command for command,_ in self.requests]
    def sets(self):return [packet for command,packet in self.requests if command in SETS]
    def serve(self):
        while not self.closing.is_set():
            try:conn,_=self.listener.accept()
            except socket.timeout:continue
            except OSError:break
            with conn:
                try:self.handle(conn)
                except Exception as error:self.errors.append(repr(error))
    @staticmethod
    def exact(conn,count):
        data=bytearray()
        while len(data)<count:
            chunk=conn.recv(count-len(data))
            if not chunk:raise AssertionError('client closed early')
            data.extend(chunk)
        return bytes(data)
    def handle(self,conn):
        conn.settimeout(5);header=self.exact(conn,16);size,_,_,command=struct.unpack('!4I',header)
        packet=header+self.exact(conn,size-16);self.requests.append((command,packet))
        if command in GETS:
            step=self.get_plan.pop(0) if self.get_plan else None
            conn.sendall(step(self,command) if step else frame(payload=bytes(self.blobs[command]),opaque=0x4321))
        elif command in SETS:
            step=self.set_plan.pop(0) if self.set_plan else {}
            if step.get('store',True):self.store(command,packet,step.get('transform',lambda value:value))
            mode=step.get('mode','ack')
            if mode=='ack':conn.sendall(step.get('reply',ACK))
            elif mode=='partial':conn.sendall(step['reply'])
            elif mode=='hold':
                conn.settimeout(5)
                try:
                    while conn.recv(64):pass
                except OSError:pass
        else:self.errors.append('unexpected command %x'%command)
    def store(self,command,packet,transform):
        body=packet[36:]
        if command==speaker.WIRE_SET:self.blobs[speaker.WIRE_GET][4]=transform(body[4])
        else:self.blobs[audio_input.WIRE_GET][0:3]=bytes(transform(body[0:3]))
    def close(self):
        self.closing.set();self.listener.close();self.thread.join(3)

class LoopbackSession(native.Session):
    """Authorized synthetic session whose every connection goes to the owned peer."""
    def __init__(self,port,*,first=1,count=2):
        super().__init__({'host':'192.0.2.55','username':'synthetic','password':'synthetic-only'},deadline=time.monotonic()+60)
        self.session_id=b'\1\2\3\4';self.key=b'0123456789abcdef';self.seed=12345678;self.local_ip=b'\1\0\0\x7f'
        self.first=first;self.count=count;self.port=port;self.connections=0
    def login(self):raise AssertionError('Synthetic session is already authorized')
    @contextmanager
    def wire(self,idle=8):
        transport=object.__new__(native.Wire);transport.deadline=self.deadline;transport.stop=self.stop
        transport.idle=idle;transport.last=time.monotonic();transport.on_tick=None
        transport.sock=socket.create_connection(('127.0.0.1',self.port),timeout=2);transport.sock.settimeout(1)
        self.connections+=1
        try:yield transport
        finally:transport.close()

class Base(unittest.TestCase):
    first=1;count=2
    def setUp(self):
        guard=patch('socket.create_connection',loopback_only);guard.start();self.addCleanup(guard.stop)
        self.camera=FakeCamera();self.addCleanup(self.camera.close)
        self.device=LoopbackSession(self.camera.port,first=self.first,count=self.count)
    def tearDown(self):self.assertEqual(self.camera.errors,[])
    def current(self,module=speaker,channel=1):
        value=module.read_revision(self.device,channel);self.camera.requests.clear();self.device.connections=0
        return value
    def write(self,changes,module=speaker,channel=1,**options):
        current=self.current(module,channel)
        return module.apply(self.device,channel,current['wire'],current['revision'],changes,_allow_write=True,**options)

class SpeakerSuccess(Base):
    def test_success_rereads_and_reports_new_revision(self):
        result=self.write({'volume':50})
        self.assertTrue(result['verified']);self.assertTrue(result['configuration_reread_matches'])
        self.assertFalse(result['acoustic_or_capture_effect_verified']);self.assertIsNone(result['restore'])
        self.assertEqual(self.camera.commands(),[speaker.WIRE_GET,speaker.WIRE_SET,speaker.WIRE_GET])
        self.assertEqual(result['reread_values'],{'volume':50})
        self.assertEqual(result['new_revision'],speaker.revision(bytes(self.camera.blobs[speaker.WIRE_GET])))
    def test_SET_bytes_match_measured_SDK_fixtures(self):
        for name,first,count in (('baseline',1,2),('volume0_channel2',1,2),('volume100_channel64_return99_payload1',64,1)):
            case=next(c for c in OUT if c['name']==name)
            with self.subTest(case=name):
                camera=FakeCamera(volume=77);self.addCleanup(camera.close)
                device=LoopbackSession(camera.port,first=first,count=count)
                camera.set_plan=[{'reply':bytes.fromhex(case['received_hex'])}]
                current=speaker.read_revision(device,case['channel'])
                volume=bytes.fromhex(case['input_hex'])[4]
                result=speaker.apply(device,case['channel'],current['wire'],current['revision'],{'volume':volume},_allow_write=True)
                self.assertTrue(result['verified']);self.assertTrue(result['ack']['positive_ACK'])
                packet=camera.sets()[0];expected=bytes.fromhex(case['request']['header_hex'])
                self.assertEqual(packet[32:].hex(),case['request']['tail_hex'])
                self.assertEqual(len(packet),case['request']['request_bytes'])
                for start,end in ((0,8),(12,16),(30,32)):self.assertEqual(packet[start:end],expected[start:end])
                self.assertEqual(packet[8:12],struct.pack('!I',auth_word(device.session_id,device.seed,speaker.WIRE_SET,device.key)))
                self.assertEqual(packet[16:24],device.local_ip+device.session_id)
                self.assertEqual(camera.errors,[])
    def test_no_change_sends_nothing(self):
        result=self.write({'volume':30})
        self.assertEqual(result['reason'],'no_change');self.assertEqual(self.camera.requests,[]);self.assertEqual(self.device.connections,0)

class SpeakerRefusals(Base):
    def test_revision_changed_by_another_access(self):
        current=self.current();self.camera.blobs[speaker.WIRE_GET][4]=31
        with self.assertRaises(speaker.WriteRefused) as found:
            speaker.apply(self.device,1,current['wire'],current['revision'],{'volume':50},_allow_write=True)
        self.assertFalse(found.exception.sent);self.assertEqual(self.camera.commands(),[speaker.WIRE_GET])
    def test_local_revision_mismatch_and_policy_send_nothing(self):
        current=self.current();wire=current['wire']
        cases=[(1,wire,'0'*64,{'volume':50}),(1,wire,current['revision'],{'volume':101}),(1,wire,current['revision'],{'volume':True}),
            (1,wire,current['revision'],{'volume':50,'mute':1}),(1,wire,current['revision'],{}),(3,wire,current['revision'],{'volume':50}),
            (0,wire,current['revision'],{'volume':50}),(1,bytearray(wire),current['revision'],{'volume':50})]
        reserved=bytearray(wire);reserved[40]=1;cases.append((1,bytes(reserved),speaker.revision(bytes(reserved)),{'volume':50}))
        version=bytearray(wire);struct.pack_into('!H',version,0,67);cases.append((1,bytes(version),speaker.revision(bytes(version)),{'volume':50}))
        for channel,blob,revision,changes in cases:
            with self.subTest(channel=channel,changes=changes),self.assertRaises(speaker.WriteRefused):
                speaker.apply(self.device,channel,blob,revision,changes,_allow_write=True)
        self.assertEqual(self.camera.requests,[]);self.assertEqual(self.device.connections,0)
    def test_private_argument_required_before_inspecting_anything(self):
        class Trap:
            def __getattribute__(self,name):raise AssertionError('Must not inspect')
        current=self.current()
        for flag in ({},{'_allow_write':False},{'_allow_write':1},{'_allow_write':'True'},{'allow_physical':True}):
            with self.subTest(flag=flag),self.assertRaises(speaker.PhysicalWriteBlocked):
                speaker.apply(self.device,1,current['wire'],current['revision'],{'volume':50},**flag)
            with self.assertRaises(speaker.PhysicalWriteBlocked):speaker.apply(Trap(),**flag)
        for flag in ({},{'_allow_write':False},{'_allow_write':1},{'_allow_write':'True'}):
            with self.subTest(guarded=flag),self.assertRaises(speaker.PhysicalWriteBlocked):
                speaker.guarded_write(Trap(),Trap(),Trap(),Trap(),Trap(),Trap(),**flag)
        self.assertEqual(self.camera.requests,[])

class SpeakerUncertain(Base):
    def assert_uncertain_once(self,plan,completion=None,**options):
        self.camera.set_plan=[plan]
        with self.assertRaises(speaker.WriteUncertain) as found:self.write({'volume':50},**options)
        self.assertIn('rileggere',str(found.exception))
        self.assertEqual(self.camera.commands(),[speaker.WIRE_GET,speaker.WIRE_SET])
        self.assertEqual(self.device.connections,2)
        outcome=found.exception.outcome;self.assertTrue(outcome['sent']);self.assertFalse(outcome['verified'])
        if completion:self.assertEqual(outcome['ack']['completion'],completion)
        return outcome
    def test_unknown_ACK_shapes_are_uncertain_and_not_retried(self):
        for reply in (frame(status=7),frame(returned=3,payload=bytes(8)),frame(returned=99),frame(opaque=1)[:12]+struct.pack('!I',5)+bytes(3),
                struct.pack('!4I',0,1,1,0)):
            with self.subTest(reply=reply.hex()):
                self.camera.requests.clear();self.camera.blobs[speaker.WIRE_GET][4]=30
                outcome=self.assert_uncertain_once({'reply':reply})
                self.assertFalse(outcome['ack']['positive_ACK'])
    def test_measured_negative_ACKs_are_still_reread_first(self):
        for reply,error in ((frame(status=0),9),(frame(status=2),2)):
            with self.subTest(error=error):
                self.camera.requests.clear()
                outcome=self.assert_uncertain_once({'reply':reply,'store':False},'frame')
                self.assertTrue(outcome['ack']['measured_shape']);self.assertEqual(outcome['ack']['observed_SDK_error_if_false'],error)
    def test_connection_closed_after_send(self):
        outcome=self.assert_uncertain_once({'mode':'close'},'eof')
        self.assertEqual(outcome['ack']['observed_SDK_error_if_false'],9)
    def test_truncated_ACK_then_close(self):
        reply=bytes.fromhex(next(c for c in OUT if c['name']=='truncated_ack_eof')['received_hex'])
        outcome=self.assert_uncertain_once({'mode':'partial','reply':reply},'eof')
        self.assertFalse(outcome['ack']['positive_ACK'])
    def test_no_ACK_timeout_is_uncertain(self):
        started=time.monotonic()
        self.assert_uncertain_once({'mode':'hold'},'timeout',ack_timeout=.3)
        self.assertLess(time.monotonic()-started,5)
    def test_positive_ACK_but_reread_fails_has_no_restore(self):
        current=self.current();self.camera.get_plan=[None,lambda camera,command:frame(status=0)]
        with self.assertRaises(speaker.WriteUncertain) as found:
            speaker.apply(self.device,1,current['wire'],current['revision'],{'volume':50},_allow_write=True)
        self.assertEqual(found.exception.outcome['reread'],'failed');self.assertIsNone(found.exception.outcome['restore'])
        self.assertEqual(self.camera.commands(),[speaker.WIRE_GET,speaker.WIRE_SET,speaker.WIRE_GET])

class SpeakerRestore(Base):
    def test_reread_mismatch_restores_original_once(self):
        self.camera.set_plan=[{'transform':lambda value:40},{}]
        with self.assertRaises(speaker.WriteNotVerified) as found:self.write({'volume':50})
        outcome=found.exception.outcome;restore=outcome['restore']
        self.assertEqual(outcome['reread_values'],{'volume':40});self.assertFalse(outcome['comparison']['fields_match'])
        self.assertTrue(restore['attempted']);self.assertTrue(restore['ack']['positive_ACK'])
        self.assertTrue(restore['fields_restored']);self.assertTrue(restore['exact_bytes_restored'])
        self.assertEqual(self.camera.commands(),[speaker.WIRE_GET,speaker.WIRE_SET,speaker.WIRE_GET,speaker.WIRE_SET,speaker.WIRE_GET])
        first,second=self.camera.sets();self.assertEqual(first[40],50);self.assertEqual(second[40],30)
        self.assertEqual(self.camera.blobs[speaker.WIRE_GET],speaker_blob(30))
    def test_restore_not_acknowledged_is_reported_without_more_attempts(self):
        self.camera.set_plan=[{'transform':lambda value:40},{'mode':'close','store':False}]
        with self.assertRaises(speaker.WriteNotVerified) as found:self.write({'volume':50})
        restore=found.exception.outcome['restore']
        self.assertIn('non verificato',str(found.exception))
        self.assertFalse(restore['ack']['positive_ACK']);self.assertEqual(restore['ack']['completion'],'eof')
        self.assertIsNone(restore['reread']);self.assertFalse(restore['exact_bytes_restored'])
        self.assertEqual(self.camera.commands(),[speaker.WIRE_GET,speaker.WIRE_SET,speaker.WIRE_GET,speaker.WIRE_SET])
    def test_restore_acknowledged_but_not_applied(self):
        self.camera.set_plan=[{'transform':lambda value:40},{'store':False}]
        with self.assertRaises(speaker.WriteNotVerified) as found:self.write({'volume':50})
        restore=found.exception.outcome['restore']
        self.assertEqual(restore['reread'],'ok');self.assertFalse(restore['fields_restored']);self.assertFalse(restore['exact_bytes_restored'])
        self.assertEqual(len(self.camera.sets()),2)
    def test_reserved_change_on_reread_triggers_restore(self):
        def touched(camera,command):
            data=bytearray(camera.blobs[command]);data[60]=9;return frame(payload=bytes(data))
        self.camera.set_plan=[{},{}]
        current=self.current();self.camera.get_plan=[None,touched]
        with self.assertRaises(speaker.WriteNotVerified) as found:
            speaker.apply(self.device,1,current['wire'],current['revision'],{'volume':50},_allow_write=True)
        self.assertFalse(found.exception.outcome['comparison']['reserved_unchanged'])
        self.assertTrue(found.exception.outcome['restore']['exact_bytes_restored'])

class SecondLens(Base):
    first=1;count=2
    def test_second_lens_channel_is_serialized_in_header_and_tail(self):
        self.camera.blobs[speaker.WIRE_GET][4]=10
        result=self.write({'volume':20},channel=2)
        self.assertTrue(result['verified']);packet=self.camera.sets()[0]
        self.assertEqual(struct.unpack_from('!H',packet,30)[0],2);self.assertEqual(packet[32:36],struct.pack('!I',2))
        self.assertTrue(all(struct.unpack_from('!I',p,32)[0]==2 for c,p in self.camera.requests))

class AudioInput(Base):
    def test_success_and_measured_SDK_tail(self):
        result=self.write({'volume':50},module=audio_input)
        self.assertTrue(result['verified']);self.assertEqual(result['reread_values'],{'input_type':0,'volume':50,'noise_filter':1})
        packet=self.camera.sets()[0];evidence=IN[0]['request']
        self.assertEqual(len(packet),evidence['request_bytes']);self.assertEqual(packet[32:].hex(),evidence['tail_hex'])
        self.assertEqual(hex(struct.unpack_from('!I',packet,4)[0]),evidence['family'])
        self.assertEqual(hex(struct.unpack_from('!I',packet,12)[0]),evidence['command'])
        self.assertEqual(struct.unpack_from('!H',packet,30)[0],evidence['header_channel'])
        self.assertEqual(self.camera.commands(),[audio_input.WIRE_GET,audio_input.WIRE_SET,audio_input.WIRE_GET])
    def test_every_measured_positive_ACK_shape_is_accepted(self):
        for case in (c for c in IN if c['SDK_bool']):
            with self.subTest(case=case['case']):
                self.camera.blobs[audio_input.WIRE_GET][:3]=bytes([0,30,1]);self.camera.requests.clear()
                self.camera.set_plan=[{'reply':bytes.fromhex(case['received_hex'])}]
                self.assertTrue(self.write({'input_type':1,'volume':60,'noise_filter':0},module=audio_input)['verified'])
    def test_every_measured_failure_shape_is_uncertain_once(self):
        for case in (c for c in IN if not c['SDK_bool']):
            with self.subTest(case=case['case']):
                self.camera.blobs[audio_input.WIRE_GET][:3]=bytes([0,30,1]);self.camera.requests.clear()
                mode={'frame':'ack','eof':'partial'}.get(case['completion'],'hold')
                self.camera.set_plan=[{'mode':mode,'reply':bytes.fromhex(case['received_hex']),'store':False}]
                with self.assertRaises(audio_input.WriteUncertain) as found:self.write({'volume':60},module=audio_input,ack_timeout=.3)
                self.assertEqual(found.exception.outcome['ack']['completion'],case['completion'])
                self.assertEqual(found.exception.outcome['ack']['observed_SDK_error_if_false'],case['SDK_error_if_false'])
                self.assertEqual(len(self.camera.sets()),1)
    def test_mismatch_restore_and_policy(self):
        self.camera.set_plan=[{'transform':lambda value:bytes([value[0],value[1],0])},{}]
        with self.assertRaises(audio_input.WriteNotVerified) as found:self.write({'volume':60},module=audio_input)
        self.assertTrue(found.exception.outcome['restore']['exact_bytes_restored'])
        self.assertEqual(bytes(self.camera.blobs[audio_input.WIRE_GET]),bytes([0,30,1,0,0,0,0,0]))
        current=self.current(audio_input)
        for changes in ({'input_type':2},{'noise_filter':3},{'volume':101},{'volume':None},{'gain':1},{}):
            with self.subTest(changes=changes),self.assertRaises(audio_input.WriteRefused):
                audio_input.apply(self.device,1,current['wire'],current['revision'],changes,_allow_write=True)
        reserved=current['wire'][:7]+b'\1'
        with self.assertRaises(audio_input.WriteRefused):
            audio_input.apply(self.device,1,reserved,audio_input.revision(reserved),{'volume':50},_allow_write=True)
        self.assertEqual(self.camera.requests,[])
    def test_unchanged_undocumented_code_is_preserved(self):
        self.camera.blobs[audio_input.WIRE_GET][0]=7
        result=self.write({'volume':55},module=audio_input)
        self.assertTrue(result['verified']);self.assertEqual(self.camera.sets()[0][36:39],bytes([7,55,1]))
    def test_closed_after_send_and_gate(self):
        self.camera.set_plan=[{'mode':'close'}]
        with self.assertRaises(audio_input.WriteUncertain):self.write({'volume':60},module=audio_input)
        self.assertEqual(len(self.camera.sets()),1)
        with self.assertRaises(audio_input.PhysicalWriteBlocked):audio_input.apply(self.device,1,b'','',{'volume':1})
        with self.assertRaises(audio_input.PhysicalWriteBlocked):audio_input.apply(self.device,1,b'','',{'volume':1},_allow_write=1)

PROBE='''
import ctypes,json,sys
loaded=[]
original=ctypes.CDLL.__init__
def record(self,name,*args,**kwargs):
    loaded.append(str(name));return original(self,name,*args,**kwargs)
ctypes.CDLL.__init__=record
sys.path.insert(0,sys.argv[1])
import unittest,test_native_speaker_apply as t
case=t.AudioInput('test_success_and_measured_SDK_tail');result=unittest.TestResult();case.run(result)
case2=t.SpeakerSuccess('test_success_rereads_and_reports_new_revision');case2.run(result)
print(json.dumps({'ok':result.wasSuccessful(),'run':result.testsRun,'loaded':loaded,
    'modules':sorted(m for m in sys.modules if m in ('localcamhub_app.cameras.camera_control','localcamhub_app.cameras.sd_recordings') or 'hcnet' in m.lower())}))
'''

class NoVendorLibrary(unittest.TestCase):
    def test_full_writes_never_load_a_library_or_import_SDK_paths(self):
        process=subprocess.run([sys.executable,'-W','ignore','-c',PROBE,str(HERE / 'tests')],cwd=str(HERE),capture_output=True,text=True,timeout=120)
        self.assertEqual(process.returncode,0,process.stderr)
        report=json.loads(process.stdout.strip().splitlines()[-1])
        self.assertTrue(report['ok']);self.assertEqual(report['run'],2)
        self.assertFalse([name for name in report['loaded'] if 'hcnet' in name.lower()])
        self.assertEqual(report['modules'],[])

if __name__=='__main__':unittest.main()
