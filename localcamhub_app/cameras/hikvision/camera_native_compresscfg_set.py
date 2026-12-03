# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""SDK1041 compression SET: measured encoder plus a private guarded native apply.

The encoder reproduces the pinned-SDK request bytes for the frozen synthetic
fixtures. `apply` is reachable only with the private Python argument
`_allow_write=True`; no HTTP route or worker request can supply it. It never
loads the vendor SDK and never retries a SET that may have reached the camera.
"""
from contextlib import ExitStack
import hashlib
import socket
import struct
import time
from localcamhub_app.cameras.sd_recordings import RecordingError

SIZE=116
SDK_SET=1041
WIRE_SET=0x110041
WIRE_GET=0x110040
FAMILY=0x63000002
BASES=(4,32,60,88)
# Only role/input pairs actually emitted by the pinned SDK matrix. Event 1->3 and
# 126->126 were measured on 2026-11-27: the original SDK serialized a real C90
# configuration (GET event wire 0, SDK view 1) through a loopback relay that
# forwarded only login/logout/GET1040 and held back every SET (none reached it).
STREAM_MAPS=({0:1,1:3,254:254},{0:1,1:3,255:3},
             {0:1,1:3,126:126,128:129,129:131,254:254},{0:1,1:3,254:254})
ROLES=('normal_recording','reserved_record','event_recording','network_transfer')
# Named extents of one 28-byte record of the SDK ABI; byte15 is reserved.
RECORD_FIELDS=(('stream_type',0,1),('resolution',1,1),('bitrate_type',2,1),('picture_quality',3,1),
    ('video_bitrate',4,4),('video_frame_rate',8,4),('iframe_interval',12,2),('bp_frame_interval',14,1),
    ('video_encoding',16,1),('audio_encoding',17,1),('video_complexity',18,1),('svc',19,1),
    ('format',20,1),('audio_bitrate',21,1),('stream_smooth',22,1),('audio_sampling_rate',23,1),
    ('smart_codec',24,1),('depth_map',25,1),('average_video_bitrate',26,2))
# The reserved second record, reserved bytes and the size DWORD are never edited.
WRITABLE_RECORDS=(0,2,3)
EXTENTS=tuple((ROLES[index]+'.'+name,base+offset,size) for index,base in enumerate(BASES)
              for name,offset,size in RECORD_FIELDS)
WRITABLE=frozenset(BASES[index]+offset+step for index in WRITABLE_RECORDS
    for name,offset,size in RECORD_FIELDS for step in range(size))
# Measured positive completions are 16/17 bytes; a 24-byte header was observed truncated.
ACK_LIMIT=64

class InputPolicyError(ValueError):pass
class ObservedInputSizeRejected(InputPolicyError):
    observed_SDK_error=17
class PhysicalWriteBlocked(PermissionError):pass

class CompressionWriteError(RecordingError):
    """User-facing failure with a bounded outcome; `outcome['sent']` is explicit."""
    def __init__(self,message,outcome):
        super().__init__(message);self.outcome=outcome
class RevisionChanged(CompressionWriteError):pass
class WriteRejected(CompressionWriteError):pass
class WriteUncertain(CompressionWriteError):pass
class WriteNotVerified(CompressionWriteError):pass
class RestoreFailed(WriteNotVerified):pass

def encode_payload(raw,capacity=SIZE):
    """Encode measured SDK-host ABI fields, never invert a normalized GET.

    capacity115 was accepted with an allocated116-byte buffer. Only declared115
    with capacity116 is an observed SDK17. Other unknown profiles are local
    policy failures without SDK error claims. Reserved bytes are preserved.
    """
    if type(raw) is not bytes or len(raw)!=SIZE or type(capacity) is not int:
        raise InputPolicyError('Exact synthetic SDK116-byte input required.')
    declared=struct.unpack_from('<I',raw)[0]
    if (declared,capacity)==(115,116):
        raise ObservedInputSizeRejected('Observed SDK input size rejection.')
    if declared!=SIZE or capacity not in (115,116):
        raise InputPolicyError('Unobserved SDK input size profile.')
    out=bytearray(raw);struct.pack_into('!I',out,0,SIZE)
    for base,mapping in zip(BASES,STREAM_MAPS):
        if raw[base] not in mapping:raise InputPolicyError('Unobserved role stream-type.')
        out[base]=mapping[raw[base]]
        for offset,fmt in ((4,'I'),(8,'I'),(12,'H'),(26,'H')):
            struct.pack_into('!'+fmt,out,base+offset,struct.unpack_from('<'+fmt,raw,base+offset)[0])
    return bytes(out)

def encode_request(header,channel,raw,capacity=SIZE):
    if type(header) is not bytes or len(header)!=32 or type(channel) is not int or not 1<=channel<=64:
        raise InputPolicyError('Unverified synthetic header/channel.')
    body=encode_payload(raw,capacity);packet=bytearray(header)
    struct.pack_into('!II',packet,0,152,FAMILY);struct.pack_into('!I',packet,12,WIRE_SET)
    struct.pack_into('!H',packet,30,channel)
    return bytes(packet)+struct.pack('!I',channel)+body

def wire_revision(wire):
    return hashlib.sha256(wire).hexdigest()

def sdk_view(wire):
    """SDK GET ABI of a wire GET reply (verified byte-for-byte on C6N/H8c/C90)."""
    from localcamhub_app.cameras.hikvision import camera_native_compresscfg_v30 as v30
    try:return v30.sdk_view(wire)
    except v30.CompressionConfigError as error:raise InputPolicyError(str(error)) from None

def changed_extents(before,after):
    return [name for name,offset,size in EXTENTS if before[offset:offset+size]!=after[offset:offset+size]]

def prepare(original,changes,caps):
    """Apply UI field changes (camera_control.schema keys) to the SDK ABI.

    `caps` is the AudioVideoCompressInfo tree read separately; it is input only.
    The same option/range checks and resolution/fps/bitrate constraints used by
    camera_control.save_group are enforced before anything reaches the network.
    """
    from localcamhub_app.cameras import camera_control as control
    before=sdk_view(original)
    fields,constraints=control.schema('encoding',before,caps)
    if not fields:raise InputPolicyError('Nessun parametro di codifica esposto dalla telecamera.')
    if not isinstance(changes,dict) or not 1<=len(changes)<=64:raise InputPolicyError('Nessuna modifica valida.')
    index={field['key']:field for field in fields};raw=bytearray(before)
    for name,value in changes.items():
        if name not in index:raise InputPolicyError('Parametro non supportato.')
        try:
            if value!=index[name]['value']:control.encode(raw,index[name],value)
        except ValueError as error:raise InputPolicyError(str(error)) from None
    for prefix,entries in constraints.items():
        chosen={f['key']:control.decode(raw,f) for f in fields if f['key'].startswith(prefix+'_')}
        if chosen=={key:index[key]['value'] for key in chosen}:continue
        limit=entries.get(str(chosen.get(prefix+'_resolution')))
        if (not limit or chosen.get(prefix+'_fps') not in limit['fps']
                or not limit['min']<=chosen.get(prefix+'_bitrate',-1)<=limit['max']):
            raise InputPolicyError('Fotogrammi o bitrate non compatibili con la risoluzione scelta.')
    expected={name:(index[name],value) for name,value in changes.items()}
    return bytes(raw),expected

def _get(device,channel):
    from localcamhub_app.cameras.hikvision import camera_native_settings as settings
    return settings.Settings(device).read(WIRE_GET,struct.pack('!I',channel))

def _receive(wire):
    """Collect one bounded reply; report how reception ended, never guess."""
    from localcamhub_app.cameras.hikvision import camera_native as native
    data=bytearray()
    while True:
        need=16
        if len(data)>=16:
            size=struct.unpack_from('!I',data)[0]
            if not 16<=size<=ACK_LIMIT:return bytes(data[:16]),'frame'
            if len(data)>=size:return bytes(data[:size]),'frame'
            need=size
        try:wire.check()
        except native.NativeError:return bytes(data),'timeout'
        try:chunk=wire.sock.recv(need-len(data))
        except socket.timeout:continue
        except OSError:return bytes(data),'reset'
        if not chunk:return bytes(data),'eof'
        data.extend(chunk);wire.last=time.monotonic()

def _send_once(device,channel,abi,ack_timeout):
    """One SET on one connection. Returns the classified completion."""
    from localcamhub_app.cameras.hikvision import camera_native as native
    from localcamhub_app.cameras.hikvision import camera_native_compresscfg_contract as contract
    try:header=device.command(WIRE_SET)[:32]
    except native.NativeError:return {'sent':False,'state':'no_session'}
    packet=encode_request(header,channel,abi)
    with ExitStack() as stack:
        try:wire=stack.enter_context(device.wire(idle=ack_timeout))
        except native.NativeError:return {'sent':False,'state':'connect_failed'}
        try:wire.send(packet)
        except native.NativeError:return {'sent':True,'state':'uncertain','completion':'send_interrupted'}
        data,completion=_receive(wire)
    shape={'sent':True,'completion':completion,'reply_bytes':len(data)}
    try:outcome=contract.normalize_completion(data,completion)
    except contract.UnobservedCompletion:return {**shape,'state':'uncertain','observed_SDK_error':None}
    if outcome['observed_SDK_bool']:return {**shape,'state':'acknowledged','observed_SDK_error':None}
    if outcome['complete_reply']:return {**shape,'state':'rejected','observed_SDK_error':outcome['observed_SDK_error_if_false']}
    # SDK9 after EOF is an SDK verdict, not proof that the camera ignored the SET.
    return {**shape,'state':'uncertain','observed_SDK_error':outcome['observed_SDK_error_if_false']}

def _restore(device,channel,original,before,ack_timeout):
    """Exactly one restore SET of the original SDK structure, then one GET."""
    from localcamhub_app.cameras.hikvision import camera_native as native
    sent=_send_once(device,channel,before,ack_timeout)
    result={'attempted':True,'set':sent}
    if sent['state']!='acknowledged':
        result['result']='restore_not_sent' if not sent['sent'] else 'restore_'+sent['state'];return result
    try:wire=_get(device,channel)
    except (RecordingError,native.NativeError):result['result']='restore_unverified';return result
    if wire==original:result['result']='restored_exact'
    else:
        try:same=sdk_view(wire)==before
        except InputPolicyError:same=False
        result['result']='restored_sdk_equivalent' if same else 'restore_mismatch'
    result['revision_after']=wire_revision(wire);result['_wire_after']=wire
    return result

def _apply(device,channel,original,changes,*,revision,caps=None,ack_timeout=8.0):
    from localcamhub_app.cameras.hikvision import camera_native as native
    if type(channel) is not int or not 1<=channel<=64:raise InputPolicyError('Canale non valido.')
    if type(original) is not bytes or len(original)!=SIZE:raise InputPolicyError('Revisione dei parametri non valida.')
    if type(ack_timeout) not in (int,float) or not .05<=ack_timeout<=30:raise InputPolicyError('Attesa conferma non valida.')
    outcome={'sent':False,'set_commands_sent':0,'revision_before':wire_revision(original)}
    if type(revision) is not str or revision!=outcome['revision_before']:
        raise RevisionChanged('Impostazioni da rileggere prima del salvataggio.',outcome)
    before=sdk_view(original);expected={}
    if isinstance(changes,dict):after,expected=prepare(original,changes,caps)
    else:after=bytes(changes) if type(changes) is bytearray else changes
    if type(after) is not bytes or len(after)!=SIZE:raise InputPolicyError('Parametri modificati non validi.')
    encode_payload(after)
    # The restore must be expressible with the measured encoder before writing.
    encode_payload(before)
    if any(after[i]!=before[i] for i in range(SIZE) if i not in WRITABLE):
        raise InputPolicyError('Modifica di byte riservati o del record riservato non ammessa.')
    changed=changed_extents(before,after);outcome['changed_fields']=changed
    if not changed:outcome['verified']=True;outcome['message']='Nessuna modifica da inviare.';return outcome
    try:actual=_get(device,channel)
    except (RecordingError,native.NativeError):
        raise CompressionWriteError('Lettura di controllo non riuscita: nessuna modifica inviata.',outcome) from None
    if actual!=original:
        raise RevisionChanged('Impostazioni cambiate da un altro accesso. Rileggere prima di salvare.',outcome)
    sent=_send_once(device,channel,after,ack_timeout)
    outcome.update(sent=sent['sent'],set_commands_sent=int(sent['sent']),set=sent,restore=None)
    if not sent['sent']:raise CompressionWriteError('Collegamento non disponibile: nessuna modifica inviata.',outcome)
    if sent['state']=='rejected':
        raise WriteRejected('La telecamera ha rifiutato il salvataggio. Rileggere i valori prima di riprovare.',outcome)
    if sent['state']!='acknowledged':
        raise WriteUncertain('Salvataggio inviato senza conferma riconosciuta: rileggere i valori prima di riprovare.',outcome)
    try:wire=_get(device,channel)
    except (RecordingError,native.NativeError):
        raise WriteUncertain('Salvataggio confermato ma rilettura non riuscita: rileggere i valori prima di riprovare.',outcome) from None
    try:reread=sdk_view(wire)
    except InputPolicyError:reread=None
    outcome['revision_after']=wire_revision(wire)
    mismatch=list(changed) if reread is None else [name for name,offset,size in EXTENTS
        if name in changed and reread[offset:offset+size]!=after[offset:offset+size]]
    if reread is not None:
        from localcamhub_app.cameras import camera_control as control
        mismatch+=[key for key,(field,value) in expected.items() if control.decode(reread,field)!=value and key not in mismatch]
        outcome['unexpected_changes']=[name for name in changed_extents(before,reread) if name not in changed]
    outcome['mismatch']=mismatch
    if not mismatch:
        outcome.update(verified=True,wire_after=wire,sdk_view_after=reread,message='Impostazioni salvate e verificate.')
        return outcome
    restore=_restore(device,channel,original,before,ack_timeout)
    outcome['set_commands_sent']+=int(restore['set']['sent']);outcome['verified']=False
    outcome['restore']={key:value for key,value in restore.items() if not key.startswith('_')}
    if restore['result'] in ('restored_exact','restored_sdk_equivalent'):
        raise WriteNotVerified('La telecamera non ha applicato i valori richiesti: ripristinati i valori precedenti. Rileggere prima di riprovare.',outcome)
    raise RestoreFailed('Valori non applicati e ripristino non confermato: rileggere subito i valori.',outcome)

def apply(*args,_allow_write=False,**kwargs):
    """Private guarded native SET1041. Blocked unless `_allow_write is True`.

    apply(device, channel, original_wire, changes, *, revision, caps=None,
          ack_timeout=8.0, _allow_write=True)
    `device` is an authenticated camera_native.Session; `original_wire` the
    116-byte GET1040 reply the caller read; `revision` its sha256; `changes`
    either the modified SDK ABI (116 bytes, derived from sdk_view(original))
    or a dict of camera_control.schema encoding keys, with `caps`.
    """
    if _allow_write is not True:raise PhysicalWriteBlocked('Physical compression SET is blocked.')
    return _apply(*args,**kwargs)
