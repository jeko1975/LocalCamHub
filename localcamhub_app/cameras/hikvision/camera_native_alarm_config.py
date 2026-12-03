# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Native codecs for alarm-input, alarm-output and exception configuration (V30) and RS232.

Private candidate; no proprietary library, not used by production routes. The SDK ABI
(little-endian C structures handed to NET_DVR_GetDVRConfig/SetDVRConfig) and the wire form
differ: the SDK swaps integers to big endian, packs the 0/1 byte arrays into bitmaps and
drops trailing reserved bytes. The tables below were measured on 2026-11-27 with byte sweeps
and random synthetic structures against the original SDK on a loopback fake device
(tools/alarm_sdk_capture.py, test_alarm_sdk_fixtures.json):

=====================  ======  ===========  ==========  =========  ==============
identifier             SDK id  wire GET     wire SET    ABI size   wire size
=====================  ======  ===========  ==========  =========  ==============
ALARMINCFG_V30         1024/5  0x110050     0x110051    1020       876, channel tail
ALARMOUTCFG_V30        1026/7  0x1100a0     0x1100a1    280        280, channel tail
EXCEPTIONCFG_V30       1034/5  0x110120     0x110121    3204       644, no channel
RS232CFG_V30           1036/7  0x110060     0x110061    492        240, no channel
=====================  ======  ===========  ==========  =========  ==============

GET requests carry the channel as a 4-byte big-endian tail (ALARMIN/ALARMOUT only); SET
requests carry channel + wire structure (ALARMIN/ALARMOUT) or the wire structure alone.
The SDK packs a bitmap byte as OR(abi[i] << bit) & 0xff, so non-0/1 ABI values spill
into neighbouring bits: abi_to_wire reproduces that for byte-for-byte comparison, while
the guarded write path accepts only 0/1. RS232CFG_V30 is covered for its eight serial
ports only: its PPP block (addresses rendered as text by the SDK, user name, password)
is kept opaque and preserved byte for byte on writes; its ABI form is not produced.
Writes need ``_allow_write=True``; RS232 writes additionally need ``_allow_serial_config=True``.
"""
from __future__ import annotations
import struct

COPY, U32, U16, BITS = 'copy', 'u32', 'u16', 'bits'


def _layout_alarmin():
    seg = [(COPY, 4, 4, 36), (U32, 40, 40), (BITS, 44, 44, 96), (COPY, 140, 60, 224), (BITS, 364, 284, 64), (COPY, 428, 300, 192)]
    seg += [(U16, 620 + 2 * i, 492 + 2 * i) for i in range(64)]
    seg.append((COPY, 748, 620, 256))
    return seg


def _layout_exception():
    seg = []
    for i in range(32):
        seg += [(U32, 4 + 100 * i, 4 + 20 * i), (BITS, 8 + 100 * i, 8 + 20 * i, 96)]
    return seg


def _layout_rs232_ports():
    seg = []
    for i in range(8):
        seg += [(U32, 4 + 12 * i, 4 + 12 * i), (COPY, 8 + 12 * i, 8 + 12 * i, 4), (U32, 12 + 12 * i, 12 + 12 * i)]
    return seg


GROUPS = {
    'alarm_in_v30': {'get': 1024, 'set': 1025, 'wire_get': 0x110050, 'abi': 1020, 'wire': 876, 'channel': True, 'segments': _layout_alarmin()},
    'alarm_out_v30': {'get': 1026, 'set': 1027, 'wire_get': 0x1100a0, 'abi': 280, 'wire': 280, 'channel': True,
                      'segments': [(COPY, 4, 4, 32), (U32, 36, 36), (COPY, 40, 40, 226)]},
    'exception_v30': {'get': 1034, 'set': 1035, 'wire_get': 0x110120, 'abi': 3204, 'wire': 644, 'channel': False, 'segments': _layout_exception()},
    'rs232_v30': {'get': 1036, 'set': 1037, 'wire_get': 0x110060, 'abi': 492, 'wire': 240, 'channel': False, 'segments': _layout_rs232_ports(),
                  'partial_abi': 100},
}
HANDLE_TYPES = {0x01: 'monitor_alarm', 0x02: 'audible_alarm', 0x04: 'upload_center', 0x08: 'trigger_alarm_output',
                0x10: 'jpeg_email', 0x20: 'wireless_light_sound', 0x40: 'tv_wall', 0x200: 'ftp_capture'}
EXCEPTION_INDEX = ('hdd_full', 'hdd_error', 'network_disconnected', 'ip_conflict', 'illegal_access', 'video_standard_mismatch',
                   'video_signal_exception', 'recording_exception', 'smart_exception', 'resolution_mismatch', 'train_speed',
                   'hot_spare', 'temperature', 'fan', 'smoke', 'poe_power')
ALARM_OUT_DELAY_SECONDS = {0: 5, 1: 10, 2: 30, 3: 60, 4: 120, 5: 300, 6: 600, 7: 'manual'}
BAUD_RATES = (50, 75, 110, 150, 300, 600, 1200, 2400, 4800, 9600, 19200, 38400, 57600, 76800, 115200)
RS232_WORK_MODES = {0: 'ppp_dialup', 1: 'ptz_control', 2: 'transparent_channel', 3: 'ptz_with_sensor', 4: 'matrix'}


class ConfigCodecError(ValueError):
    pass


def group(name):
    try:
        return GROUPS[name]
    except KeyError:
        raise ConfigCodecError('Unknown alarm configuration group.') from None


def wire_to_abi(name, wire):
    """What NET_DVR_GetDVRConfig writes to the caller's buffer for this wire structure."""
    g = group(name)
    if not isinstance(wire, (bytes, bytearray)) or len(wire) != g['wire'] or struct.unpack_from('!I', wire)[0] != g['wire']:
        raise ConfigCodecError('Unmeasured wire structure size.')
    abi = bytearray(g.get('partial_abi', g['abi'])); struct.pack_into('<I', abi, 0, g['abi'])
    for seg in g['segments']:
        kind, a, w = seg[:3]
        if kind == COPY:
            abi[a:a + seg[3]] = wire[w:w + seg[3]]
        elif kind == U32:
            struct.pack_into('<I', abi, a, struct.unpack_from('!I', wire, w)[0])
        elif kind == U16:
            struct.pack_into('<H', abi, a, struct.unpack_from('!H', wire, w)[0])
        else:
            for i in range(seg[3]):
                abi[a + i] = (wire[w + (i >> 3)] >> (i & 7)) & 1
    return bytes(abi)


def abi_to_wire(name, abi, *, preserve=b''):
    """What NET_DVR_SetDVRConfig sends (without the channel tail) for this ABI structure.

    For rs232_v30 only the first 100 ABI bytes are read and ``preserve`` (the current
    240-byte wire structure) supplies the opaque PPP block.
    """
    g = group(name); size = g.get('partial_abi', g['abi'])
    if not isinstance(abi, (bytes, bytearray)) or len(abi) not in (size, g['abi']):
        raise ConfigCodecError('Invalid ABI structure size.')
    wire = bytearray(g['wire'])
    if g.get('partial_abi'):
        if not isinstance(preserve, (bytes, bytearray)) or len(preserve) != g['wire']:
            raise ConfigCodecError('The current wire structure is required to keep the PPP block.')
        wire[:] = preserve
    struct.pack_into('!I', wire, 0, g['wire'])
    for seg in g['segments']:
        kind, a, w = seg[:3]
        if kind == COPY:
            wire[w:w + seg[3]] = abi[a:a + seg[3]]
        elif kind == U32:
            struct.pack_into('!I', wire, w, struct.unpack_from('<I', abi, a)[0])
        elif kind == U16:
            struct.pack_into('!H', wire, w, struct.unpack_from('<H', abi, a)[0])
        else:
            for byte in range((seg[3] + 7) >> 3):
                value = 0
                for bit in range(min(8, seg[3] - 8 * byte)):
                    value |= (abi[a + 8 * byte + bit] << bit) & 0xff
                wire[w + byte] = value
    return bytes(wire)


def get_tail(name, channel=1):
    g = group(name)
    return struct.pack('!I', _channel(channel)) if g['channel'] else b''


def set_tail(name, wire, channel=1):
    g = group(name)
    return (struct.pack('!I', _channel(channel)) if g['channel'] else b'') + bytes(wire)


def _channel(channel):
    if type(channel) is not int or not 0 <= channel <= 0xffff:
        raise ConfigCodecError('Invalid channel.')
    return channel


# --- readable views ---

def _schedule(abi, offset):
    days = []
    for day in range(7):
        slots = []
        for slot in range(8):
            sh, sm, eh, em = abi[offset + (day * 8 + slot) * 4: offset + (day * 8 + slot) * 4 + 4]
            slots.append({'start': (sh, sm), 'end': (eh, em)})
        days.append(slots)
    return days


def _handle(abi, offset):
    kind = struct.unpack_from('<I', abi, offset)[0]
    return {'handle_type': kind, 'handle_names': [n for bit, n in HANDLE_TYPES.items() if kind & bit],
            'alarm_outputs': [i + 1 for i in range(96) if abi[offset + 4 + i]]}


def decode(name, wire):
    """Readable view of a wire structure (names never include secrets)."""
    abi = wire_to_abi(name, wire)
    if name == 'alarm_in_v30':
        return {'name': abi[4:36].split(b'\0', 1)[0].decode('utf-8', 'replace'), 'alarm_type': abi[36], 'handle': abi[37],
                'channel': abi[38], 'input_type': abi[39], 'handling': _handle(abi, 40), 'schedule': _schedule(abi, 140),
                'record_channels': [i + 1 for i in range(64) if abi[364 + i]],
                'presets': {i + 1: abi[492 + i] for i in range(64) if abi[428 + i]},
                'cruises': {i + 1: abi[812 + i] for i in range(64) if abi[748 + i]},
                'tracks': {i + 1: abi[940 + i] for i in range(64) if abi[876 + i]}}
    if name == 'alarm_out_v30':
        delay = struct.unpack_from('<I', abi, 36)[0]
        return {'name': abi[4:36].split(b'\0', 1)[0].decode('utf-8', 'replace'), 'delay_code': delay,
                'delay': ALARM_OUT_DELAY_SECONDS.get(delay, 'device_default'), 'schedule': _schedule(abi, 40)}
    if name == 'exception_v30':
        return {(EXCEPTION_INDEX[i] if i < len(EXCEPTION_INDEX) else 'index_%d' % i): _handle(abi, 4 + 100 * i) for i in range(32)}
    ports = []
    for i in range(8):
        baud, data, stop, parity, flow, mode = struct.unpack_from('<I4BI', abi, 4 + 12 * i)
        ports.append({'port': i + 1, 'baud_code': baud, 'baud': BAUD_RATES[baud] if baud < len(BAUD_RATES) else None,
                      'data_bits': data + 5 if data <= 3 else None, 'stop_bits': stop + 1 if stop <= 1 else None,
                      'parity': {0: 'none', 1: 'odd', 2: 'even'}.get(parity), 'flow_control': {0: 'none', 1: 'software', 2: 'hardware'}.get(flow),
                      'work_mode': RS232_WORK_MODES.get(mode, mode)})
    return {'ports': ports}


def _bool_bytes(abi, ranges):
    for start, count in ranges:
        if any(value not in (0, 1) for value in abi[start:start + count]):
            raise ConfigCodecError('Bitmap entries must be 0 or 1.')


BITMAP_RANGES = {'alarm_in_v30': ((44, 96), (364, 64)), 'alarm_out_v30': (), 'exception_v30': tuple((8 + 100 * i, 96) for i in range(32)), 'rs232_v30': ()}


def write_payload(name, abi, channel=1, *, current_wire=None, _allow_write=False, _allow_serial_config=False):
    """Guarded SET serializer: (wire SET command, tail). Nothing is sent from here."""
    if _allow_write is not True:
        raise ConfigCodecError('Configuration write disabled: pass _allow_write=True explicitly.')
    g = group(name)
    if name == 'rs232_v30' and _allow_serial_config is not True:
        raise ConfigCodecError('Serial port configuration write disabled: pass _allow_serial_config=True explicitly.')
    _bool_bytes(abi, BITMAP_RANGES[name])
    wire = abi_to_wire(name, abi, preserve=current_wire or b'')
    return g['wire_get'] + 1, set_tail(name, wire, channel)


def read(device, name, channel=1):
    """One GET on a logged-in native session (``wire()``/``command()``): (wire, ABI view)."""
    g = group(name)
    data = _read(device, g['wire_get'], get_tail(name, channel))
    return data, wire_to_abi(name, data)


def _read(device, command, tail):
    with device.wire() as wire:
        wire.send(device.command(command, tail)); _, status, returned, body = wire.frame()
    if status != 1 or returned:
        raise ConfigCodecError('Configuration read refused.')
    return body


def write(device, name, abi, channel=1, *, current_wire=None, _allow_write=False, _allow_serial_config=False):
    """Guarded SET: one send, no retry; success only on status 1 with an empty reply."""
    command, tail = write_payload(name, abi, channel, current_wire=current_wire, _allow_write=_allow_write, _allow_serial_config=_allow_serial_config)
    with device.wire() as wire:
        wire.send(device.command(command, tail)); _, status, returned, body = wire.frame()
    if status != 1 or returned or body:
        raise ConfigCodecError('Configuration write not confirmed: read it again before any retry.')
    return {'acknowledged': True}
