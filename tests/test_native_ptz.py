"""Private PTZ candidate tests. Synthetic devices only, no SDK or LAN calls."""
from contextlib import contextmanager
import struct
import threading
import time
import unittest
from unittest.mock import patch,Mock
from localcamhub_app.cameras.hikvision import camera_native as protocol
from localcamhub_app.cameras.hikvision import camera_native_ptz as ptz
from localcamhub_app.cameras.hikvision import camera_native_settings as settings
from localcamhub_app.cameras import camera_control as control
from localcamhub_app.cameras import sd_recordings as sd
from localcamhub_app.cameras import sd_recordings_sdk  # the DLL loader lives here; sd_recordings only re-exports it

class Wire:
    def __init__(self,device,emergency=False):self.device=device;self.emergency=emergency;self.deadline=time.monotonic()+10
    def send(self,packet):
        if self.device.cancel.is_set() and not self.emergency:raise protocol.NativeNetworkError('cancelled')
        self.packet=packet;self.device.sent.append((packet,self.emergency))
    def frame(self):
        command=struct.unpack_from('!I',self.packet,12)[0]
        if command==ptz.POSITION_GET:return 0x123,1,0,self.device.position
        if self.emergency:
            self.device.stop_attempts+=1
            if self.device.stop_attempts<=self.device.stop_failures:raise protocol.NativeNetworkError('stop timeout')
            return 1,1,0,b''
        if self.device.cancel_after_start:self.device.cancel.set()
        if self.device.failure:raise self.device.failure
        if command==ptz.POSITION_SET:self.device.position=self.packet[32:]
        return self.device.ack
    def read(self,count):
        # Byte view of frame() for camera_native.read_ack: (word, status, fourth word, body).
        if not hasattr(self,'pending'):
            word,status,returned,body=self.frame();size=self.device.size_word.get('size',16+len(body))
            self.pending=struct.pack('!4I',size,word,status,returned)+body
        out,self.pending=self.pending[:count],self.pending[count:];return out
    def abort(self):self.device.aborted+=1
    def close(self):self.device.closed+=1

class Device:
    def __init__(self):
        self.host='192.0.2.1';self.count=1;self.deadline=time.monotonic()+80;self.cancel=threading.Event();self.sent=[]
        self.position=struct.pack('!4H',0,0x1750,0x0789,0x1100);self.failure=None;self.ack=(1,1,0,b'')
        self.stop_attempts=0;self.stop_failures=0;self.cancel_after_start=False;self.closed=0;self.emergency_arguments=[]
        self.aborted=0;self.size_word={}
    def command(self,command,body=b''):return struct.pack('!4I',32+len(body),0x63000000,0,command)+b'\0'*16+body
    @contextmanager
    def wire(self):
        wire=Wire(self)
        try:yield wire
        finally:wire.close()
    def emergency(self,host,deadline,stop,idle):
        self.emergency_arguments.append((host,deadline,stop,idle));return Wire(self,True)

def commands(device):return [(struct.unpack_from('!I',raw,12)[0],raw[32:],emergency) for raw,emergency in device.sent]

class Codec(unittest.TestCase):
    def test_start_stop_complement_and_speed_match_sdk_wire_examples(self):
        self.assertEqual(ptz.move_payload(1,23), (0x30200,bytes.fromhex('0000000100000017')))
        self.assertEqual(ptz.move_payload(2,23,True,7),(0x30203,bytes.fromhex('00000002ffffffe800000007')))
        self.assertEqual(ptz.preset_payload(1,8,300),(0x30200,bytes.fromhex('00000001000000080000012c')))
        self.assertEqual(ptz.cruise_payload(1,30,32,32,300),(0x30200,bytes.fromhex('000000010000001e2020012c')))
        self.assertEqual(ptz.track_payload(2,44),(0x30200,bytes.fromhex('000000020000002c')))
    def test_position_bcd_is_tenths_not_binary_words_and_set_has_no_channel(self):
        state=ptz.position_state(struct.pack('!4H',0,0x1750,0x0789,0x1100))
        self.assertEqual((state['pan_tenths'],state['tilt_tenths'],state['zoom_tenths']),(1750,789,1100))
        self.assertEqual(ptz.position_payload(5,1750,789,1100),(0x30291,bytes.fromhex('0005175007891100')))
        for raw in (b'',b'bad',struct.pack('!4H',0,0x1a00,0,0)):
            with self.assertRaises(sd.RecordingError):ptz.position_state(raw)
    def test_invalid_arguments_fail_before_any_transport(self):
        calls=[lambda:ptz.move_payload(True,23),lambda:ptz.move_payload(1,True),lambda:ptz.move_payload(1,99),lambda:ptz.move_payload(1,23,1),
               lambda:ptz.move_payload(1,23,False,0),lambda:ptz.move_payload(1,23,False,8),lambda:ptz.preset_payload(1,8,0),
               lambda:ptz.preset_payload(1,9,301),lambda:ptz.cruise_payload(1,31,33,1,1),lambda:ptz.cruise_payload(1,31,1,1,256),
               lambda:ptz.cruise_payload(1,32,1,1,41),lambda:ptz.cruise_payload(1,30,1,1,301),lambda:ptz.track_payload(1,99),
               lambda:ptz.position_payload(0,0,0,0),lambda:ptz.position_payload(1,True,0,0),lambda:ptz.position_payload(1,10000,0,0)]
        for call in calls:
            with self.assertRaises(ValueError):call()

class Transport(unittest.TestCase):
    def test_default_candidate_is_read_only_and_does_not_even_emit_stop(self):
        device=Device();candidate=ptz.PTZ(device)
        current=candidate.position();device.sent.clear()
        calls=[lambda:candidate.set_position(current['revision'],2,1770,789,1100),lambda:candidate.pulse(1,23),lambda:candidate.preset(1,8,1),lambda:candidate.cruise(1,1),lambda:candidate.track(1),lambda:candidate.configure_cruise(1,30,1,1,1),lambda:candidate.configure_track(1,34)]
        for call in calls:
            with self.assertRaisesRegex(sd.RecordingError,'disabilitati'):call()
        self.assertFalse(device.sent)
    def test_stop_remains_available_without_enabling_experimental_motion(self):
        device=Device();device.cancel.set()
        with patch.object(protocol,'Wire',side_effect=device.emergency):self.assertTrue(ptz.PTZ(device).stop(1,23)['acknowledged'])
        self.assertEqual(device.stop_attempts,1)
    def test_position_read_save_uses_native_candidate_and_does_not_claim_completion(self):
        device=Device();candidate=settings.Settings(device).ptz(_allow_motion=True)
        with patch.object(sd_recordings_sdk,'library',side_effect=AssertionError('SDK loaded')):
            before=candidate.position();result=candidate.set_position(before['revision'],2,1770,789,1100)
        self.assertTrue(result['acknowledged']);self.assertFalse(result['physical_completion_verified'])
        self.assertEqual(candidate.position()['pan_tenths'],1770)
        self.assertEqual(struct.unpack_from('!I',device.sent[0][0],4)[0],0x63000002)
        self.assertEqual(len([x for x in commands(device) if x[0]==ptz.POSITION_SET]),1)
    def test_stale_position_and_unverified_multilens_set_never_actuate(self):
        device=Device();candidate=ptz.PTZ(device,_allow_motion=True)
        with self.assertRaises(sd.RecordingError):candidate.set_position('stale',2,1770,789,1100)
        device.count=2
        with self.assertRaises(sd.RecordingError):candidate.set_position(candidate.position()['revision'],2,1770,789,1100)
        self.assertFalse(any(c==ptz.POSITION_SET for c,_,_ in commands(device)))
    def test_only_position_ack_accepts_the_observed_eight_zero_padding(self):
        device=Device();device.ack=(1,1,0,b'\0'*8);candidate=ptz.PTZ(device,_allow_motion=True)
        self.assertTrue(candidate.set_position(candidate.position()['revision'],2,1770,789,1100)['acknowledged'])
        with self.assertRaises(sd.RecordingError):candidate.preset(1,8,1)
        device.ack=(1,1,0,b'\0'*7+b'X')
        with self.assertRaises(sd.RecordingError):candidate.set_position(candidate.position()['revision'],2,1780,789,1100)
    def test_pulse_always_stops_with_cancellation_independent_deadline(self):
        device=Device();device.cancel_after_start=True
        with patch.object(protocol,'Wire',side_effect=device.emergency),patch.object(ptz.time,'sleep'):
            result=ptz.PTZ(device,_allow_motion=True).pulse(1,23,1,.1)
        self.assertTrue(result['stop_acknowledged']);self.assertFalse(result['physical_completion_verified'])
        self.assertEqual(commands(device),[(0x30203,bytes.fromhex('000000010000001700000001'),False),(0x30203,bytes.fromhex('00000001ffffffe800000001'),True)])
        self.assertTrue(device.cancel.is_set());host,deadline,stop,idle=device.emergency_arguments[0]
        self.assertEqual(host,device.host);self.assertIsNone(stop);self.assertLessEqual(deadline-time.monotonic(),2);self.assertEqual(idle,1);self.assertEqual(device.closed,2)
    def test_uncertain_start_is_not_retried_but_stop_is_still_sent(self):
        # (0,1,0) is an ACK for the SDK (second word ignored); fourth word 7 is not.
        for failure,ack in ((protocol.NativeNetworkError('timeout'),(1,1,0,b'')),(None,(1,1,7,b'')),(None,(1,0,0,b'')),(None,(1,1,0,b'extra'))):
            device=Device();device.failure=failure;device.ack=ack
            with patch.object(protocol,'Wire',side_effect=device.emergency),patch.object(ptz.time,'sleep'),self.assertRaises(sd.RecordingError) as raised:
                ptz.PTZ(device,_allow_motion=True).pulse(1,23)
            self.assertNotIsInstance(raised.exception,sd.RetryableRecordingError)
            self.assertEqual(len([x for x in commands(device) if not x[2]]),1);self.assertEqual(device.stop_attempts,1)
    def test_keyboard_interrupt_still_attempts_stop(self):
        device=Device()
        with patch.object(protocol,'Wire',side_effect=device.emergency),patch.object(ptz.time,'sleep',side_effect=KeyboardInterrupt),self.assertRaises(KeyboardInterrupt):ptz.PTZ(device,_allow_motion=True).pulse(1,23)
        self.assertEqual(device.stop_attempts,1)
    def test_only_stop_can_retry_and_reports_failed_stop(self):
        for failures in (1,2):
            device=Device();device.stop_failures=failures
            with patch.object(protocol,'Wire',side_effect=device.emergency):
                if failures==1:self.assertTrue(ptz.PTZ(device,_allow_motion=True).stop(1,23)['acknowledged'])
                else:
                    with self.assertRaisesRegex(sd.RecordingError,'Arresto'):ptz.PTZ(device,_allow_motion=True).stop(1,23)
            self.assertEqual(device.stop_attempts,2)
    def test_duration_and_expired_session_never_start_motion(self):
        for duration in (True,0,.01,.51,float('nan'),float('inf')):
            device=Device()
            with self.assertRaises(ValueError):ptz.PTZ(device,_allow_motion=True).pulse(1,23,duration=duration)
            self.assertFalse(device.sent)
        device=Device();device.deadline=time.monotonic()+1
        with self.assertRaises(sd.RecordingError):ptz.PTZ(device,_allow_motion=True).pulse(1,23)
        self.assertFalse(device.sent)
    def test_bounded_cruise_and_track_stop_after_uncertain_start(self):
        for method in ('cruise','track'):
            device=Device();device.failure=protocol.NativeNetworkError('timeout');candidate=ptz.PTZ(device,_allow_motion=True)
            with patch.object(protocol,'Wire',side_effect=device.emergency),self.assertRaises(sd.RecordingError):
                candidate.cruise(1,1) if method=='cruise' else candidate.track(1)
            self.assertEqual(len(device.sent),2);self.assertEqual(device.stop_attempts,1)
            with self.assertRaises(ValueError):candidate.configure_cruise(1,37,1,0,0)
            with self.assertRaises(ValueError):candidate.configure_track(1,36)
    def test_production_ptz_cannot_select_candidate_via_request_fields(self):
        device=Mock();device.discover.return_value=device
        with patch.object(control,'Onvif',return_value=device),patch.object(control,'settings_session',side_effect=AssertionError('native selected')):
            control.run({'host':'192.0.2.1'},{'action':'stop','lens':1,'_native_ptz':True,'_native_settings':True})
        device.stop.assert_called_once_with(1)

class StopAndAck(unittest.TestCase):
    """R6 (2026-11-27): STOP con parola valida, attesa dall'invio, reset senza ACK dello START."""
    def loopback(self):
        import native_ptz_test_support as fake
        return fake
    def test_ack_wait_is_counted_from_the_send(self):
        device=Device();seen=[]
        class Slow(Wire):
            def send(self,packet):time.sleep(.3);super().send(packet);seen.append(time.monotonic())
            def read(self,count):seen.append(self.deadline);return super().read(count)
        @contextmanager
        def wire():
            value=Slow(device)
            try:yield value
            finally:value.close()
        device.wire=wire
        ptz.PTZ(device,_allow_motion=True).preset(1,8,1)
        sent_at,deadline=seen[0],seen[1]
        self.assertGreaterEqual(deadline,sent_at+ptz.ACK_TIMEOUT-.05);self.assertLessEqual(deadline,sent_at+ptz.ACK_TIMEOUT+.05)
    def test_start_without_ack_is_reset_and_stop_is_not(self):
        device=Device();device.failure=protocol.NativeNetworkError('timeout');device.stop_failures=1
        with patch.object(protocol,'Wire',side_effect=device.emergency),patch.object(ptz.time,'sleep'),self.assertRaises(sd.RecordingError):
            ptz.PTZ(device,_allow_motion=True).pulse(1,23)
        self.assertEqual(device.aborted,1)  # solo lo START; lo STOP fallito una volta e' ritentato, mai resettato
        self.assertEqual(device.stop_attempts,2)
        device=Device();device.ack=(1,0,0,b'')  # lo START ha avuto risposta (rifiuto): nessun reset
        with patch.object(protocol,'Wire',side_effect=device.emergency),patch.object(ptz.time,'sleep'),self.assertRaises(sd.RecordingError):
            ptz.PTZ(device,_allow_motion=True).pulse(1,23)
        self.assertEqual(device.aborted,0)
    def test_real_socket_reset_option(self):
        # Telecamera loopback che non risponde: START resettato dopo ACK_TIMEOUT, STOP comunque inviato.
        fake=self.loopback();aborted=[]
        real_abort=protocol.Wire.abort
        def abort(wire):aborted.append(True);real_abort(wire)
        with fake.session() as (camera,device):
            camera.reply[ptz.SPEED_COMMAND]='stall'
            with patch.object(ptz,'ACK_TIMEOUT',.3),patch.object(ptz.time,'sleep'),patch.object(protocol.Wire,'abort',abort):
                with self.assertRaises(sd.RecordingError):ptz.PTZ(device,_allow_motion=True).pulse(1,23)
            sent=camera.sent(ptz.SPEED_COMMAND)
        self.assertEqual(aborted,[True]);self.assertEqual(len(sent),3)  # START, STOP, STOP ritentato
    def test_measured_refusal_keeps_status_and_sdk_error(self):
        fake=self.loopback()
        with fake.session() as (camera,device):
            camera.reply[ptz.MOVE_COMMAND]=struct.pack('!4I',16,14,14,0)
            with self.assertRaises(ptz.PtzRejected) as raised:ptz.PTZ(device,_allow_motion=True)._exchange(*ptz.preset_payload(1,8,1))
        self.assertEqual((raised.exception.device_status,raised.exception.sdk_error),(14,11))
    def test_stop_with_timed_word_after_10_seconds(self):
        fake=self.loopback();now=[1000.0]
        with patch.object(protocol,'tick_seconds',lambda:int(now[0])),fake.session() as (camera,device):
            camera.clock=lambda:now[0];camera.login_times={k:now[0] for k in camera.login_times};now[0]+=25
            self.assertTrue(ptz.PTZ(device).stop(1,23)['acknowledged'])
            self.assertEqual((camera.logins,camera.late_auth),(1,0))
    def test_stop_on_an_old_session_uses_a_new_login(self):
        fake=self.loopback();now=[1000.0]
        with patch.object(protocol,'tick_seconds',lambda:int(now[0])),fake.session() as (camera,device):
            camera.clock=lambda:now[0];camera.login_times={k:now[0] for k in camera.login_times};now[0]+=ptz.STOP_FRESH_LOGIN_SECONDS+5
            self.assertTrue(ptz.PTZ(device).stop(1,23)['acknowledged'])
            self.assertEqual(camera.logins,2);self.assertEqual(camera.logouts,1)  # la sessione dello STOP e' chiusa
            self.assertIsNotNone(device.session_id)
    def test_stop_answered_151_is_resent_through_a_new_login(self):
        fake=self.loopback();now=[1000.0]
        with patch.object(protocol,'tick_seconds',lambda:1000),fake.session() as (camera,device):
            camera.clock=lambda:now[0];camera.login_times={k:now[0] for k in camera.login_times}
            now[0]+=30  # parola della sessione fuori tempo per la telecamera
            self.assertTrue(ptz.PTZ(device).stop(1,23)['acknowledged'])
            self.assertEqual(camera.late_auth,1);self.assertEqual(camera.logins,2)
            self.assertEqual(len(camera.sent(ptz.MOVE_COMMAND)),1)  # solo lo STOP accettato e' registrato
    def test_motion_still_needs_the_private_flag(self):
        fake=self.loopback()
        with fake.session() as (camera,device):
            with self.assertRaises(sd.RecordingError):ptz.PTZ(device).pulse(1,23)
            self.assertEqual(camera.sent(ptz.SPEED_COMMAND,ptz.MOVE_COMMAND),[])

if __name__=='__main__':unittest.main()
