# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Private SDK PTZ interoperability candidate; never selected by production routes.

Serializer equivalence does not prove a physical feature. Device ACKs do not prove
movement completion. Production continues using its existing ONVIF controls.

ACKs are judged as the original SDK judges them (bench 2026-11-27, camera_native.read_ack):
status first, size word 16, second word ignored, fourth word 0 or 5. The ACK wait is
counted from the moment the request was sent; a movement whose ACK never arrives is
closed with a reset, so the kernel does not retransmit it after the STOP (as pyEzvizApi
api.py ptz_control, 57be4a4). STOP carries the timed auth word of the session; when the
session is old or the camera answered 151, STOP goes through a new login of its own.
"""
from contextlib import closing
import hashlib
import math
import struct
import time
from localcamhub_app.cameras.hikvision import camera_native as native
from localcamhub_app.cameras.sd_recordings import RecordingError

MOVE_COMMAND=0x30200
SPEED_COMMAND=0x30203
POSITION_GET=0x30292
POSITION_SET=0x30291
ACK_TIMEOUT=1.0  # seconds from the send to the ACK
STOP_FRESH_LOGIN_SECONDS=60  # older sessions send STOP through a new login
STOP_LOGIN_SECONDS=5  # budget of that login, independent of the operation's deadline
DIRECTIONS=frozenset((*range(2,8),*range(11,17),*range(21,30),*range(58,74)))
PRESETS=frozenset((8,9,39))
CRUISE=frozenset((30,31,32,33,37,38))
TRACK=frozenset((34,35,36,44,45,46))

def integer(value,low,high):
    if type(value) is not int or not low<=value<=high:raise ValueError('Parametro movimento non valido.')
    return value

def channel_number(channel):return integer(channel,1,64)

def move_payload(channel,command,stop=False,speed=None):
    channel_number(channel)
    if type(command) is not int or command not in DIRECTIONS or type(stop) is not bool:raise ValueError('Comando movimento non valido.')
    body=struct.pack('!Ii',channel,~command if stop else command)
    if speed is None:return MOVE_COMMAND,body
    return SPEED_COMMAND,body+struct.pack('!I',integer(speed,1,7))

def preset_payload(channel,command,index):
    channel_number(channel)
    if type(command) is not int or command not in PRESETS:raise ValueError('Comando posizione memorizzata non valido.')
    return MOVE_COMMAND,struct.pack('!3I',channel,command,integer(index,1,300))

def cruise_payload(channel,command,route,point,value):
    channel_number(channel)
    if type(command) is not int or command not in CRUISE:raise ValueError('Comando pattuglia non valido.')
    integer(route,1,32);integer(point,0 if command in (37,38) else 1,32)
    integer(value,1 if command==30 else 0,{30:300,31:255,32:40,33:300,37:0,38:0}[command])
    return MOVE_COMMAND,struct.pack('!2IBBH',channel,command,route,point,value)

def track_payload(channel,command):
    channel_number(channel)
    if type(command) is not int or command not in TRACK:raise ValueError('Comando traiettoria non valido.')
    return MOVE_COMMAND,struct.pack('!2I',channel,command)

def bcd_decode(value):
    digits=[(value>>shift)&15 for shift in (12,8,4,0)]
    if any(v>9 for v in digits):raise RecordingError('Formato posizione non verificato.')
    return sum(v*10**(3-i) for i,v in enumerate(digits))

def bcd_encode(value):
    integer(value,0,9999)
    return int(f'{value:04}',16)

def position_state(raw):
    if len(raw)!=8:raise RecordingError('Formato posizione non verificato.')
    _,pan,tilt,zoom=struct.unpack('!4H',raw)
    return {'pan_tenths':bcd_decode(pan),'tilt_tenths':bcd_decode(tilt),'zoom_tenths':bcd_decode(zoom),'revision':hashlib.sha256(raw).hexdigest()}

def position_payload(action,pan_tenths,tilt_tenths,zoom_tenths):
    # This legacy SET has no channel field. Do not invent a multi-lens extension.
    return POSITION_SET,struct.pack('!4H',integer(action,1,5),bcd_encode(pan_tenths),bcd_encode(tilt_tenths),bcd_encode(zoom_tenths))

def duration_seconds(value):
    if type(value) not in (int,float) or not math.isfinite(value) or not .1<=value<=.5:raise ValueError('Durata movimento non valida.')
    return value

class MotionNotConfirmed(RecordingError):
    """The camera refused a PTZ request; ``status``/``sdk_error`` keep the wire status and
    the SDK's error for it (status None: a reply shape the SDK refuses with 43)."""
    def __init__(self,message,status=None,sdk_error=None):
        super().__init__(message);self.status=status;self.sdk_error=sdk_error

class PtzRejected(MotionNotConfirmed):
    """Complete header-only refusal with a status measured on the SDK bench (never retried,
    except STOP): ``device_status`` is the raw status, ``sdk_error`` the SDK's error for it."""
    def __init__(self,status,sdk_error):
        super().__init__('Comando movimento rifiutato dalla telecamera (stato %d): rileggere lo stato.'%status,status,sdk_error)
        self.device_status=status

class PTZ:
    def __init__(self,device,*,_allow_motion=False):self.device=device;self.allow_motion=_allow_motion is True
    def _require_motion(self):
        if not self.allow_motion:raise RecordingError('Comandi PTZ candidati disabilitati: manca una verifica fisica completa.')
    def _exchange(self,command,body,*,read=False,emergency=False,device=None):
        device=self.device if device is None else device
        packet=device.command(command,body)
        # SDK form (captured 2026-11-27): family 0x63000002 and channel BE16 at bytes 30:32.
        if read:packet=packet[:4]+struct.pack('!I',0x63000002)+packet[8:30]+body[:4][2:]+packet[32:]
        # STOP must survive cancellation/expiry of the initiating operation. It
        # uses the same authenticated camera, with an independent bounded socket.
        context=closing(native.Wire(device.host,time.monotonic()+2,None,1)) if emergency else device.wire()
        with context as wire:
            acknowledged=False
            try:
                wire.send(packet)
                wire.deadline=min(wire.deadline,time.monotonic()+ACK_TIMEOUT)  # counted from the send
                if read:
                    _,status,_,reply=wire.frame()
                    acknowledged=True
                    if status!=1:raise MotionNotConfirmed('Comando movimento non confermato: rileggere lo stato.',status,native.sdk_status_error(status))
                else:
                    # The measured POSITION_SET reply may carry eight zero bytes; nothing else may.
                    _,_,reply=native.read_ack(wire,payloads=(b'\0'*8,) if command==POSITION_SET else ())
                    acknowledged=True
            except native.NativeStatusError as error:
                acknowledged=True  # the camera answered: nothing left in flight
                if error.sdk_error is not None:raise PtzRejected(error.status,error.sdk_error) from None
                raise MotionNotConfirmed('Comando movimento non confermato: rileggere lo stato.',error.status,None) from None
            except native.NativeAckError as error:
                acknowledged=True
                raise MotionNotConfirmed('Comando movimento non confermato: rileggere lo stato.',None,error.sdk_error) from None
            finally:
                # A movement without ACK is reset, never retransmitted after the STOP; a STOP
                # keeps the normal close (its retransmission can only help).
                if not acknowledged and not read and not emergency:wire.abort()
        return reply
    def position(self,channel=1):
        return position_state(self._exchange(POSITION_GET,struct.pack('!I',channel_number(channel)),read=True))
    def _actuate(self,payload,*,emergency=False,device=None):
        if not emergency:self._require_motion()
        try:self._exchange(*payload,emergency=emergency,device=device)
        except native.NativeError:raise RecordingError('Comando movimento inviato: verificarne lo stato prima di riprovare.') from None
        return {'acknowledged':True,'physical_completion_verified':False}
    def set_position(self,expected_revision,action,pan_tenths,tilt_tenths,zoom_tenths):
        payload=position_payload(action,pan_tenths,tilt_tenths,zoom_tenths)
        self._require_motion()
        if self.device.count!=1:raise RecordingError('Posizionamento assoluto multiettivo non ancora verificato.')
        if self.position()['revision']!=expected_revision:raise RecordingError('Posizione cambiata: rileggere prima di muovere.')
        return self._actuate(payload)
    def stop(self,channel,command,speed=None):
        payload=move_payload(channel,command,True,speed)
        return self._halt(payload)
    def _stale(self):
        try:return self.device.elapsed()>=STOP_FRESH_LOGIN_SECONDS
        except Exception:return False
    def _fresh_session(self):
        """New login used only for STOP: the session of the operation may be old or invalid."""
        device=self.device
        row={'host':device.host,'username':device.username.decode('utf-8'),'password':device.password.decode('utf-8')}
        return native.Session(row,deadline=time.monotonic()+STOP_LOGIN_SECONDS).login()
    def _halt(self,payload):
        fresh=self._stale()
        for attempt in range(2):
            try:
                if not fresh:return self._actuate(payload,emergency=True)
                session=self._fresh_session()
                try:return self._actuate(payload,emergency=True,device=session)
                finally:session.close()
            except (RecordingError,native.NativeError,AttributeError,UnicodeError) as error:
                if attempt:raise RecordingError('Arresto non confermato: controllare la telecamera.') from None
                # 151: this session is no longer accepted; the second STOP uses a new login.
                if getattr(error,'status',None)==native.SESSION_INVALID_STATUS:fresh=True
    def pulse(self,channel,command,speed=1,duration=.2):
        payload=move_payload(channel,command,False,speed);duration_seconds(duration)
        self._require_motion()
        if self.device.deadline-time.monotonic()<4:raise RecordingError('Ricollegare la telecamera prima di muovere.')
        try:
            self._actuate(payload);time.sleep(duration)
        finally:self.stop(channel,command,speed)
        return {'acknowledged':True,'stop_acknowledged':True,'physical_completion_verified':False}
    def preset(self,channel,command,index):return self._actuate(preset_payload(channel,command,index))
    def configure_cruise(self,channel,command,route,point,value):
        if command==37:raise ValueError('Usare una pattuglia a durata limitata.')
        payload=cruise_payload(channel,command,route,point,value)
        return self._halt(payload) if command==38 else self._actuate(payload)
    def cruise(self,channel,route,duration=.2):
        start=cruise_payload(channel,37,route,0,0);stop=cruise_payload(channel,38,route,0,0);duration_seconds(duration)
        self._require_motion()
        if self.device.deadline-time.monotonic()<4:raise RecordingError('Ricollegare la telecamera prima di muovere.')
        try:self._actuate(start);time.sleep(duration)
        finally:self._halt(stop)
        return {'acknowledged':True,'stop_acknowledged':True,'physical_completion_verified':False}
    def configure_track(self,channel,command):
        if command==36:raise ValueError('Usare una traiettoria a durata limitata.')
        payload=track_payload(channel,command)
        return self._halt(payload) if command in (35,44) else self._actuate(payload)
    def track(self,channel,duration=.2):
        start=track_payload(channel,36);stop=track_payload(channel,44);duration_seconds(duration)
        self._require_motion()
        if self.device.deadline-time.monotonic()<4:raise RecordingError('Ricollegare la telecamera prima di muovere.')
        try:self._actuate(start);time.sleep(duration)
        finally:self._halt(stop)
        return {'acknowledged':True,'stop_acknowledged':True,'physical_completion_verified':False}
