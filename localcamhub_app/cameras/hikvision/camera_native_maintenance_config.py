# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Native GetDVRConfig/SetDVRConfig subset for the maintenance family, from SDK captures.

Never selected by production HTTP or the worker; it does not load the vendor SDK.

Every entry of camera_native_maintenance_layouts was produced by
tools/maintenance_sdk_capture.py from the ORIGINAL SDK (HCNetSDK V6.1.9.4) talking to
a loopback fake peer with synthetic data only (2026-11-27):

* request form: wire command, header family word, where the channel goes
  (nothing, BE16 at header bytes 30:32, BE32 tail prefix, or both), compared byte for byte
  on tail, size, command word and bytes 30:32 (bytes 24:30 and the auth word differ
  by design: see tools/sdk_oracle.py);
* reply size: the SDK answered error 6 below and error 43 above exactly one body
  length, and accepted that length with the size word written at offset 0;
* GET view: which wire byte lands in each SDK-structure byte, learned from two
  index patterns and checked against the SDK on independent random bodies;
* SET body: the same, from SDK-structure patterns to the wire tail the SDK sent.

Only layouts whose random-body checks all matched are generated. Field meaning,
camera-side validation and physical effects are NOT established by this: a
structure accepted by a real camera may still be rejected or normalized.
Reads of structures that may carry secrets (passwords, keys, account names)
need ``_allow_secret_bytes=True``; every SET of this family is destructive-class
for the owner and needs ``_allow_destructive=True``. No SET is ever retried and
only a status-1, payload-free ACK counts as accepted.
"""
import hashlib
import ipaddress
import random
import struct
from localcamhub_app.cameras.hikvision import camera_native_maintenance as maintenance
from localcamhub_app.cameras.hikvision.camera_native_maintenance import MaintenanceError, NotMeasured, OptInRequired

try:
    from localcamhub_app.cameras.hikvision.camera_native_maintenance_layouts import GETS, SETS
except ImportError:  # pragma: no cover - only before the first capture
    GETS, SETS = {}, {}

SECRET_MARKERS = ('USER', 'PASSWORD', 'EMAIL', 'DDNS', 'FTP', 'WIFI_CFG', 'SECURITY', 'SNMP', 'SIP', 'CLOUD',
                  'EZVIZ', 'GBT28181', 'CERT', 'PRIVILEGE', 'PIN', 'ENCRYPT', 'SMS', 'QUESTION', 'NETAPPCFG',
                  'DEVSERVER', 'VCS', 'NETCFG', 'DEV_NETINFO', 'WIFI_CLIENT', 'DIALSTATUS', 'LOGIN_RET')


def secret_bearing(name):
    """Conservative name rule: anything that may hold credentials or account identities."""
    return any(marker in name for marker in SECRET_MARKERS)


def _sources(origin, step, length):
    return [origin + step * offset for offset in range(length)]


def apply_segments(segments, source, size, rules=()):
    """Rebuild a structure from measured segments and zero-default rules.

    Segments: (start, length, 'w', origin, step) copies input bytes, (start, length,
    'c', value, 1) writes a constant. Rules: (start, length, origin, step, value_hex):
    when every input byte feeding that copy is zero the SDK writes ``value`` instead
    (measured example: NTP port 0 is reported as 123).
    """
    out = bytearray(size)
    for start, length, kind, origin, step in segments:
        if kind == 'c':
            out[start:start + length] = bytes((origin,)) * length
        elif kind == 'v4':
            # Four wire bytes written by the SDK as dotted IPv4 text, NUL padded.
            text = '.'.join(str(source[k]) for k in _sources(origin, step, 4)).encode('ascii')
            out[start:start + length] = text.ljust(length, b'\0')[:length]
        elif kind == 'v6':
            # Sixteen wire bytes written as IPv6 text (compressed form), NUL padded.
            text = str(ipaddress.IPv6Address(bytes(source[origin:origin + 16]))).encode('ascii')
            out[start:start + length] = text.ljust(length, b'\0')[:length]
        else:
            out[start:start + length] = bytes(source[k] for k in _sources(origin, step, length))
    for start, length, origin, step, value in rules:
        if not any(source[k] for k in _sources(origin, step, length)):
            out[start:start + length] = bytes.fromhex(value)
    return bytes(out)


def header_bytes(kind, size):
    if kind == 'u32':
        return struct.pack('!I', size)
    if kind == 'u16':
        return struct.pack('!H', size) + b'\0\0'
    return b''


def synthetic_body(sdk_command, seed, size, header):
    """Deterministic synthetic wire body used by the capture and by the tests."""
    body = bytearray(random.Random('%d:%d' % (sdk_command, seed)).randbytes(size))
    prefix = header_bytes(header, size)
    body[:len(prefix)] = prefix
    return bytes(body)


def digest(data):
    return hashlib.sha256(bytes(data)).hexdigest()


def _channel(value):
    if type(value) is not int or not 0 <= value <= 0xffffffff:
        raise ValueError('Canale non valido.')
    return value


def request(device, spec, channel, body=b''):
    """Packet in the measured request form (tail, size, command, family, bytes 30:32)."""
    channel = _channel(channel)
    tail = (struct.pack('!I', channel) if spec['channel'] in ('tail_be32', 'header_and_tail_be32') else b'') + body
    packet = bytearray(device.command(spec['wire'], tail))
    struct.pack_into('!I', packet, 4, spec['family'])
    if spec['channel'] in ('header', 'header_and_tail_be32'):
        struct.pack_into('!H', packet, 30, channel & 0xffff)
    return bytes(packet)


def sdk_view(sdk_command, body):
    """Wire reply body -> the SDK structure bytes GetDVRConfig would return."""
    spec = GETS.get(sdk_command)
    if spec is None:
        raise NotMeasured('Struttura non misurata sull\'SDK.')
    if type(body) not in (bytes, bytearray) or len(body) != spec['wire_size'] or \
            bytes(body[:len(header_bytes(spec['header'], spec['wire_size']))]) != header_bytes(spec['header'], spec['wire_size']):
        raise MaintenanceError('Formato della risposta non verificato.')
    return apply_segments(spec['view'], bytes(body), spec['abi_size'], spec.get('view_rules', ()))


def wire_body(sdk_command, abi):
    """SDK structure bytes -> wire SET body as the SDK serializes it (channel prefix excluded)."""
    spec = SETS.get(sdk_command)
    if spec is None:
        raise NotMeasured('Serializzazione non misurata sull\'SDK.')
    if type(abi) is not bytes or len(abi) != spec['abi_size']:
        raise ValueError('Struttura SDK di dimensione non valida.')
    return apply_segments(spec['serialize'], abi, spec['body_size'], spec.get('serialize_rules', ()))


STATUS_UNSUPPORTED, SDK_NOT_SUPPORTED = 13, 23  # wire status 13 <-> SDK error 23 (measured)
SDK_EMPTY_REPLY = 6  # status 1 without payload <-> SDK error 6 (measured)


def read(device, sdk_command, channel=1, *, _allow_secret_bytes=False):
    """One GET; returns the SDK-structure bytes. No retry, fail closed on shape."""
    spec = GETS.get(sdk_command)
    if spec is None:
        raise NotMeasured('Comando non misurato sull\'SDK: nessuna lettura inviata.')
    if secret_bearing(spec['name']) and _allow_secret_bytes is not True:
        raise OptInRequired('Struttura con possibili segreti: serve _allow_secret_bytes=True esplicito.')
    packet = request(device, spec, channel)
    with device.wire() as wire:
        wire.send(packet)
        _family, status, _command, body = wire.frame()
    if status == STATUS_UNSUPPORTED and not body:
        # Same reply on a real C6N/H8c/C90 made the original SDK fail with error 23.
        raise MaintenanceError('Comando non supportato dalla telecamera (errore SDK 23).',
                               outcome='acknowledged', sdk_error=SDK_NOT_SUPPORTED)
    if status != 1:
        raise MaintenanceError('Lettura non confermata dalla telecamera.')
    if not body:
        # Status 1 without payload: the original SDK fails with error 6 on every GET of this
        # table (loopback bench, 29 of 29) and on real C6N/C90 for WIFI_WORKMODE/DEVICE_PIN.
        raise MaintenanceError('Risposta vuota della telecamera (errore SDK 6).',
                               outcome='acknowledged', sdk_error=SDK_EMPTY_REPLY)
    return sdk_view(sdk_command, body)


def write(device, sdk_command, channel, abi, *, _allow_destructive=False):
    """One SET of SDK-structure bytes in the measured serialization. Never retried."""
    maintenance._require(_allow_destructive, '_allow_destructive')
    spec = SETS.get(sdk_command)
    if spec is None:
        raise NotMeasured('Comando non misurato sull\'SDK: nessun invio.')
    packet = request(device, spec, channel, wire_body(sdk_command, abi))
    maintenance._acknowledged(maintenance._send_once(device, packet))
    return {'sdk_command': sdk_command, 'acknowledged': True, 'device_state_verified': False}
