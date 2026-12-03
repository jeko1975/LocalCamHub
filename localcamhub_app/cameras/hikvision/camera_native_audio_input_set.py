# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""SET3202 request encoder and the guarded private audio-input write.

Pinned SDK loopback evidence supports this small serialization subset only.
Unknown BYTE codes are preserved by the encoder; the guarded write only accepts
documented codes for values that change. `apply` sends nothing unless the
private argument `_allow_write=True` is given; no route or worker selects it.
"""
import struct
from localcamhub_app.cameras.hikvision.camera_native_audioout_volume_set import (PhysicalWriteBlocked,WriteRefused,WriteUncertain,
    WriteNotVerified,DEFAULT_ACK_TIMEOUT,InputPolicyError,guarded_write,revision,_check_channel,_get)

SDK_SET = 3202
WIRE_SET = 0x113202
WIRE_GET = 0x113201
REQUEST_FAMILY = 0x63000002
SIZE = 8
FIELDS = ('input_type','volume','noise_filter')

class AudioInputSetError(InputPolicyError):
    """Outside the observed strict offline serialization subset."""

def encode_payload(raw):
    """Copy three BYTE codes and zero five reserved bytes, as observed in SDK.

    Exact eight-byte input is a stricter local policy than the SDK's ignored
    capacity argument in the tested7/9 cases. No values are clamped or inferred.
    """
    if not isinstance(raw, (bytes, bytearray)) or len(raw) != SIZE:
        raise AudioInputSetError('Unverified audio-input SET input size.')
    return bytes(raw[:3]) + bytes(5)

def encode_request(header, channel, raw):
    """Return bytes only, using caller-supplied 32-byte header.

    Preserve header bytes8:12 and16:30; establish only length/family/command,
    header channel and body facts observed against the pinned synthetic peer.
    """
    if type(channel) is not int or not 1 <= channel <= 64:
        raise AudioInputSetError('Invalid offline audio-input video channel.')
    if not isinstance(header, bytes) or len(header) != 32:
        raise AudioInputSetError('Expected synthetic32-byte header.')
    data = encode_payload(raw)
    packet = bytearray(header)
    struct.pack_into('!II', packet, 0, 44, REQUEST_FAMILY)
    struct.pack_into('!I', packet, 12, WIRE_SET)
    struct.pack_into('!H', packet, 30, channel)
    return bytes(packet) + struct.pack('!I', channel) + data

class _AudioInput:
    name='audio_input_SET3202';wire_get=WIRE_GET;wire_set=WIRE_SET;size=SIZE
    @staticmethod
    def check_original(wire):
        if len(wire)!=SIZE:raise WriteRefused('Versione dei parametri non compatibile: nessuna modifica inviata.')
        # The SDK serializer zeroes these bytes: a nonzero original could not be
        # restored exactly, so it is an unmeasured profile for writing.
        if any(wire[3:]):raise WriteRefused('Byte riservati non nulli: profilo non misurato, nessuna modifica inviata.')
    @staticmethod
    def values(wire):return dict(zip(FIELDS,wire[:3]))
    @staticmethod
    def target(before,changes):
        if type(changes) is not dict or not changes or set(changes)-set(FIELDS):
            raise WriteRefused('Modifica non supportata: nessuna modifica inviata.')
        result=dict(before)
        allowed={'input_type':range(2),'volume':range(101),'noise_filter':range(2)}
        for key,value in changes.items():
            # Unchanged (possibly undocumented) codes are preserved, new ones must be documented.
            if type(value) is not int or value!=before[key] and value not in allowed[key]:
                raise WriteRefused('Valore audio in ingresso non supportato: nessuna modifica inviata.')
            result[key]=value
        return result
    @staticmethod
    def encode(header,channel,values):
        return encode_request(header,channel,bytes(values[key] for key in FIELDS)+bytes(5))
    @staticmethod
    def normalize(frame,completion):
        from localcamhub_app.cameras.hikvision.camera_native_audio_input_contract import normalize_completion
        return normalize_completion(frame,completion)
    @staticmethod
    def compare(original,target,after):
        details={'size_ok':len(after)==SIZE,
            'fields_match':len(after)==SIZE and dict(zip(FIELDS,after[:3]))==target,
            'reserved_unchanged':after[3:]==original[3:]}
        return details['size_ok'] and details['fields_match'] and details['reserved_unchanged'],details

AUDIO_INPUT=_AudioInput()

def read_revision(device, channel):
    """GET3201 wire blob and revision (audio input is not in the Settings cache)."""
    _check_channel(device,channel)
    wire=_get(device,WIRE_GET,channel,SIZE)
    return {'channel':channel,'wire':wire,'revision':revision(wire),'values':AUDIO_INPUT.values(wire)}

def apply(*args, _allow_write=False, **kwargs):
    """Private guarded audio-input write.

    apply(device, channel, wire, revision, {'input_type': 0|1, 'volume': 0..100,
          'noise_filter': 0|1}, *, ack_timeout=8.0, _allow_write=True) -> outcome

    Without `_allow_write is True` it raises PhysicalWriteBlocked before
    inspecting any argument. Errors as in camera_native_audioout_volume_set.
    """
    if _allow_write is not True:raise PhysicalWriteBlocked('Physical audio-input SET is blocked.')
    return _apply(*args, **kwargs)

def _apply(device, channel, wire, expected_revision, changes, *, ack_timeout=DEFAULT_ACK_TIMEOUT):
    return guarded_write(device,AUDIO_INPUT,channel,wire,expected_revision,changes,ack_timeout=ack_timeout,_allow_write=True)
