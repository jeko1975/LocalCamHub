# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""PTZ identifiers whose structure is not public: SDK views and requests measured black-box.

Never selected by production. Every map in camera_native_ptz_layouts was produced by
tools/ptz_sdk_capture_extended.py from the ORIGINAL HCNetSDK V6.1.9.4 talking to a
loopback fake peer with synthetic data only (test_ptz_sdk_extended_fixtures.json):

* request: wire command, family word, channel at header bytes 30:32, tail (BE32 channel,
  nothing, or for GetDeviceConfig/SetDeviceConfig the count and condition structure),
  compared on tail, size, command word, family and bytes 30:32;
* GET: the output-buffer size the SDK requires, the one reply shape it accepts, and which
  reply byte or bit lands in each byte of the structure it returns (learned on random
  bodies, checked on fresh random, all-0xFF and all-zero bodies);
* SET: which structure byte or bit lands in each request byte, checked the same way.

The structures are returned as SDK ABI bytes (``abi``): field names are not public, so
no meaning is attached to the bytes (camera_native_ptz_struct keeps the documented ones).
Measured quirks are reproduced, not corrected (e.g. NET_DVR_GET_DECODERCFG copies the
cruise/track bitmaps as raw bytes, the _V40 view expands only 16 bits of each bitmap).
Camera replies were NOT observed for any of these identifiers: another reply shape is
refused, nothing is retried after a send. Writes need ``_allow_write=True`` (and
``_allow_motion=True`` where the identifier can move the head), checked first.
"""
import hashlib
import math
import struct
from localcamhub_app.cameras.hikvision import camera_native as native
from localcamhub_app.cameras.hikvision import camera_native_ptz as ptz
from localcamhub_app.cameras.hikvision import camera_native_ptz_config as config
from localcamhub_app.cameras.hikvision.camera_native_ptz_config import PtzWriteBlocked, PtzWriteOutcome, WireNotMeasured
from localcamhub_app.cameras.sd_recordings import RecordingError

try:
    from localcamhub_app.cameras.hikvision.camera_native_ptz_layouts import GETS, SETS
except ImportError:  # pragma: no cover - only before the first capture
    GETS, SETS = {}, {}

DEVICE_ITEM_OK = 1


def _f32(value):
    return struct.unpack('<f', struct.pack('<f', value))[0]


def thousandths(value):
    """NET_DVR_SET_PTZ_POINT float -> BE16, as the SDK converts it (single precision).

    Measured on every float32 n/1000 (n = 0..65535) and 20 000 random values in 0..65.535:
    below 6.5536 the value is rounded to the nearest thousandth via tenths of a
    thousandth, above it is truncated. The product of two float32 values is exact in a
    double, so rounding it to float32 reproduces the single-precision multiply.
    """
    single = _f32(value)
    tenth = int(_f32(single * 10000.0))
    if tenth <= 0xFFFF:
        return ((tenth + 5) // 10) & 0xFFFF
    return int(_f32(single * 1000.0)) & 0xFFFF


def _pack_byte(source, origin):
    value = 0
    for bit in range(8):
        value |= (source[origin + bit] << bit) & 0xFF
    return value


def apply(segments, source, size):
    """Rebuild bytes from measured segments (start, length, kind, origin, step).

    'c' constant byte ``origin``; 'w' copies source[origin + step*k]; 'bits' writes bit
    ``origin + k`` of the source (LSB first) as a 0/1 byte; 'pack' ORs
    (source[origin + 8k + b] << b) & 0xFF for b = 0..7 (the SDK does not mask the
    values to one bit); 'f1000' BE16 -> float32 value/1000; 'i1000' float32 -> BE16
    (``thousandths``).
    """
    out = bytearray(size)
    for start, length, kind, origin, step in segments:
        if kind == 'c':
            out[start:start + length] = bytes((origin,)) * length
        elif kind == 'w':
            out[start:start + length] = bytes(source[origin + step * k] for k in range(length))
        elif kind == 'bits':
            for k in range(length):
                index = origin + k
                out[start + k] = (source[index // 8] >> (index % 8)) & 1
        elif kind == 'pack':
            for k in range(length):
                out[start + k] = _pack_byte(source, origin + 8 * k)
        elif kind == 'f1000':
            for k in range(length):
                struct.pack_into('<f', out, start + 4 * k, struct.unpack_from('!H', source, origin + 2 * k)[0] / 1000)
        elif kind == 'i1000':
            for k in range(length):
                struct.pack_into('!H', out, start + 2 * k, thousandths(struct.unpack_from('<f', source, origin + 4 * k)[0]))
        else:
            raise ValueError('Segmento non misurato.')
    return bytes(out)


def names():
    return sorted(set(GETS) | set(SETS))


def get_spec(name):
    spec = GETS.get(name) if type(name) is str else None
    if spec is None:
        raise WireNotMeasured('Forma wire di %s non misurata con l\'SDK originale: nessun invio.' % name)
    return spec


def set_spec(name):
    spec = SETS.get(name) if type(name) is str else None
    if spec is None:
        raise WireNotMeasured('Forma wire di %s non misurata con l\'SDK originale: nessun invio.' % name)
    return spec


def condition(size, channel):
    """Condition structure the SDK accepted: the channel (4 bytes) or dwSize + channel + zeros."""
    if size == 4:
        return struct.pack('<I', channel)
    return struct.pack('<II', size, channel).ljust(size, b'\0')


def _header(form, size):
    return {'dword': struct.pack('!I', size), 'word': struct.pack('!HH', size, 0), 'none': b''}[form]


def _no_channel(spec, transmitted, channel):
    if not transmitted and not spec['request']['ch30'] and channel != 1:
        # The SDK does not transmit lChannel for this identifier: refuse instead of
        # silently addressing something else.
        raise ValueError('Il comando misurato non trasmette il canale: usare il canale 1.')


def get_tail(spec, channel):
    ptz.channel_number(channel)
    _no_channel(spec, spec['call'] != 'dvr' or spec['tail'] == 'channel', channel)
    if spec['call'] == 'dvr':
        return struct.pack('!I', channel) if spec['tail'] == 'channel' else b''
    return apply(spec['condition_map'], condition(spec['call'][1], channel), spec['tail_size'])


def _request(device, spec, channel, tail):
    request = spec['request']
    if request['ch30']:
        return config.request(device, request['command'], tail, channel)
    if request['family'] != 0x63000000:
        raise WireNotMeasured('Famiglia di richiesta non misurata.')
    return config.request(device, request['command'], tail)


def get_packet(device, name, channel=1):
    spec = get_spec(name)
    return _request(device, spec, channel, get_tail(spec, channel))


def payload(spec, data):
    """Wire reply body -> (structure payload, item status or None); unmeasured shapes fail."""
    reply = spec['reply']
    if not isinstance(data, (bytes, bytearray)):
        raise RecordingError('Risposta PTZ non riconosciuta: nessun valore letto.')
    data = bytes(data)
    if reply[0] == 'dvr':
        _, form, size = reply; head = _header(form, size)
        if len(data) != size or data[:len(head)] != head:
            raise RecordingError('Risposta PTZ non riconosciuta: nessun valore letto.')
        return data[len(head):], None
    size = reply[1]
    if len(data) != size + 4 or struct.unpack_from('!I', data)[0] != size:
        raise RecordingError('Risposta PTZ non riconosciuta: nessun valore letto.')
    return data[4:size], struct.unpack_from('!I', data, size)[0]


def view(name, data):
    """SDK structure bytes for one wire reply body of ``name`` (as GetDVRConfig/GetDeviceConfig fill it)."""
    spec = get_spec(name); body, status = payload(spec, data)
    return apply(spec['view'], body, spec['abi_size']), status


def read(device, name, channel=1):
    """One GET; returns SDK ABI bytes, the item status (GetDeviceConfig), wire bytes and revision."""
    spec = get_spec(name); packet = get_packet(device, name, channel)
    with device.wire() as wire:
        wire.send(packet); _, status, returned, data = wire.frame()
    config.check_reply(status, returned, data, len(data) if data else -1)
    abi, item_status = view(name, data)
    return {'name': name, 'sdk_id': spec['sdk'], 'channel': channel, 'abi': abi, 'item_status': item_status,
            '_wire': bytes(data), 'revision': hashlib.sha256(data).hexdigest()}


def set_body(name, channel, abi):
    """Request tail of one SET as the SDK serializes ``abi`` (channel prefix included)."""
    spec = set_spec(name); ptz.channel_number(channel)
    _no_channel(spec, spec['call'] != 'dvr' or spec['channel_prefix'], channel)
    if type(abi) is not bytes or len(abi) != spec['abi_size']:
        raise ValueError('Struttura SDK di dimensione non valida.')
    floats = any(s[2] == 'i1000' for s in spec['serialize'])
    if not floats and struct.unpack_from('<I', abi)[0] != spec['abi_size']:
        # The SDK refuses any other dwSize before sending (error 17, or 6 for PTZ_CTRL_INFO).
        raise ValueError('dwSize della struttura non valido.')
    if floats:
        for k in range(spec['abi_size'] // 4):
            value = struct.unpack_from('<f', abi, 4 * k)[0]
            if not math.isfinite(value) or not 0 <= value <= 65.535:
                # The SDK forwards these unchecked (wrapped or zero); refused locally.
                raise ValueError('Coordinata fuori da 0..65,535.')
    source = (condition(spec['call'][1], channel) if spec['call'] != 'dvr' else b'') + abi
    body = apply(spec['serialize'], source, spec['body_size'])
    return (struct.pack('!I', channel) if spec['channel_prefix'] else b'') + body


def set_packet(device, name, channel, abi):
    spec = set_spec(name)
    return _request(device, spec, channel, set_body(name, channel, abi))


def write(device, name, channel, revision, abi, *, _allow_write=False, _allow_motion=False):
    """Guarded SET: fresh GET equal to ``revision``, one send never retried, re-read.

    ``verified`` is True only when the re-read structure equals the one that was sent
    (the SDK view of the stored body equals the SDK view of the sent body).
    """
    if _allow_write is not True:
        raise PtzWriteBlocked('Scrittura PTZ nativa non abilitata.')
    spec = set_spec(name); command = config.command(name)
    if command.guard == 'motion' and _allow_motion is not True:
        raise PtzWriteBlocked('Scrittura PTZ che puo\' muovere la telecamera non abilitata.')
    getter = config.getter(name); get_spec(getter)
    if type(revision) is not str:
        raise ValueError('Revisione non valida.')
    packet = set_packet(device, name, channel, abi)
    expected = sent_view(name, channel, abi)
    try:
        current = read(device, getter, channel)
    except (RecordingError, native.NativeError, OSError):
        raise RecordingError('Rilettura prima del salvataggio non riuscita: nessuna modifica inviata.') from None
    if current['revision'] != revision:
        raise RecordingError('Impostazioni PTZ cambiate: rileggere prima di salvare.')
    outcome = {'name': name, 'sdk_id': spec['sdk'], 'channel': channel, 'sent': False, 'ack': None, 'verified': False,
               'revision_before': revision, 'revision_after': None}
    if expected is not None and current['abi'] == expected:
        outcome.update(verified=True, revision_after=revision)
        return outcome
    state = config._send_once(device, packet)
    outcome['ack'] = state; outcome['sent'] = state != 'not_sent'
    if state == 'not_sent':
        raise RecordingError('Collegamento non disponibile: nessuna modifica inviata.')
    if state != 'accepted':
        raise PtzWriteOutcome('Esito del salvataggio PTZ non confermato: rileggere prima di riprovare.', outcome)
    try:
        after = read(device, getter, channel)
    except (RecordingError, native.NativeError, OSError):
        raise PtzWriteOutcome('Salvataggio confermato ma rilettura non riuscita: rileggere prima di riprovare.', outcome) from None
    outcome['revision_after'] = after['revision']
    if expected is None or after['abi'] != expected:
        raise PtzWriteOutcome('La telecamera non ha applicato i valori PTZ richiesti: rileggere prima di riprovare.', outcome)
    outcome['verified'] = True
    return outcome


def sent_view(name, channel, abi):
    """SDK view of the GET reply a camera storing this SET body would send, or None when
    the GET reply layout is not the SET body layout (then nothing can be verified)."""
    spec = set_spec(name); get = get_spec(config.getter(name))
    tail = set_body(name, channel, abi)[4 if spec['channel_prefix'] else 0:]
    reply = get['reply']
    if spec['call'] != 'dvr':
        start = spec.get('struct_offset')
        if start is None or reply[0] != 'item':
            return None
        body = tail[start:start + reply[1]]
        if len(body) != reply[1]:
            return None
        body = struct.pack('!I', reply[1]) + body[4:]  # SET: BE16 size word, GET item: BE32 (measured)
        return view(config.getter(name), body + struct.pack('!I', DEVICE_ITEM_OK))[0]
    if reply[0] != 'dvr' or len(tail) != reply[2]:
        return None
    if reply[1] != 'none':
        # Measured: some SETs carry a BE16 size word where the GET reply has a BE32 one
        # (PTZOSDCFG, POWEROFFMEMCFG, PTZLOCKCFG); the structure bytes follow both.
        tail = _header(reply[1], reply[2]) + tail[4:]
    try:
        return view(config.getter(name), tail)[0]
    except RecordingError:
        return None
