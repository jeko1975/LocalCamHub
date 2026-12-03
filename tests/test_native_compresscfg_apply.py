# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Guarded native SET1041 apply against an owned fake device on TCP loopback.

Only synthetic bytes are used. Non-loopback connections and every SDK loader
are denied for the whole test; no camera, host or vendor DLL is contacted.
"""
from contextlib import contextmanager
import ctypes
import hashlib
import json
import os
from pathlib import Path
import socket
import struct
import threading
import time
import unittest
from unittest.mock import patch
from xml.etree import ElementTree as ET
from localcamhub_app.cameras.hikvision import camera_native as native
from localcamhub_app.cameras.hikvision.camera_native_auth import auth_word
from localcamhub_app.cameras.hikvision import camera_native_compresscfg_set as target
from localcamhub_app.cameras.hikvision import camera_native_compresscfg_v30 as v30
from localcamhub_app.cameras import camera_control as control
from localcamhub_app.cameras import sd_recordings

DATA=(Path(__file__).resolve().parent / 'fixtures' / 'test_compresscfg_sdk_contract_fixtures.json').read_bytes()
if hashlib.sha256(DATA).hexdigest()!='9b93706ecc7111c1b1a0354cdb9ea80b5f2b00e7f7ac92ef2f36f7b7bc13bcd7':
    raise ValueError('Frozen synthetic fixture mismatch.')
CASES=json.loads(DATA)['cases']
ROW={'host':'192.0.2.55','username':'synthetic','password':'synthetic-only'}
SESSION_ID=b'\1\2\3\4';SEED=12345678;KEY=b'0123456789abcdef'
ACK=struct.pack('!4I',16,0,1,0)
ACK7F=struct.pack('!4I',17,0,1,99)+b'\x7f'
_real_connect=socket.create_connection

def guarded_connect(address,*args,**kwargs):
    if address[0]!='127.0.0.1':raise AssertionError('Non-loopback connection denied in tests.')
    return _real_connect(address,*args,**kwargs)

def reply(body):return struct.pack('!4I',16+len(body),0x29000000,1,0)+body

def record(stream,res,brtype,quality,bitrate,fps,iframe,venc,aenc,cplx,avg=0x8040):
    out=bytearray(28);out[0]=stream;out[1]=res;out[2]=brtype;out[3]=quality
    struct.pack_into('!IIH',out,4,bitrate,fps,iframe);out[14]=0;out[16]=venc;out[17]=aenc;out[18]=cplx
    out[20]=3;out[21]=4;out[22]=50;out[23]=1;struct.pack_into('!H',out,26,avg);return bytes(out)

def camera_wire(main_stream=3):
    """A plausible GET1040 wire reply (big-endian), all synthetic values."""
    data=struct.pack('!I',116)+record(main_stream,19,0,2,22,17,50,1,7,1)+b'\x03'+b'\xff'*27
    data+=record(0x81,19,0,2,22,17,50,1,7,1)+record(3,1,1,3,0x80000200,14,25,1,7,1)
    assert len(data)==116
    return data

DIFFERENT=camera_wire()[:5]+b'\x10'+camera_wire()[6:]

CAPS=ET.fromstring('''<AudioVideoCompressInfo><ChannelList><ChannelEntry>
<MainChannel><VideoResolutionList>
<VideoResolutionEntry><Index>19</Index><Name>1920*1080</Name><VideoFrameRate>14,17,18</VideoFrameRate><VideoBitrate><Min>256</Min><Max>8192</Max></VideoBitrate></VideoResolutionEntry>
<VideoResolutionEntry><Index>16</Index><Name>1280*720</Name><VideoFrameRate>14,17</VideoFrameRate><VideoBitrate><Min>128</Min><Max>4096</Max></VideoBitrate></VideoResolutionEntry>
</VideoResolutionList><VideoEncodeType><Range>1,10</Range></VideoEncodeType>
<VideoEncodeEfficiency><Range>0,1,2</Range></VideoEncodeEfficiency><intervalIFrame min="1" max="400"/></MainChannel>
<SubChannelEntry><VideoResolutionList>
<VideoResolutionEntry><Index>1</Index><Name>352*288</Name><VideoFrameRate>14,17</VideoFrameRate><VideoBitrate><Min>32</Min><Max>1024</Max></VideoBitrate></VideoResolutionEntry>
<VideoResolutionEntry><Index>6</Index><Name>640*360</Name><VideoFrameRate>14,17</VideoFrameRate><VideoBitrate><Min>64</Min><Max>2048</Max></VideoBitrate></VideoResolutionEntry>
</VideoResolutionList><VideoEncodeType><Range>1,10</Range></VideoEncodeType>
<VideoEncodeEfficiency><Range>0,1</Range></VideoEncodeEfficiency><intervalIFrame min="1" max="200"/></SubChannelEntry>
<MainAudioEncodeType><Range>1,2,7</Range></MainAudioEncodeType><SubAudioEncodeType><Range>1,2,7</Range></SubAudioEncodeType>
</ChannelEntry></ChannelList></AudioVideoCompressInfo>''')

class FakeDevice:
    """Owned loopback peer: one request per connection, scripted SET replies.

    Each SET pops one action (store, reply): store is 'store' (keep the wire
    body), 'keep' (ignore it) or bytes (normalized value). reply is bytes,
    None for close-without-reply, or ('hold', seconds) before closing.
    """
    def __init__(self,config,actions=()):
        self.config=config;self.actions=list(actions);self.log=[];self.connections=0;self.fail_reread=False
        self.server=socket.socket();self.server.bind(('127.0.0.1',0));self.server.listen(8);self.server.settimeout(.1)
        self.port=self.server.getsockname()[1];self.stopped=threading.Event();self.errors=[]
        self.thread=threading.Thread(target=self.loop,daemon=True);self.thread.start()
    def read(self,conn,count):
        data=bytearray()
        while len(data)<count:
            chunk=conn.recv(count-len(data))
            if not chunk:raise ConnectionError('closed')
            data.extend(chunk)
        return bytes(data)
    def loop(self):
        while not self.stopped.is_set():
            try:conn,_=self.server.accept()
            except socket.timeout:continue
            except OSError:return
            self.connections+=1
            with conn:
                try:self.serve(conn)
                except Exception as error:self.errors.append(repr(error))
    def serve(self,conn):
        conn.settimeout(5);header=self.read(conn,16);size,family,auth,command=struct.unpack('!4I',header)
        packet=header+self.read(conn,size-16)
        if family!=0x63000002 or auth!=auth_word(SESSION_ID,SEED,command,KEY) or packet[20:24]!=SESSION_ID:
            raise AssertionError('Unauthenticated synthetic request.')
        self.log.append((command,packet))
        if command==0x110040:
            if len(packet)!=36:raise AssertionError('Bad GET tail.')
            if self.fail_reread and self.sets():conn.sendall(struct.pack('!4I',16,0x29000000,0,0));return
            conn.sendall(reply(self.config));return
        if command!=0x110041:raise AssertionError('Unexpected command.')
        store,answer=self.actions.pop(0)
        if store=='store':self.config=packet[36:]
        elif isinstance(store,bytes):self.config=store
        if isinstance(answer,tuple):time.sleep(answer[1])
        elif answer is not None:conn.sendall(answer)
    def commands(self):return [command for command,_ in self.log]
    def sets(self):return [packet for command,packet in self.log if command==0x110041]
    def close(self):
        self.stopped.set();self.thread.join(2);self.server.close()

class LoopbackSession(native.Session):
    """Pre-authenticated synthetic session whose wire reaches only the peer."""
    def __init__(self,port):
        super().__init__(ROW,deadline=time.monotonic()+60)
        self.session_id=SESSION_ID;self.seed=SEED;self.key=KEY;self.local_ip=b'\1\2\3\4';self.port=port
    def login(self):raise AssertionError('No login in synthetic tests.')
    @contextmanager
    def wire(self,idle=8):
        wire=object.__new__(native.Wire);wire.deadline=self.deadline;wire.stop=None;wire.idle=idle
        wire.last=time.monotonic();wire.on_tick=None
        try:wire.sock=socket.create_connection(('127.0.0.1',self.port),timeout=2)
        except OSError:raise native.NativeNetworkError('synthetic connect failure') from None
        wire.sock.settimeout(.05)
        try:yield wire
        finally:wire.close()

def deny(*args,**kwargs):raise AssertionError('SDK/DLL loading denied in tests.')

class CompressionApplyTests(unittest.TestCase):
    def setUp(self):
        self.patches=[patch.object(socket,'create_connection',guarded_connect),
            patch.object(sd_recordings,'library',side_effect=deny),
            patch.object(sd_recordings,'session',side_effect=deny),
            patch.object(ctypes,'WinDLL',side_effect=deny,create=True),
            patch.object(ctypes,'CDLL',side_effect=deny),
            patch.object(os,'add_dll_directory',side_effect=deny,create=True)]
        self.mocks=[p.start() for p in self.patches];self.devices=[]
    def tearDown(self):
        for device in self.devices:device.close()
        for p in reversed(self.patches):p.stop()
        for mock in self.mocks[1:]:self.assertFalse(mock.called,'SDK loader was called')
    def device(self,config,actions=()):
        device=FakeDevice(config,actions);self.devices.append(device);return device,LoopbackSession(device.port)
    def run_apply(self,session,original,after,channel=1,**kwargs):
        return target.apply(session,channel,original,after,revision=target.wire_revision(original),_allow_write=True,**kwargs)
    def bitrate_change(self,original):
        after=bytearray(target.sdk_view(original));struct.pack_into('<I',after,8,0x80000c00);return bytes(after)
    def assert_no_peer_errors(self,device):self.assertEqual(device.errors,[])

    def test_success_rereads_sends_once_and_verifies(self):
        original=camera_wire();device,session=self.device(original,[('store',ACK)])
        after=self.bitrate_change(original)
        result=self.run_apply(session,original,after)
        self.assertTrue(result['verified']);self.assertIsNone(result['restore'])
        self.assertEqual(device.commands(),[0x110040,0x110041,0x110040])
        self.assertEqual(result['set_commands_sent'],1);self.assertEqual(result['changed_fields'],['normal_recording.video_bitrate'])
        packet=device.sets()[0]
        self.assertEqual(packet,target.encode_request(packet[:32],1,after))
        self.assertEqual(struct.unpack_from('!I',packet,12)[0],0x110041);self.assertEqual(struct.unpack_from('!H',packet,30)[0],1)
        self.assertEqual(result['sdk_view_after'][4:32],after[4:32]);self.assertEqual(result['wire_after'],device.config)
        self.assertEqual(result['revision_after'],target.wire_revision(device.config));self.assert_no_peer_errors(device)

    def test_positive_fixture_requests_are_byte_identical_through_apply(self):
        covered=[]
        for case in CASES:
            if case['request'] is None or case['capacity']!=116 or not case['SDK_bool']:continue
            raw=bytes.fromhex(case['input_hex']);tail=bytes.fromhex(case['request']['tail_hex']);body=tail[4:]
            if target.sdk_view(body)!=raw:continue
            original=bytearray(body);original[5]^=0x01;original=bytes(original)
            with self.subTest(case=case['name']):
                device,session=self.device(original,[('store',ACK)])
                result=self.run_apply(session,original,raw,case['channel'])
                packet=device.sets()[0]
                self.assertEqual(packet[32:],tail);self.assertEqual(len(packet),case['request']['request_bytes'])
                self.assertEqual(struct.unpack_from('!H',packet,30)[0],case['request']['header_channel_BE16'])
                self.assertTrue(result['verified']);covered.append(case['name'])
        self.assertEqual(sorted(covered),['baseline','event_auto','event_enabled','selectors','zero'])

    def test_measured_alternative_positive_ack(self):
        original=camera_wire();device,session=self.device(original,[('store',ACK7F)])
        self.assertTrue(self.run_apply(session,original,self.bitrate_change(original))['verified'])

    def test_changed_revision_is_refused_before_any_set(self):
        original=camera_wire();other=bytearray(original);other[5]=16
        device,session=self.device(bytes(other))
        with self.assertRaises(target.RevisionChanged) as caught:self.run_apply(session,original,self.bitrate_change(original))
        self.assertFalse(caught.exception.outcome['sent']);self.assertEqual(device.commands(),[0x110040])
        with self.assertRaises(target.RevisionChanged):
            target.apply(session,1,original,self.bitrate_change(original),revision='0'*64,_allow_write=True)
        self.assertEqual(device.commands(),[0x110040])

    def test_unknown_or_negative_ack_is_never_retried(self):
        original=camera_wire()
        for answer,error,code in ((struct.pack('!4I',16,0,3,0),target.WriteUncertain,None),
                                   (struct.pack('!4I',17,0,1,0)+b'\0',target.WriteUncertain,None),
                                   (struct.pack('!4I',0,0,1,0),target.WriteUncertain,None),
                                   (struct.pack('!4I',16,0,0,0),target.WriteRejected,9),
                                   (struct.pack('!4I',16,0,2,0),target.WriteRejected,2)):
            with self.subTest(answer=answer.hex()):
                device,session=self.device(original,[('store',answer)])
                with self.assertRaises(error) as caught:self.run_apply(session,original,self.bitrate_change(original))
                self.assertEqual(device.commands(),[0x110040,0x110041])
                self.assertEqual(caught.exception.outcome['set_commands_sent'],1)
                self.assertEqual(caught.exception.outcome['set']['observed_SDK_error'],code)
                self.assertIn('ileggere',str(caught.exception))

    def test_connection_closed_or_silent_after_send_is_uncertain(self):
        original=camera_wire()
        for answer in (None,struct.pack('!4I',24,0,1,0)+b'\0'*4,('hold',.6)):
            with self.subTest(answer=answer):
                device,session=self.device(original,[('store',answer)])
                with self.assertRaises(target.WriteUncertain) as caught:
                    self.run_apply(session,original,self.bitrate_change(original),ack_timeout=.3)
                self.assertTrue(caught.exception.outcome['sent'])
                self.assertEqual(device.commands(),[0x110040,0x110041])
                self.assertIn('rileggere',str(caught.exception))

    def test_reread_mismatch_restores_original_once(self):
        for main_stream,expected in ((3,'restored_exact'),(0,'restored_sdk_equivalent')):
            with self.subTest(main_stream=main_stream):
                original=camera_wire(main_stream);device,session=self.device(original,[('keep',ACK),('store',ACK)])
                with self.assertRaises(target.WriteNotVerified) as caught:
                    self.run_apply(session,original,self.bitrate_change(original))
                self.assertNotIsInstance(caught.exception,target.RestoreFailed)
                outcome=caught.exception.outcome
                self.assertEqual(outcome['restore']['result'],expected);self.assertEqual(outcome['set_commands_sent'],2)
                self.assertEqual(outcome['mismatch'],['normal_recording.video_bitrate'])
                self.assertEqual(device.commands(),[0x110040,0x110041,0x110040,0x110041,0x110040])
                restore=device.sets()[1];self.assertEqual(restore,target.encode_request(restore[:32],1,target.sdk_view(original)))
                self.assertEqual(target.sdk_view(device.config),target.sdk_view(original))

    def test_normalized_value_counts_as_mismatch(self):
        original=camera_wire();normalized=bytearray(original);struct.pack_into('!I',normalized,8,0x80000800)
        device,session=self.device(original,[(bytes(normalized),ACK),('store',ACK)])
        with self.assertRaises(target.WriteNotVerified) as caught:self.run_apply(session,original,self.bitrate_change(original))
        self.assertEqual(caught.exception.outcome['restore']['result'],'restored_exact')

    def test_failed_restore_is_reported_without_further_attempts(self):
        original=camera_wire()
        for restore_action,expected in ((('keep',None),'restore_uncertain'),(('keep',struct.pack('!4I',16,0,2,0)),'restore_rejected'),
                                         ((DIFFERENT,ACK),'restore_mismatch')):
            with self.subTest(expected=expected):
                device,session=self.device(original,[('keep',ACK),restore_action])
                with self.assertRaises(target.RestoreFailed) as caught:
                    self.run_apply(session,original,self.bitrate_change(original),ack_timeout=.3)
                self.assertEqual(caught.exception.outcome['restore']['result'],expected)
                self.assertEqual(len(device.sets()),2);self.assertEqual(caught.exception.outcome['set_commands_sent'],2)

    def test_schema_fields_and_capability_constraints(self):
        original=camera_wire()
        changes={'main_resolution':16,'main_codec':10,'main_efficiency':2,'main_fps':14,'main_bitrate':3072,
                 'main_rate_mode':1,'main_quality':0,'main_audio':0,'main_audio_codec':1,'main_keyframe':100,
                 'sub_resolution':6,'sub_codec':10,'sub_efficiency':0,'sub_fps':17,'sub_bitrate':1024,
                 'sub_rate_mode':0,'sub_quality':1,'sub_audio':0,'sub_audio_codec':2,'sub_keyframe':50}
        fields,_=control.schema('encoding',target.sdk_view(original),CAPS)
        self.assertEqual(sorted(f['key'] for f in fields),sorted(changes))
        device,session=self.device(original,[('store',ACK)])
        result=target.apply(session,1,original,changes,revision=target.wire_revision(original),caps=CAPS,_allow_write=True)
        self.assertTrue(result['verified']);self.assertEqual(result['mismatch'],[])
        reread={f['key']:f['value'] for f in control.schema('encoding',result['sdk_view_after'],CAPS)[0]}
        self.assertEqual(reread,changes)
        body=device.config;self.assertEqual(body[4],1);self.assertEqual(body[88],1)
        for bad in ({'main_fps':18,'main_resolution':16},{'main_bitrate':16384},{'sub_codec':2},{'unknown':1},{}):
            with self.subTest(bad=bad),self.assertRaises(target.InputPolicyError):
                target.apply(session,1,original,bad,revision=target.wire_revision(original),caps=CAPS,_allow_write=True)
        self.assertEqual(len(device.sets()),1)

    def test_local_refusals_never_connect(self):
        original=camera_wire();device,session=self.device(original)
        base=target.sdk_view(original)
        def edit(offset,value):
            raw=bytearray(base);raw[offset]=value;return bytes(raw)
        size115=bytearray(base);struct.pack_into('<I',size115,0,115)
        for after,error in ((bytes(size115),target.ObservedInputSizeRejected),(edit(33,1),target.InputPolicyError),
                            (edit(32,0),target.InputPolicyError),(edit(19,1),target.InputPolicyError),
                            (edit(4,255),target.InputPolicyError),(edit(60,2),target.InputPolicyError),(b'short',target.InputPolicyError)):
            with self.subTest(after=after[:8].hex()),self.assertRaises(error):self.run_apply(session,original,after)
        for channel in (0,65,True):
            with self.subTest(channel=channel),self.assertRaises(target.InputPolicyError):
                self.run_apply(session,original,self.bitrate_change(original),channel)
        # Reserved record wire254 normalizes to SDK254, an unmeasured SET input for that role:
        # also the restore would be unmeasured, so nothing is sent.
        unmeasured=bytearray(original);unmeasured[32]=254;unmeasured=bytes(unmeasured)
        with self.assertRaises(target.InputPolicyError):self.run_apply(session,unmeasured,self.bitrate_change(unmeasured))
        self.assertEqual(device.connections,0)
        self.assertEqual(self.run_apply(session,original,base)['sent'],False);self.assertEqual(device.connections,0)

    def test_event_record_view1_uses_the_sdk_code_measured_on_a_real_camera(self):
        # Shape seen on a real C90 on 2026-11-27 (all values here synthetic): GET event record
        # wire 0 -> SDK view 1. The original SDK serialized view 1 as wire 3 and 126 as 126
        # (loopback relay that held back every SET); before the fix this was a local refusal.
        for view,wire_code in ((1,3),(126,126)):
            abi=bytearray(target.sdk_view(camera_wire()));abi[60]=view
            with self.subTest(view=view):self.assertEqual(target.encode_payload(bytes(abi))[60],wire_code)
        original=bytearray(camera_wire());original[60]=0;original=bytes(original)
        self.assertEqual(target.sdk_view(original)[60],1)
        physical_ack=struct.pack('!4I',16,1,1,0)
        device,session=self.device(original,[('store',physical_ack),('store',physical_ack)])
        after=bytearray(target.sdk_view(original));struct.pack_into('<I',after,92,0x80000100);after=bytes(after)
        result=self.run_apply(session,original,after)
        self.assertTrue(result['verified']);self.assertEqual(result['changed_fields'],['network_transfer.video_bitrate'])
        packet=device.sets()[0];self.assertEqual(packet,target.encode_request(packet[:32],1,after));self.assertEqual(packet[36+60],3)
        # Restore from the new revision: the SDK view returns identical, the wire keeps the SDK code 3.
        current=device.config;restored=self.run_apply(session,current,target.sdk_view(original))
        self.assertTrue(restored['verified']);self.assertEqual(target.sdk_view(device.config),target.sdk_view(original))
        self.assertEqual(len(device.sets()),2);self.assert_no_peer_errors(device)

    def test_channels_reach_header_and_body(self):
        for channel in (2,64):
            with self.subTest(channel=channel):
                original=camera_wire();device,session=self.device(original,[('store',ACK)])
                self.assertTrue(self.run_apply(session,original,self.bitrate_change(original),channel)['verified'])
                for command,packet in device.log:
                    self.assertEqual(packet[32:36],struct.pack('!I',channel))
                self.assertEqual(struct.unpack_from('!H',device.sets()[0],30)[0],channel)

    def test_reserved_record_follows_measured_SDK_mapping(self):
        original=bytearray(camera_wire());original[32]=0xff;original=bytes(original)
        device,session=self.device(original,[('store',ACK)])
        self.assertTrue(self.run_apply(session,original,self.bitrate_change(original))['verified'])
        self.assertEqual(device.config[32],3);self.assertEqual(device.config[33:60],b'\xff'*27)

    def test_failed_reread_after_ack_is_uncertain_without_restore(self):
        original=camera_wire();device,session=self.device(original,[('store',ACK)]);device.fail_reread=True
        with self.assertRaises(target.WriteUncertain) as caught:self.run_apply(session,original,self.bitrate_change(original))
        self.assertIsNone(caught.exception.outcome['restore'])
        self.assertEqual(device.commands(),[0x110040,0x110041,0x110040])

    def test_unreachable_set_connection_is_not_sent_and_not_retried(self):
        original=camera_wire();device,session=self.device(original,[('store',ACK)])
        opened=session.wire
        calls=[]
        def flaky(idle=8):
            calls.append(idle)
            if len(calls)==2:raise native.NativeNetworkError('synthetic connect failure')
            return opened(idle)
        session.wire=flaky
        with self.assertRaises(target.CompressionWriteError) as caught:self.run_apply(session,original,self.bitrate_change(original))
        self.assertFalse(caught.exception.outcome['sent']);self.assertEqual(device.commands(),[0x110040]);self.assertEqual(len(calls),2)

    def test_write_is_blocked_without_private_argument(self):
        original=camera_wire();device,session=self.device(original,[('store',ACK)])
        class Trap:
            def __getattribute__(self,name):raise AssertionError('No argument access allowed')
        for flag in (False,1,'true','True',None):
            with self.subTest(flag=flag),self.assertRaises(target.PhysicalWriteBlocked):
                target.apply(Trap(),1,original,self.bitrate_change(original),revision=target.wire_revision(original),_allow_write=flag)
        with self.assertRaises(target.PhysicalWriteBlocked):target.apply(session,1,original,{'_allow_write':True})
        self.assertEqual(device.connections,0)

if __name__=='__main__':
    unittest.main()
