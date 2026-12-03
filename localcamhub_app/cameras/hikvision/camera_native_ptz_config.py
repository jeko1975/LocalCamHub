# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Private PTZ configuration GET/SET (NET_DVR_GET_/SET_ PTZ identifiers); never selected by production.

Wire forms come from the original HCNetSDK V6.1.9.4 on a loopback fake device with
synthetic inputs (tools/ptz_sdk_capture.py -> test_ptz_sdk_fixtures.json, compared by
test_native_ptz_sdk_contract.py). Request tails, sizes, command words and the channel
at header bytes 30:32 match the SDK; the auth word and bytes 24:30 follow the native
login accepted by real cameras. Replies from real cameras were NOT observed for any of
these identifiers except GET_PTZPOS (October 2026): a reply of another size or header
is refused, the SDK error mapping is not imitated.

Profiles (``form`` is the body layout on the wire):
* ``plain``: the structure with WORD/DWORD in network order (PTZPOS, PTZSCOPE);
* ``dword``: BE32 wire size first, then the structure fields; the wire struct may be
  longer than the ABI one (GET/SET_CRUISE: 196 wire bytes, ABI 148, the SDK sends 48
  zero bytes and ignores them on GET);
* ``word``: BE16 wire size + two zero bytes, then the fields (0x113xxx identifiers).

Identifiers in ``REQUEST_ONLY`` have a measured GET request but no codec: ``read``
refuses them. Undocumented structures with a black-box byte map (second capture) are
dispatched to camera_native_ptz_measured; GetSTDConfig identifiers are in
camera_native_ptz_std.

Writes: private ``_allow_write=True`` (checked first) plus ``_allow_motion=True`` for
identifiers that can move the head. A fresh GET must match the caller's revision, one
SET is sent and never retried, only status 1 / fourth word 0 / no data counts as
accepted (the form the SDK accepts), then the value is re-read and compared on the ABI.
No automatic restore: any mismatch or uncertainty asks the caller to re-read.
"""
from collections import namedtuple
import hashlib
import struct
from localcamhub_app.cameras.hikvision import camera_native as native
from localcamhub_app.cameras.hikvision import camera_native_ptz as ptz
from localcamhub_app.cameras.hikvision import camera_native_ptz_struct as layouts
from localcamhub_app.cameras.sd_recordings import RecordingError

Command = namedtuple('Command', 'sdk_id kind layout guard checker')
Profile = namedtuple('Profile', 'number tail ch30 form size')


class WireNotMeasured(RecordingError):
    """No original-SDK capture gives the wire form: nothing was sent."""


class PtzUnsupported(RecordingError):
    """Header-only wire status 13: the original SDK reports error 23 for the same reply
    (physical reads on C6N/H8c/C90, 2026-11-27)."""
    sdk_error = 23


STATUS_UNSUPPORTED = 13


def check_reply(status, returned, data, size):
    if status == STATUS_UNSUPPORTED and returned == 0 and not data:
        raise PtzUnsupported('Comando PTZ non supportato dalla telecamera (errore SDK 23).')
    if status != 1 or returned != 0 or len(data) != size:
        # Unknown reply shapes are not interpreted: no SDK error code is invented.
        raise RecordingError('Risposta PTZ non riconosciuta: nessun valore letto.')


class PtzWriteBlocked(RecordingError):
    """The private write/motion argument is missing: nothing was sent."""


class PtzWriteOutcome(RecordingError):
    """A SET was sent (or maybe sent). ``outcome`` says what is known."""
    def __init__(self, message, outcome):
        super().__init__(message); self.outcome = outcome


def _cmd(sdk_id, kind, layout=None, guard='read', checker=None):
    return Command(sdk_id, kind, layout, guard, checker)


L = layouts
COMMANDS = {
    'NET_DVR_GET_DECODERCFG': _cmd(110, 'get'),
    'NET_DVR_SET_DECODERCFG': _cmd(111, 'set', None, 'write'),
    'NET_DVR_GET_DECODERCFG_V30': _cmd(1042, 'get'),
    'NET_DVR_SET_DECODERCFG_V30': _cmd(1043, 'set', None, 'write'),
    'NET_DVR_GET_DECODERCFG_V40': _cmd(6328, 'get'),
    'NET_DVR_SET_DECODERCFG_V40': _cmd(6329, 'set', None, 'write'),
    'NET_DVR_GET_PRESETCFG': _cmd(3224, 'get'),
    'NET_DVR_GET_LIMITCFG': _cmd(3276, 'get'),
    'NET_DVR_SET_LIMITCFG': _cmd(3277, 'set', None, 'motion'),
    'NET_DVR_GET_PTZLOCKCFG': _cmd(3287, 'get'),
    'NET_DVR_SET_PTZLOCKCFG': _cmd(3288, 'set', None, 'write'),
    'NET_DVR_GET_PTZLOCKINFO': _cmd(3290, 'get'),
    'NET_DVR_GET_PTZTRACKSTATUS': _cmd(6649, 'get'),
    'NET_DVR_SET_PTZPOS': _cmd(292, 'set', L.PTZPOS, 'motion'),
    'NET_DVR_GET_PTZPOS': _cmd(293, 'get', L.PTZPOS),
    'NET_DVR_GET_PTZSCOPE': _cmd(294, 'get', L.PTZSCOPE),
    'NET_DVR_GET_CRUISE': _cmd(1020, 'get', L.CRUISE_PARA),
    'NET_DVR_SET_CRUISE': _cmd(1021, 'set', L.CRUISE_PARA, 'motion', L.check_cruise_para),
    'NET_DVR_SET_ZERO_ZOOM': _cmd(1106, 'set', None, 'motion'),
    'NET_DVR_GET_ZERO_ZOOM': _cmd(1107, 'get'),
    'NET_DVR_SET_PTZ_CTRL_INFO': _cmd(1714, 'set', None, 'write'),
    'NET_DVR_GET_PTZ_CTRL_INFO': _cmd(1715, 'get'),
    'NET_DVR_GET_PTZ_STATUS': _cmd(1716, 'get'),
    'NET_DVR_GET_PTZCRUISECFG': _cmd(3225, 'get'),
    'NET_DVR_GET_PRESET_NUM': _cmd(3226, 'get'),
    'NET_DVR_GET_PTZCRUISE_NUM': _cmd(3227, 'get'),
    'NET_DVR_GET_PTZ_POINT': _cmd(3245, 'get'),
    'NET_DVR_SET_PTZ_POINT': _cmd(3246, 'set', None, 'motion'),
    'NET_DVR_GET_WIPERINFO_CFG': _cmd(3259, 'get'),
    'NET_DVR_SET_WIPERINFO_CFG': _cmd(3260, 'set', None, 'motion'),
    'NET_DVR_GET_PTZOSDCFG': _cmd(3272, 'get'),
    'NET_DVR_SET_PTZOSDCFG': _cmd(3273, 'set', None, 'write'),
    'NET_DVR_GET_POWEROFFMEMCFG': _cmd(3274, 'get'),
    'NET_DVR_SET_POWEROFFMEMCFG': _cmd(3275, 'set', None, 'motion'),
    'NET_DVR_GET_PTZ_PARKACTION_CFG': _cmd(3314, 'get', L.PARKACTION),
    'NET_DVR_SET_PTZ_PARKACTION_CFG': _cmd(3315, 'set', L.PARKACTION, 'motion', L.check_parkaction),
    'NET_DVR_SET_PRESET_NAME': _cmd(3382, 'set', L.PRESET_NAME, 'write', L.check_preset_name),
    'NET_DVR_GET_PRESET_NAME': _cmd(3383, 'get', L.PRESET_NAME),
    'NET_DVR_GET_FOCUSING_POSITION_STATE': _cmd(3413, 'get'),
    'NET_DVR_GET_PTZ_CAPABILITIES': _cmd(3619, 'get'),
    'NET_DVR_GET_POSITION': _cmd(3698, 'get'),
    'NET_DVR_SET_POSITION': _cmd(3699, 'set', None, 'write'),
    'NET_DVR_GET_ZOOMLINKAGE_CAPABILITIES': _cmd(3734, 'get'),
    'NET_DVR_GET_ZOOMLINKAGE': _cmd(3735, 'get'),
    'NET_DVR_SET_ZOOMLINKAGE': _cmd(3736, 'set', None, 'motion'),
    'NET_DVR_GET_PARKLAMP_STATE': _cmd(5057, 'get'),
    'NET_DVR_GET_PTZABSOLUTEEX_CAPABILITIES': _cmd(6695, 'get'),
    'NET_DVR_GET_PTZABSOLUTEEX': _cmd(6696, 'get'),
    'NET_DVR_SET_PTZABSOLUTEEX': _cmd(6697, 'set', None, 'motion'),
    'NET_DVR_GET_CRUISE_CAPABILITIES': _cmd(6698, 'get'),
    'NET_DVR_GET_CRUISE_INFO': _cmd(6699, 'get'),
    'NET_DVR_GET_PTZ_NOTIFICATION': _cmd(8201, 'get'),
    'NET_DVR_SET_PTZ_NOTIFICATION': _cmd(8202, 'set', None, 'write'),
    'NET_DVR_GET_AUDIO_LIMIT_ALARM_CFG': _cmd(11009, 'get'),
    'NET_DVR_SET_AUDIO_LIMIT_ALARM_CFG': _cmd(11010, 'set', None, 'write'),
}

# SDK-measured wire profiles. Do not add an entry without an original-SDK capture.
PROFILES = {
    'NET_DVR_GET_PTZPOS': Profile(ptz.POSITION_GET, 'channel', True, 'plain', 8),
    'NET_DVR_SET_PTZPOS': Profile(ptz.POSITION_SET, 'none', False, 'plain', 8),
    'NET_DVR_GET_PTZSCOPE': Profile(0x30293, 'channel', True, 'plain', 12),
    'NET_DVR_GET_CRUISE': Profile(0x1100E0, 'none', False, 'dword', 196),
    'NET_DVR_SET_CRUISE': Profile(0x1100E1, 'none', False, 'dword', 196),
    'NET_DVR_GET_PTZ_PARKACTION_CFG': Profile(0x11330D, 'channel', True, 'word', 144),
    'NET_DVR_SET_PTZ_PARKACTION_CFG': Profile(0x11330E, 'channel', True, 'word', 144),
    'NET_DVR_SET_PRESET_NAME': Profile(0x113412, 'channel', True, 'word', 104),
}
# GET request measured (wire command, tail) but no native codec: not applicable to the
# owner's cameras (zero-channel zoom, wiper, focusing state). The undocumented structures
# with a measured byte map live in camera_native_ptz_measured / camera_native_ptz_layouts.
REQUEST_ONLY = {
    'NET_DVR_GET_ZERO_ZOOM': 0x1110C8, 'NET_DVR_GET_WIPERINFO_CFG': 0x11302D, 'NET_DVR_GET_FOCUSING_POSITION_STATE': 0x11340C,
}


def command(name):
    if type(name) is not str or name not in COMMANDS:
        raise ValueError('Identificativo PTZ non valido.')
    return COMMANDS[name]


def getter(name):
    return name.replace('_SET_', '_GET_', 1)


def profile(name):
    spec = command(name)
    found = PROFILES.get(name)
    if spec.layout is None or found is None:
        raise WireNotMeasured('Forma wire di %s non misurata con l\'SDK originale: nessun invio.' % name)
    return found


def wire_to_abi(layout, found, data):
    """Wire body -> SDK ABI bytes, as the original SDK fills its output buffer."""
    if not isinstance(data, (bytes, bytearray)) or len(data) != found.size:
        raise layouts.StructError('Unmeasured reply size.')
    if found.form == 'plain':
        return layout.from_wire(bytes(data))
    if found.form == 'dword' and struct.unpack_from('!I', data)[0] != found.size or \
            found.form == 'word' and struct.unpack_from('!H', data)[0] != found.size:
        raise layouts.StructError('Unmeasured reply size word.')
    core = struct.pack('!I', layout.size) + bytes(data[4:layout.size])
    return layout.from_wire(core)


def abi_to_wire(layout, found, abi):
    """SDK ABI bytes -> wire body, as the original SDK serializes a SET."""
    wire = layout.to_wire(abi)
    if found.form == 'plain':
        return wire
    head = struct.pack('!I', found.size) if found.form == 'dword' else struct.pack('!HH', found.size, 0)
    return (head + wire[4:]).ljust(found.size, b'\0')


def tail(found, channel):
    return struct.pack('!I', channel) if found.tail == 'channel' else b''


CHANNEL_FAMILY = 0x63000002


def request(device, number, body, channel=None):
    """Authenticated request in the SDK form.

    Measured on every PTZ capture: when the SDK puts the channel BE16 at header bytes
    30:32 it also sets the family word to 0x63000002; otherwise it keeps 0x63000000.
    """
    packet = bytearray(device.command(number, body))
    if channel is not None:
        struct.pack_into('!I', packet, 4, CHANNEL_FAMILY); struct.pack_into('!H', packet, 30, channel)
    return bytes(packet)


def _channel(found, channel):
    ptz.channel_number(channel)
    if found.tail == 'none' and channel != 1:
        # The SDK does not transmit lChannel for these identifiers: refuse instead of
        # silently addressing something else.
        raise ValueError('Il comando misurato non trasmette il canale: usare il canale 1.')
    return channel


def _get_wire(device, found, channel):
    packet = request(device, found.number, tail(found, channel), channel if found.ch30 else None)
    with device.wire() as wire:
        wire.send(packet); _, status, returned, data = wire.frame()
    check_reply(status, returned, data, found.size)
    return data


def read(device, name, channel=1):
    """GET one PTZ identifier. Returns the SDK ABI bytes, decoded values, wire bytes and revision."""
    spec = command(name)
    if spec.kind != 'get':
        raise ValueError('Identificativo di sola scrittura.')
    if name not in PROFILES:
        from localcamhub_app.cameras.hikvision import camera_native_ptz_measured as measured
        if name in measured.GETS:
            # Undocumented structure: SDK ABI bytes from the black-box map (no field names).
            return measured.read(device, name, channel)
    found = profile(name); _channel(found, channel)
    data = _get_wire(device, found, channel)
    try:
        abi = wire_to_abi(spec.layout, found, data)
        values = spec.layout.decode(abi)
        view = layouts.position_view(values) if spec.layout in (layouts.PTZPOS, layouts.PTZSCOPE) else None
    except layouts.StructError:
        raise RecordingError('Struttura PTZ non verificata: nessun valore letto.') from None
    return {'name': name, 'sdk_id': spec.sdk_id, 'channel': channel, 'values': values, 'view': view,
            'abi': abi, '_wire': bytes(data), 'revision': hashlib.sha256(data).hexdigest()}


def set_packet(device, name, channel, abi):
    """Full SET request (SDK form) for ``abi``; used by ``write`` and the contract tests."""
    spec = command(name); found = profile(name); _channel(found, channel)
    return request(device, found.number, tail(found, channel) + abi_to_wire(spec.layout, found, abi), channel if found.ch30 else None)


def _send_once(device, packet, *, fourth_words=(0,), reset=False):
    """One send, never retried. ACK judged as the original SDK (camera_native.read_ack):
    status first, then size word 16 (size 0, 8 or 15 is error 43 in the SDK), no payload,
    fourth word in ``fourth_words``. ``reset``: a request whose reply never came is closed
    with a reset, so it is not retransmitted after the caller has moved on."""
    dispatched = False
    try:
        with device.wire() as wire:
            dispatched = True
            answered = False
            try:
                wire.send(packet); native.read_ack(wire, fourth_words=fourth_words); answered = True
            except (native.NativeStatusError, native.NativeAckError):
                answered = True
                raise
            finally:
                if reset and not answered:
                    wire.abort()
    except (native.NativeStatusError, native.NativeAckError):
        return 'not_confirmed'
    except (native.NativeError, OSError):
        return 'uncertain' if dispatched else 'not_sent'
    return 'accepted'


def write(device, name, channel, revision, values, *, _allow_write=False, _allow_motion=False):
    """SET one PTZ identifier once. ``values`` is the full ABI dict of its structure."""
    if _allow_write is not True:
        raise PtzWriteBlocked('Scrittura PTZ nativa non abilitata.')
    spec = command(name)
    if spec.kind != 'set':
        raise ValueError('Identificativo di sola lettura.')
    if spec.guard == 'motion' and _allow_motion is not True:
        raise PtzWriteBlocked('Scrittura PTZ che puo\' muovere la telecamera non abilitata.')
    if name not in PROFILES:
        from localcamhub_app.cameras.hikvision import camera_native_ptz_measured as measured
        if name in measured.SETS:
            # ``values`` is the SDK ABI structure (bytes) for undocumented structures.
            return measured.write(device, name, channel, revision, values, _allow_write=_allow_write, _allow_motion=_allow_motion)
    found = profile(name); get_name = getter(name); get_found = profile(get_name)
    _channel(found, channel)
    if type(revision) is not str:
        raise ValueError('Revisione non valida.')
    try:
        (spec.checker or spec.layout.encode)(values)
        target = spec.layout.encode(values)
    except layouts.StructError as error:
        raise ValueError('Valori PTZ non validi: %s' % error) from None
    if name == 'NET_DVR_SET_PTZPOS':
        # Measured channel-less body: the existing candidate owns its revision and motion rules.
        position = [values['wAction']] + [layouts.bcd(values[k]) for k in ('wPanPos', 'wTiltPos', 'wZoomPos')]
        if channel != 1:
            raise ValueError('Il SET PTZPOS misurato non ha campo canale.')
        return ptz.PTZ(device, _allow_motion=True).set_position(revision, *position)
    outcome = {'name': name, 'sdk_id': spec.sdk_id, 'channel': channel, 'sent': False, 'ack': None,
               'verified': False, 'revision_before': revision, 'revision_after': None}
    try:
        current = _get_wire(device, get_found, channel)
        current_abi = wire_to_abi(spec.layout, get_found, current)
    except (RecordingError, native.NativeError, OSError, layouts.StructError):
        raise RecordingError('Rilettura prima del salvataggio non riuscita: nessuna modifica inviata.') from None
    if hashlib.sha256(current).hexdigest() != revision:
        raise RecordingError('Impostazioni PTZ cambiate: rileggere prima di salvare.')
    if current_abi == target:
        outcome['verified'] = True; outcome['revision_after'] = revision
        return outcome
    state = _send_once(device, set_packet(device, name, channel, target))
    outcome['ack'] = state; outcome['sent'] = state != 'not_sent'
    if state == 'not_sent':
        raise RecordingError('Collegamento non disponibile: nessuna modifica inviata.')
    if state != 'accepted':
        raise PtzWriteOutcome('Esito del salvataggio PTZ non confermato: rileggere prima di riprovare.', outcome)
    try:
        after = _get_wire(device, get_found, channel)
        after_abi = wire_to_abi(spec.layout, get_found, after)
    except (RecordingError, native.NativeError, OSError, layouts.StructError):
        raise PtzWriteOutcome('Salvataggio confermato ma rilettura non riuscita: rileggere prima di riprovare.', outcome) from None
    outcome['revision_after'] = hashlib.sha256(after).hexdigest()
    if after_abi != target:
        raise PtzWriteOutcome('La telecamera non ha applicato i valori PTZ richiesti: rileggere prima di riprovare.', outcome)
    outcome['verified'] = True
    return outcome
