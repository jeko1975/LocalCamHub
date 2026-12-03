# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""SET3238 encoder and the guarded single-attempt native write of the speaker group.

`apply(..., _allow_write=True)` is the only entry point that sends anything and is
reachable only from an explicit private Python argument: no HTTP route, worker
request or settings default selects it. Without that exact argument it raises
`PhysicalWriteBlocked` before inspecting any supplied object.

The guarded transaction below is shared with SET3202 (audio input) of the same
group. It never imports camera_control/sd_recordings and never loads a DLL.
"""
import hashlib
import socket
import struct
import time

SDK_SET=3238
WIRE_SET=0x113027
WIRE_GET=0x113026
SIZE=68
FAMILY=0x63000002
DEFAULT_ACK_TIMEOUT=8.0
MAX_ACK_TIMEOUT=30.0
MAX_REPLY=4096

class InputPolicyError(ValueError):
    """Outside the strict local input policy; no SDK code is inferred."""

class ObservedInputSizeRejected(InputPolicyError):
    """Only measured dwSize67/capacity67 profiles correspond to SDK17."""
    observed_SDK_error=17

class PhysicalWriteBlocked(PermissionError):
    """The private write argument was not given: nothing was inspected or sent."""

class WriteRefused(ValueError):
    """Refused before the SET was sent: the camera configuration is unchanged by us."""
    sent=False

class WriteUncertain(RuntimeError):
    """The SET may have reached the camera; reread before any new attempt."""
    sent=True
    def __init__(self,message,outcome):super().__init__(message);self.outcome=outcome

class WriteNotVerified(RuntimeError):
    """Positive ACK, but the reread differs; `outcome['restore']` reports the single restore."""
    sent=True
    def __init__(self,message,outcome):super().__init__(message);self.outcome=outcome

def encode_payload(raw,*,capacity=SIZE):
    """Normalize only measured SDK68 input to the observed wire68 profile.

    SDK accepted BYTE255 and ignored reserved input bytes; no hardware range or
    effect is inferred. Exact68-byte input/capacity and channel1..64 are private
    strict policies, not claims about every SDK input mode.
    """
    if type(raw) not in (bytes,bytearray) or len(raw)!=SIZE or type(capacity) is not int:
        raise InputPolicyError('Exact local SDK68 input required.')
    declared=struct.unpack_from('<I',raw)[0]
    if (declared,capacity) in ((67,68),(68,67)):
        raise ObservedInputSizeRejected('Measured size rejection before dispatch.')
    if declared!=SIZE or capacity!=SIZE:
        raise InputPolicyError('Unobserved size profile.')
    return struct.pack('!H',SIZE)+bytes(2)+bytes(raw[4:5])+bytes(63)

def encode_request(header,channel,raw,*,capacity=SIZE):
    """Return bytes only; header bytes 8:12 and 16:30 are kept from the caller."""
    if type(header) is not bytes or len(header)!=32 or type(channel) is not int or not 1<=channel<=64:
        raise InputPolicyError('Strict synthetic header/channel required.')
    body=encode_payload(raw,capacity=capacity)
    result=bytearray(header)
    struct.pack_into('!II',result,0,104,FAMILY)
    struct.pack_into('!I',result,12,WIRE_SET)
    struct.pack_into('!H',result,30,channel)
    return bytes(result)+struct.pack('!I',channel)+body

def revision(wire):
    """Revision of an exact GET wire blob, the same digest Settings.revision uses."""
    return hashlib.sha256(wire).hexdigest()

# ---------------------------------------------------------------- transaction
def _check_channel(device,channel):
    if type(channel) is not int or not 1<=channel<=64:
        raise WriteRefused('Canale non valido: nessuna modifica inviata.')
    first=getattr(device,'first',None);count=getattr(device,'count',None)
    if type(first) is int and type(count) is int and not first<=channel<first+count:
        raise WriteRefused('Obiettivo non disponibile: nessuna modifica inviata.')

def _get(device,command,channel,size):
    """One authenticated GET on its own connection; strict status/returned/size."""
    packet=device.command(command,struct.pack('!I',channel))
    packet=packet[:4]+struct.pack('!I',FAMILY)+packet[8:]
    with device.wire() as wire:
        wire.send(packet);_,status,returned,data=wire.frame()
    if status!=1 or returned!=0 or type(data) is not bytes or len(data)!=size:
        raise LookupError('GET not confirmed')
    return data

def _receive(wire,timeout):
    """Collect one reply frame and label its completion: frame/eof/timeout/error.

    Uses the connected socket directly so truncated bytes are kept for the
    measured-shape normalizer instead of being discarded by Wire.read errors.
    """
    sock=wire.sock;end=min(time.monotonic()+timeout,getattr(wire,'deadline',float('inf')))
    data=bytearray();need=16
    while True:
        if len(data)>=16:
            size=struct.unpack_from('!I',data)[0]
            if not 16<=size<=MAX_REPLY:return bytes(data),'frame'
            need=size
        if len(data)>=need:return bytes(data[:need]),'frame'
        stop=getattr(wire,'stop',None)
        if stop is not None and stop.is_set():return bytes(data),'cancelled'
        remaining=end-time.monotonic()
        if remaining<=0:return bytes(data),'timeout'
        try:
            sock.settimeout(min(.25,remaining));chunk=sock.recv(need-len(data))
        except socket.timeout:continue
        except OSError:return bytes(data),'error'
        if not chunk:return bytes(data),'eof'
        data.extend(chunk)

def _send_once(device,packet,normalize,timeout):
    """Send exactly once. Returns (attempted, ack summary); never loops or resends."""
    from localcamhub_app.cameras.hikvision import camera_native as native
    attempted=False;frame=b'';completion='error'
    try:
        with device.wire() as wire:
            attempted=True;wire.send(packet)
            frame,completion=_receive(wire,timeout)
    except (native.NativeError,OSError):
        if not attempted:return False,{'completion':'not_connected','received_bytes':0,'positive_ACK':False}
        completion='error'
    summary={'completion':completion,'received_bytes':len(frame),'positive_ACK':False,'measured_shape':False}
    try:result=normalize(frame,completion)
    except ValueError:return True,summary
    summary.update(measured_shape=True,positive_ACK=bool(result.get('positive_ACK',result.get('positive_ACK_observed'))),
        observed_SDK_bool=result['observed_SDK_bool'],observed_SDK_error_if_false=result['observed_SDK_error_if_false'])
    return True,summary

def guarded_write(device,spec,channel,wire,expected_revision,changes,*,ack_timeout=DEFAULT_ACK_TIMEOUT,_allow_write=False):
    """GET compare -> one SET -> measured ACK -> reread -> at most one restore."""
    if _allow_write is not True:raise PhysicalWriteBlocked('Physical speaker-group SET is blocked.')
    _check_channel(device,channel)
    if type(wire) is not bytes or type(expected_revision) is not str or revision(wire)!=expected_revision:
        raise WriteRefused('Revisione dei parametri non valida: rileggere prima di salvare.')
    if type(ack_timeout) not in (int,float) or not 0<ack_timeout<=MAX_ACK_TIMEOUT:
        raise WriteRefused('Attesa della conferma non valida: nessuna modifica inviata.')
    spec.check_original(wire)
    before=spec.values(wire);target=spec.target(before,changes)
    outcome={'group':'speaker','profile':spec.name,'channel':channel,'before':before,'requested':target,
        'sent':False,'verified':False,'restore':None,'configuration_reread_matches':False,
        'acoustic_or_capture_effect_verified':False}
    if target==before:
        outcome.update(verified=True,configuration_reread_matches=True,reason='no_change',new_revision=expected_revision)
        return outcome
    try:
        header=device.command(spec.wire_set)[:32]
        request=spec.encode(header,channel,target);restore_request=spec.encode(header,channel,before)
    except InputPolicyError as error:raise WriteRefused('Valori fuori dal profilo misurato: nessuna modifica inviata.') from error
    except Exception as error:raise WriteRefused('Sessione nativa non disponibile: nessuna modifica inviata.') from error
    try:actual=_get(device,spec.wire_get,channel,spec.size)
    except Exception as error:raise WriteRefused('Lettura di controllo non riuscita: nessuna modifica inviata.') from error
    if actual!=wire:raise WriteRefused('Impostazioni cambiate da un altro accesso. Rileggere prima di salvare.')
    attempted,ack=_send_once(device,request,spec.normalize,ack_timeout)
    outcome['ack']=ack
    if not attempted:raise WriteRefused('Collegamento non disponibile: nessuna modifica inviata.')
    outcome['sent']=True
    if not ack['positive_ACK']:
        raise WriteUncertain('Salvataggio inviato senza conferma riconosciuta: rileggere i valori prima di riprovare.',outcome)
    try:after=_get(device,spec.wire_get,channel,spec.size)
    except Exception:
        outcome['reread']='failed'
        raise WriteUncertain('Salvataggio confermato ma rilettura non riuscita: rileggere i valori prima di riprovare.',outcome) from None
    outcome['reread']='ok';outcome['reread_values']=spec.values(after);ok,details=spec.compare(wire,target,after);outcome['comparison']=details
    if ok:
        outcome.update(verified=True,configuration_reread_matches=True,new_revision=revision(after))
        return outcome
    restore={'attempted':True,'sent':False,'ack':None,'reread':None,'fields_restored':False,'exact_bytes_restored':False}
    outcome['restore']=restore
    attempted,ack=_send_once(device,restore_request,spec.normalize,ack_timeout)
    restore['sent']=attempted;restore['ack']=ack
    if attempted and ack['positive_ACK']:
        try:final=_get(device,spec.wire_get,channel,spec.size)
        except Exception:restore['reread']='failed'
        else:
            restore['reread']='ok';restore['reread_values']=spec.values(final)
            restore['fields_restored']=spec.values(final)==before;restore['exact_bytes_restored']=final==wire
    message=('Valori riletti diversi da quelli richiesti: valori originali ripristinati e verificati.' if restore['exact_bytes_restored']
        else 'Valori riletti diversi da quelli richiesti e ripristino non verificato: rileggere i valori prima di riprovare.')
    raise WriteNotVerified(message,outcome)

# ---------------------------------------------------------------- speaker volume
class _SpeakerVolume:
    name='speaker_volume_SET3238';wire_get=WIRE_GET;wire_set=WIRE_SET;size=SIZE
    @staticmethod
    def check_original(wire):
        if len(wire)!=SIZE or struct.unpack_from('!H',wire)[0]!=SIZE:
            raise WriteRefused('Versione dei parametri non compatibile: nessuna modifica inviata.')
        # Measured zero on C6N/H8c/C90; the SDK serializer zeroes them, so a
        # nonzero original could not be restored exactly. Refuse instead.
        if any(wire[5:]):raise WriteRefused('Byte riservati non nulli: profilo non misurato, nessuna modifica inviata.')
    @staticmethod
    def values(wire):return {'volume':wire[4]}
    @staticmethod
    def target(before,changes):
        if type(changes) is not dict or not changes or set(changes)-{'volume'}:
            raise WriteRefused('Modifica non supportata: nessuna modifica inviata.')
        value=changes['volume']
        # An unchanged original code (even >100) is kept; a new one must be documented.
        if type(value) is not int or value!=before['volume'] and not 0<=value<=100:
            raise WriteRefused('Volume fuori dall\'intervallo 0..100: nessuna modifica inviata.')
        return {'volume':value}
    @staticmethod
    def encode(header,channel,values):
        return encode_request(header,channel,struct.pack('<I',SIZE)+bytes([values['volume']])+bytes(63))
    @staticmethod
    def normalize(frame,completion):
        from localcamhub_app.cameras.hikvision.camera_native_audioout_volume_contract import normalize_completion
        return normalize_completion(frame,completion)
    @staticmethod
    def compare(original,target,after):
        details={'size_word_ok':len(after)==SIZE and struct.unpack_from('!H',after)[0]==SIZE,
            'fields_match':len(after)==SIZE and after[4]==target['volume'],
            'reserved_unchanged':after[5:]==original[5:],
            'opaque_header_unchanged':after[2:4]==original[2:4]}
        return details['size_word_ok'] and details['fields_match'] and details['reserved_unchanged'],details

SPEAKER_VOLUME=_SpeakerVolume()

def read_revision(device,channel):
    """GET3237 wire blob and revision for callers without the Settings cache."""
    _check_channel(device,channel)
    wire=_get(device,WIRE_GET,channel,SIZE)
    return {'channel':channel,'wire':wire,'revision':revision(wire),'values':SPEAKER_VOLUME.values(wire)}

def apply(*args,_allow_write=False,**kwargs):
    """Private guarded speaker-volume write.

    apply(device, channel, wire, revision, {'volume': 0..100}, *, ack_timeout=8.0,
          _allow_write=True) -> outcome dict

    Raises PhysicalWriteBlocked (nothing inspected) unless `_allow_write is True`,
    WriteRefused (nothing sent), WriteUncertain (sent, unknown result: reread
    first) or WriteNotVerified (positive ACK, reread mismatch, one restore tried).
    """
    if _allow_write is not True:raise PhysicalWriteBlocked('Physical speaker SET is blocked.')
    return _apply(*args,**kwargs)

def _apply(device,channel,wire,expected_revision,changes,*,ack_timeout=DEFAULT_ACK_TIMEOUT):
    return guarded_write(device,SPEAKER_VOLUME,channel,wire,expected_revision,changes,ack_timeout=ack_timeout,_allow_write=True)
