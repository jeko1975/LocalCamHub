# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Native GetDVRConfig/SetDVRConfig for the AUDIO/VOICE configuration identifiers.

Private building block, not selected by production; it never loads the vendor SDK.
Layouts come from tools/audio_config_sdk_capture.py: the ORIGINAL HCNetSDK V6.1.9.4
talking to a loopback fake peer with synthetic data only (method and segment format
of the maintenance capture tool, fixture test_audio_config_sdk_capture_fixtures.json):

* request form (wire command, family word, channel as BE16 at header bytes 30:32 AND
  BE32 tail prefix) compared on tail, size, command word and bytes 30:32;
* GET: the one reply length the SDK accepts (with its BE32 or BE16 size word), and
  which wire byte lands in each SDK-structure byte, checked on random bodies;
* SET: SDK structure -> wire body, checked on the SDK's own view of synthetic GETs.

Special cases, also measured:

* NET_DVR_SET_AUDIOCHAN_CFG (1321): the structure carries the address as IPv4 and
  IPv6 text; the SDK parses that text into 4 + 16 wire bytes. The serializer below
  (learned byte map + text parsing) reproduces the SDK body on the SDK's view of
  three synthetic GET replies (sha256 in the fixture). Text that is not the canonical
  form of an address (or all zero) is refused: its SDK parsing is not measured.
* NET_DVR_GET_AUDIO_NAME (3385): the SDK sends the request and returns TRUE with
  lpBytesReturned 0 and an untouched buffer for every reply of 0..364 bytes (error 43
  from 365 bytes). ``read`` reproduces that: it returns b''.
* NET_DVR_GET_AUDIO_ACTIVATION_CFG (6326): the SDK also accepted 287/289-byte replies
  (no size check); here only the measured 288-byte form is accepted (fail closed).

Not available (the SDK refuses them locally or their structure size is unknown):
see ``NOT_DONE``. Reads never retry; writes need ``_allow_write=True`` (checked before
any other argument), are sent once, and only a status-1 payload-free ACK is success.
"""
import ipaddress
import struct

try:
    from localcamhub_app.cameras.hikvision.camera_native_audio_config_layouts import GETS, SETS
except ImportError:  # pragma: no cover - only before the first capture
    GETS, SETS = {}, {}

AUDIO_NAME_GET = 3385
AUDIO_NAME_SPEC = {'name': 'NET_DVR_GET_AUDIO_NAME', 'wire': 0x113415, 'family': 0x63000002,
                   'channel': 'header_and_tail_be32', 'max_wire_size': 364}
AUDIOCHAN_SET = 1321
AUDIOCHAN_SPEC = {'name': 'NET_DVR_SET_AUDIOCHAN_CFG', 'wire': 0x210012, 'family': 0x63000002,
                  'channel': 'header_and_tail_be32', 'abi_size': 176, 'body_size': 56,
                  # Learned byte map (text fields excluded: wire 16..39 come from the text parser).
                  'serialize': [(0, 3, 'c', 0, 1), (3, 1, 'c', 56, 1), (4, 1, 'w', 4, 1), (5, 3, 'c', 0, 1),
                                (8, 4, 'w', 11, -1), (12, 4, 'w', 15, -1), (16, 24, 'c', 0, 1),
                                (40, 2, 'w', 161, -1), (42, 14, 'c', 0, 1)]}
NOT_DONE = {
    2219: 'NET_DVR_GET_VOICE_PROMPTION_CFG_CAP: GetDVRConfig refuses it locally (SDK error 17, nothing sent).',
    2220: 'NET_DVR_GET_VOICE_PROMPTION_CFG: GetDVRConfig refuses it locally (SDK error 17, nothing sent).',
    2221: 'NET_DVR_SET_VOICE_PROMPTION_CFG: SetDVRConfig refuses every dwSize up to 65520 (error 17).',
    3384: 'NET_DVR_SET_AUDIO_NAME: SetDVRConfig refuses every dwSize up to 65520 (error 17).',
    3674: 'NET_DVR_GET_VOICEBROADCAST_CAPABILITIES: GetDVRConfig refuses it locally (SDK error 17).',
    3675: 'NET_DVR_SET_VOICEBROADCAST_CFG: SetDVRConfig refuses every dwSize up to 65520 (error 17).',
    6396: 'NET_DVR_GET_AUDIO_EFFECTIVE_CFG: GetDVRConfig refuses it locally (SDK error 17).',
    6397: 'NET_DVR_SET_AUDIO_EFFECTIVE_CFG: SetDVRConfig refuses every dwSize up to 65520 (error 17).',
    6398: 'NET_DVR_GET_AUDIO_EFFECTIVE_CFG_CAP: GetDVRConfig refuses it locally (SDK error 17).',
}
STATUS_UNSUPPORTED, SDK_NOT_SUPPORTED, SDK_EMPTY_REPLY, SDK_TOO_LONG = 13, 23, 6, 43


def _sources(origin, step, length):
    return [origin + step * offset for offset in range(length)]


def apply_segments(segments, source, size, rules=()):
    """Rebuild bytes from measured segments (same format as the maintenance layouts):
    (start, length, 'w', origin, step) copies input bytes, 'c' writes the constant
    ``origin``, 'v4'/'v6' write 4/16 input bytes as NUL-padded address text; a rule
    (start, length, origin, step, value_hex) replaces an all-zero copied field."""
    out = bytearray(size)
    for start, length, kind, origin, step in segments:
        if kind == 'c':
            out[start:start + length] = bytes((origin,)) * length
        elif kind == 'v4':
            text = '.'.join(str(source[k]) for k in _sources(origin, step, 4)).encode('ascii')
            out[start:start + length] = text.ljust(length, b'\0')[:length]
        elif kind == 'v6':
            text = str(ipaddress.IPv6Address(bytes(source[origin:origin + 16]))).encode('ascii')
            out[start:start + length] = text.ljust(length, b'\0')[:length]
        else:
            out[start:start + length] = bytes(source[k] for k in _sources(origin, step, length))
    for start, length, origin, step, value in rules:
        if not any(source[k] for k in _sources(origin, step, length)):
            out[start:start + length] = bytes.fromhex(value)
    return bytes(out)


def header_bytes(kind, size):
    """Size word the SDK checks at the start of the reply body."""
    if kind == 'u32':
        return struct.pack('!I', size)
    if kind == 'u16':
        return struct.pack('!H', size) + b'\0\0'
    return b''


class AudioConfigError(RuntimeError):
    """Refused or unconfirmed audio configuration operation (no raw bytes inside)."""
    def __init__(self, message, *, sdk_error=None, sent=False):
        super().__init__(message); self.sdk_error = sdk_error; self.sent = sent


class NotMeasured(AudioConfigError):
    """Identifier without an SDK-compared layout: nothing is sent."""


class WriteBlocked(AudioConfigError, PermissionError):
    """``_allow_write=True`` missing: nothing was inspected or sent."""


def known(direction=None):
    numbers = []
    if direction in (None, 'GET'):
        numbers += list(GETS) + [AUDIO_NAME_GET]
    if direction in (None, 'SET'):
        numbers += list(SETS) + [AUDIOCHAN_SET]
    return sorted(numbers)


def _spec(sdk_command, table, extra):
    if type(sdk_command) is not int:
        raise NotMeasured('SDK command must be an int.')
    if sdk_command in NOT_DONE:
        raise NotMeasured(NOT_DONE[sdk_command])
    spec = table.get(sdk_command) or extra.get(sdk_command)
    if spec is None:
        raise NotMeasured('SDK command %d has no SDK-compared audio layout: nothing sent.' % sdk_command)
    return spec


def _channel(channel):
    if type(channel) is not int or not 1 <= channel <= 64:
        raise AudioConfigError('Channel outside 1..64.')
    return channel


def request(device, spec, channel, body=b''):
    """Packet in the measured form: header channel BE16 at 30:32 and BE32 tail prefix."""
    channel = _channel(channel)
    if spec['channel'] != 'header_and_tail_be32':
        raise NotMeasured('Request form not measured.')
    packet = bytearray(device.command(spec['wire'], struct.pack('!I', channel) + body))
    struct.pack_into('!I', packet, 4, spec['family'])
    struct.pack_into('!H', packet, 30, channel)
    return bytes(packet)


def sdk_view(sdk_command, body):
    """Wire reply body -> the SDK structure bytes GetDVRConfig would return."""
    if sdk_command == AUDIO_NAME_GET:
        if type(body) not in (bytes, bytearray) or len(body) > AUDIO_NAME_SPEC['max_wire_size']:
            raise AudioConfigError('Reply longer than the SDK accepts (SDK error 43).', sdk_error=SDK_TOO_LONG)
        return b''
    spec = _spec(sdk_command, GETS, {})
    head = header_bytes(spec['header'], spec['wire_size'])
    if type(body) not in (bytes, bytearray) or len(body) != spec['wire_size'] or bytes(body[:len(head)]) != head:
        raise AudioConfigError('Reply shape not measured for this identifier.')
    return apply_segments(spec['view'], bytes(body), spec['abi_size'], spec.get('view_rules', ()))


def _address(field, version, size):
    text = field.split(b'\0', 1)[0]
    if not text:
        if any(field):
            raise AudioConfigError('Address text field has bytes after its terminator.')
        return bytes(size)
    if field[len(text):] != bytes(len(field) - len(text)):
        raise AudioConfigError('Address text field has bytes after its terminator.')
    try:
        value = (ipaddress.IPv4Address if version == 4 else ipaddress.IPv6Address)(text.decode('ascii'))
    except (ValueError, UnicodeError):
        raise AudioConfigError('Address text is not an address: its SDK parsing is not measured.') from None
    if str(value).encode('ascii') != text:
        raise AudioConfigError('Address text is not canonical: its SDK parsing is not measured.')
    return value.packed


def wire_body(sdk_command, abi):
    """SDK structure bytes -> wire SET body as the SDK serializes it (channel excluded)."""
    if sdk_command == AUDIOCHAN_SET:
        spec = AUDIOCHAN_SPEC
        if type(abi) is not bytes or len(abi) != spec['abi_size']:
            raise AudioConfigError('SDK structure size differs from the measured one.')
        out = bytearray(apply_segments(spec['serialize'], abi, spec['body_size']))
        out[16:20] = _address(abi[16:32], 4, 4)
        out[20:36] = _address(abi[32:160], 6, 16)
        return bytes(out)
    spec = _spec(sdk_command, SETS, {})
    if type(abi) is not bytes or len(abi) != spec['abi_size']:
        raise AudioConfigError('SDK structure size differs from the measured one.')
    return apply_segments(spec['serialize'], abi, spec['body_size'], spec.get('serialize_rules', ()))


def read(device, sdk_command, channel=1):
    """One GET (NET_DVR_GetDVRConfig equivalent); returns the SDK-structure bytes."""
    spec = AUDIO_NAME_SPEC if sdk_command == AUDIO_NAME_GET else _spec(sdk_command, GETS, {})
    packet = request(device, spec, channel)
    with device.wire() as wire:
        wire.send(packet)
        _family, status, returned, body = wire.frame()
    if status == STATUS_UNSUPPORTED and not body:
        raise AudioConfigError('Not supported by the device (SDK error 23).', sdk_error=SDK_NOT_SUPPORTED)
    if status != 1 or returned != 0:
        raise AudioConfigError('Read not confirmed by the device (unmeasured reply).')
    if sdk_command == AUDIO_NAME_GET:
        return sdk_view(sdk_command, body)
    if not body:
        raise AudioConfigError('Empty reply (SDK error 6).', sdk_error=SDK_EMPTY_REPLY)
    return sdk_view(sdk_command, body)


def _ack(device, packet):
    """Send once on a fresh connection; only (16, any, 1, 0) without payload is success."""
    from localcamhub_app.cameras.hikvision import camera_native_config as config
    attempted, frame, completion = config.send_once(device, packet, config.DEFAULT_ACK_TIMEOUT)
    if not attempted:
        raise AudioConfigError('Connection not available: nothing sent.', sent=False)
    ack = config.classify_ack(frame, completion)
    if ack['class'] == config.POSITIVE:
        return ack
    if ack['class'] == config.REJECTED:
        raise AudioConfigError('SET rejected by the device: reread before retrying.',
                               sdk_error=ack['observed_SDK_error'], sent=True)
    raise AudioConfigError('SET sent without a measured ACK: reread before retrying.', sent=True)


def write(*args, _allow_write=False, **kwargs):
    """write(device, sdk_command, channel, abi, *, _allow_write=True) -> outcome.

    NET_DVR_SetDVRConfig equivalent: SDK-structure bytes in, one SET in the measured
    serialization, never retried. Raises WriteBlocked before touching any argument
    unless ``_allow_write is True``."""
    if _allow_write is not True:
        raise WriteBlocked('Native audio configuration SET is blocked.')
    return _write(*args, **kwargs)


def _write(device, sdk_command, channel, abi):
    spec = AUDIOCHAN_SPEC if sdk_command == AUDIOCHAN_SET else _spec(sdk_command, SETS, {})
    body = wire_body(sdk_command, abi)
    packet = request(device, spec, channel, body)
    ack = _ack(device, packet)
    return {'sdk_command': sdk_command, 'name': spec['name'], 'acknowledged': True, 'ack': ack,
            'device_state_verified': False}

