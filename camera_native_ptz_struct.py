# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""PTZ structure codecs: SDK ABI layout (little endian) and wire hypothesis (big endian).

NOT COMPARED WITH THE ORIGINAL SDK in this form. Layouts follow the public structure
pages of open.hikvision.com (NET_DVR_PTZPOS, NET_DVR_PTZSCOPE, NET_DVR_POINT_FRAME,
NET_DVR_CRUISE_POINT/NET_DVR_CRUISE_RET, NET_DVR_CRUISE_PARA, NET_DVR_PTZ_PROTOCOL/
NET_DVR_PTZCFG, NET_DVR_PRESET_NAME, NET_DVR_PTZ_PARKACTION_CFG, NET_DVR_PTZ_POSITION).
The pages do not print the numeric array constants; the values below (NAME_LEN 32,
DESC_LEN 16, PTZ_PROTOCOL_NUM 200, CRUISE_MAX_PRESET_NUMS 32) are the usual header
values and are cross-checked at runtime by every structure that carries ``dwSize``:
a different size fails closed instead of being guessed.

Wire form: for every configuration measured so far (GET1004/1040/1067/1002 and
PTZPOS) the command-port body is the ABI structure with each WORD/DWORD in network
byte order and the same size. ``to_wire``/``from_wire`` apply that rule; for the
structures here it is a hypothesis until tools/ptz_sdk_capture.py records the SDK.
"""
import struct

NAME_LEN = 32
DESC_LEN = 16
PTZ_PROTOCOL_NUM = 200
CRUISE_POINTS = 32
CRUISE_MAX_PRESET_NUMS = 32
BCD_MAX = 9999


class StructError(ValueError):
    """Bytes or values do not match the documented structure: nothing decoded/sent."""


class Layout:
    """Flat C structure: fields (name, code, count) with code in B/H/I/i/s or a Layout."""
    def __init__(self, name, fields, *, sized=False):
        self.name = name; self.fields = tuple(fields); self.sized = sized
        self.size = sum(self._width(code, count) for _, code, count in self.fields)

    @staticmethod
    def _width(code, count):
        if isinstance(code, Layout):
            return code.size * count
        return {'B': 1, 'H': 2, 'I': 4, 'i': 4, 's': 1}[code] * count

    def _check(self, raw):
        if not isinstance(raw, (bytes, bytearray)) or len(raw) != self.size:
            raise StructError('%s: %s bytes expected.' % (self.name, self.size))
        if self.sized and struct.unpack_from('<I', raw)[0] != self.size:
            raise StructError('%s: unverified dwSize.' % self.name)

    def _swap(self, raw, src, dst, offset=0, out=None):
        """Copy ``raw`` re-packing multi-byte fields from byte order src to dst."""
        out = bytearray(raw) if out is None else out
        for _, code, count in self.fields:
            if isinstance(code, Layout):
                for _ in range(count):
                    code._swap(raw, src, dst, offset, out); offset += code.size
                continue
            if code in ('H', 'I', 'i'):
                width = 2 if code == 'H' else 4
                for index in range(count):
                    at = offset + index * width
                    struct.pack_into(dst + code, out, at, struct.unpack_from(src + code, raw, at)[0])
            offset += self._width(code, count)
        return out

    def decode(self, raw):
        """ABI bytes -> dict. Arrays of bytes stay ``bytes``; numeric arrays are tuples."""
        self._check(raw)
        return self._decode(bytes(raw), 0)[0]

    def _decode(self, raw, offset):
        result = {}
        for name, code, count in self.fields:
            if isinstance(code, Layout):
                items = []
                for _ in range(count):
                    item, offset = code._decode(raw, offset); items.append(item)
                result[name] = items if count != 1 else items[0]
                continue
            if code == 's':
                result[name] = raw[offset:offset + count]
            else:
                values = struct.unpack_from('<%d%s' % (count, code), raw, offset)
                result[name] = values[0] if count == 1 else values
            offset += self._width(code, count)
        return result, offset

    def encode(self, values):
        """dict -> ABI bytes. Every field must be present; ``dwSize`` must be the size."""
        out = bytearray(self.size); self._encode(values, out, 0)
        self._check(out)
        return bytes(out)

    def _encode(self, values, out, offset):
        if not isinstance(values, dict) or set(values) != {name for name, _, _ in self.fields}:
            raise StructError('%s: exact field set required.' % self.name)
        for name, code, count in self.fields:
            value = values[name]
            if isinstance(code, Layout):
                items = [value] if count == 1 else value
                if not isinstance(items, (list, tuple)) or len(items) != count:
                    raise StructError('%s.%s: %d items required.' % (self.name, name, count))
                for item in items:
                    offset = code._encode(item, out, offset)
                continue
            if code == 's':
                if type(value) is not bytes or len(value) != count:
                    raise StructError('%s.%s: %d bytes required.' % (self.name, name, count))
                out[offset:offset + count] = value
            else:
                items = (value,) if count == 1 else value
                if not isinstance(items, tuple) or len(items) != count or any(type(v) is not int for v in items):
                    raise StructError('%s.%s: integers required.' % (self.name, name))
                try:
                    struct.pack_into('<%d%s' % (count, code), out, offset, *items)
                except struct.error:
                    raise StructError('%s.%s: value out of range.' % (self.name, name)) from None
            offset += self._width(code, count)
        return offset

    def to_wire(self, abi):
        self._check(abi)
        return bytes(self._swap(bytes(abi), '<', '>'))

    def from_wire(self, wire):
        if not isinstance(wire, (bytes, bytearray)) or len(wire) != self.size:
            raise StructError('%s: %s wire bytes expected.' % (self.name, self.size))
        abi = bytes(self._swap(bytes(wire), '>', '<'))
        self._check(abi)
        return abi


PTZPOS = Layout('NET_DVR_PTZPOS', [('wAction', 'H', 1), ('wPanPos', 'H', 1), ('wTiltPos', 'H', 1), ('wZoomPos', 'H', 1)])
PTZSCOPE = Layout('NET_DVR_PTZSCOPE', [(n, 'H', 1) for n in ('wPanPosMin', 'wPanPosMax', 'wTiltPosMin', 'wTiltPosMax', 'wZoomPosMin', 'wZoomPosMax')])
POINT_FRAME = Layout('NET_DVR_POINT_FRAME', [(n, 'i', 1) for n in ('xTop', 'yTop', 'xBottom', 'yBottom', 'bCounter')])
CRUISE_POINT = Layout('NET_DVR_CRUISE_POINT', [('PresetNum', 'B', 1), ('Dwell', 'B', 1), ('Speed', 'B', 1), ('Reserve', 'B', 1)])
CRUISE_RET = Layout('NET_DVR_CRUISE_RET', [('struCruisePoint', CRUISE_POINT, CRUISE_POINTS)])
CRUISE_PARA = Layout('NET_DVR_CRUISE_PARA', [
    ('dwSize', 'I', 1), ('byPresetNo', 'B', CRUISE_MAX_PRESET_NUMS), ('byCruiseSpeed', 'B', CRUISE_MAX_PRESET_NUMS),
    ('wDwellTime', 'H', CRUISE_MAX_PRESET_NUMS), ('byEnableThisCruise', 'B', 1), ('res', 's', 15)], sized=True)
PTZ_PROTOCOL = Layout('NET_DVR_PTZ_PROTOCOL', [('dwType', 'I', 1), ('byDescribe', 's', DESC_LEN)])
PTZCFG = Layout('NET_DVR_PTZCFG', [('dwSize', 'I', 1), ('struPtz', PTZ_PROTOCOL, PTZ_PROTOCOL_NUM),
                                   ('dwPtzNum', 'I', 1), ('byRes', 's', 8)], sized=True)
PRESET_NAME = Layout('NET_DVR_PRESET_NAME', [
    ('dwSize', 'I', 1), ('wPresetNum', 'H', 1), ('byRes1', 's', 2), ('byName', 's', NAME_LEN),
    ('wPanPos', 'H', 1), ('wTiltPos', 'H', 1), ('wZoomPos', 'H', 1), ('byRes', 's', 58)], sized=True)
PARKACTION = Layout('NET_DVR_PTZ_PARKACTION_CFG', [
    ('dwSize', 'I', 1), ('byEnable', 'B', 1), ('byOneTouchSwitch', 'B', 1), ('byRes1', 's', 2), ('dwParkTime', 'I', 1),
    ('wActionType', 'H', 1), ('wID', 'H', 1), ('byRes', 's', 128)], sized=True)
PTZ_POSITION = Layout('NET_DVR_PTZ_POSITION', [
    ('byEnable', 'B', 1), ('byRes1', 's', 3), ('byPtzPositionName', 's', NAME_LEN), ('struPtzPos', PTZPOS, 1), ('byRes2', 's', 40)])

LAYOUTS = {layout.name: layout for layout in (PTZPOS, PTZSCOPE, POINT_FRAME, CRUISE_POINT, CRUISE_RET, CRUISE_PARA,
                                              PTZ_PROTOCOL, PTZCFG, PRESET_NAME, PARKACTION, PTZ_POSITION)}


def blank(layout):
    """All-zero ABI value for ``layout`` with dwSize filled in (synthetic fixtures)."""
    raw = bytearray(layout.size)
    if layout.sized:
        struct.pack_into('<I', raw, 0, layout.size)
    return layout.decode(bytes(raw))


def bcd(value):
    """SDK position words are decimal digits in hex nibbles (0x1750 = 175.0 degrees)."""
    if type(value) is not int or not 0 <= value <= 0xFFFF:
        raise StructError('Position word out of range.')
    digits = [(value >> shift) & 15 for shift in (12, 8, 4, 0)]
    if any(d > 9 for d in digits):
        raise StructError('Position word is not BCD.')
    return digits[0] * 1000 + digits[1] * 100 + digits[2] * 10 + digits[3]


def to_bcd(tenths):
    if type(tenths) is not int or not 0 <= tenths <= BCD_MAX:
        raise StructError('Position tenths outside 0..9999.')
    return int('%04d' % tenths, 16)


def reserved_zero(values, *names):
    for name in names:
        if any(values[name]):
            raise StructError('Reserved bytes must be zero.')


def check_point_frame(values):
    """Official NET_DVR_POINT_FRAME: window scaled to 0..255, start before end."""
    POINT_FRAME.encode(values)
    for name in ('xTop', 'yTop', 'xBottom', 'yBottom'):
        if not 0 <= values[name] <= 255:
            raise StructError('3D zoom rectangle outside 0..255.')
    if values['xTop'] == values['xBottom'] or values['yTop'] == values['yBottom']:
        raise StructError('3D zoom rectangle is empty.')
    return values


def check_cruise_para(values):
    CRUISE_PARA.encode(values); reserved_zero(values, 'res')
    if values['byEnableThisCruise'] not in (0, 1):
        raise StructError('Cruise enable flag must be 0 or 1.')
    return values


def check_preset_name(values):
    PRESET_NAME.encode(values); reserved_zero(values, 'byRes1', 'byRes')
    if not 1 <= values['wPresetNum'] <= 300:
        raise StructError('Preset number outside 1..300.')
    name = values['byName'].split(b'\0', 1)
    if not name[0] or len(name) == 2 and any(name[1]):
        raise StructError('Preset name must be non-empty and NUL padded.')
    return values


def check_parkaction(values):
    PARKACTION.encode(values); reserved_zero(values, 'byRes1', 'byRes')
    if values['byEnable'] not in (0, 1) or values['byOneTouchSwitch'] not in (0, 1) or not 0 <= values['wActionType'] <= 8:
        raise StructError('Park action fields outside the documented values.')
    return values


def check_ptz_position(values):
    PTZ_POSITION.encode(values); reserved_zero(values, 'byRes1', 'byRes2')
    if values['byEnable'] not in (0, 1):
        raise StructError('Position enable flag must be 0 or 1.')
    for name in ('wPanPos', 'wTiltPos', 'wZoomPos'):
        bcd(values['struPtzPos'][name])
    return values


def position_view(values):
    """Readable PTZPOS/PTZSCOPE/PRESET_NAME positions in tenths of a degree/zoom step."""
    return {name: bcd(value) for name, value in values.items() if name.startswith('w') and name not in ('wAction', 'wPresetNum')}
