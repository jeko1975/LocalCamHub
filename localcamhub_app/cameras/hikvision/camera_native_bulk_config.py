# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Generic native GET/SET configuration codec for the remaining identifiers (bulk capture).

Never selected by production HTTP or the worker; it does not load the vendor SDK.

Every entry of camera_native_bulk_config_layouts was produced by
tools/bulk_config_capture.py from the ORIGINAL SDK (HCNetSDK V6.1.9.4) talking to a
loopback fake peer with synthetic data only. Two call paths are reproduced:

* ``dvr``: NET_DVR_GetDVRConfig / NET_DVR_SetDVRConfig. Request form (wire command,
  family word, channel placement), the one reply length the SDK accepted and its
  size word, the SDK-structure view of the reply and the SET serialization;
* ``std`` (XML mode only): NET_DVR_GetSTDConfig / NET_DVR_SetSTDConfig with
  NET_DVR_STD_CONFIG.byDataType = 1. The SDK tunnels one ISAPI request (0x1170xx,
  same block form as NET_DVR_STDXMLConfig) whose request line is reproduced from
  the measured template, sends lpXmlBuffer unchanged as the PUT body and copies the
  reply XML after its 12-byte descriptor into lpXmlBuffer. The structure mode
  (byDataType 0: XML <-> C structure conversion inside the SDK) is NOT reproduced;
* ``device``: NET_DVR_GetDeviceConfig / NET_DVR_SetDeviceConfig with one condition
  (dwCount 1). The condition structure (dwSize at 0, channel at 4) is serialized to
  the request tail as the SDK does; the reply body and the SET parameter structure
  are mapped byte for byte the same way.

Only rows whose checks matched the SDK on every synthetic input are generated
(index patterns, random bodies, all-0xFF, and for SETs dotted-IPv4 and IPv6 text
inputs). Field names are not public for most of these structures: views are raw
offset-based bytes. Field meaning, camera-side validation and physical effects are
NOT established. Reads of structures that may carry secrets (users, passwords,
keys, Wi-Fi, accounts, certificates, servers) need ``_allow_secret_bytes=True``;
every SET needs ``_allow_write=True`` (and ``_allow_secret_bytes=True`` for
secret-bearing structures). The flags are checked before any other argument.
No SET is ever retried; only a status-1, payload-free ACK counts as accepted.
"""
import hashlib
import ipaddress
import math
import random
import struct
from localcamhub_app.cameras.hikvision import camera_native as native
from localcamhub_app.cameras.sd_recordings import RecordingError


class BulkConfigError(RecordingError):
    """``outcome`` says what reached the device: not_sent, uncertain, acknowledged."""
    def __init__(self, message, *, outcome='not_sent', sdk_error=None):
        super().__init__(message)
        self.outcome = outcome
        self.sdk_error = sdk_error


class NotMeasured(BulkConfigError):
    """The wire form needed is not measured: refused before any I/O."""


class CommandNotSent(BulkConfigError):
    """The connection failed before the request left: the device was not changed by us."""


class CommandUncertain(BulkConfigError):
    """The request may have been applied. Re-read before any further attempt."""
    def __init__(self, message):
        super().__init__(message, outcome='uncertain')


class OptInRequired(PermissionError):
    """The private opt-in keyword was not exactly True."""


def _require(flag, keyword):
    if flag is not True:
        raise OptInRequired('Operazione protetta: serve %s=True esplicito.' % keyword)


def _send_once(device, packet):
    """Exactly one request on a fresh connection; never retried."""
    stage = 'connect'
    try:
        with device.wire() as wire:
            stage = 'send'
            wire.send(packet)
            stage = 'reply'
            return wire.frame()
    except native.NativeError:
        if stage == 'connect':
            raise CommandNotSent('Collegamento non riuscito: nessun comando inviato.') from None
        raise CommandUncertain('Esito del comando incerto: rileggere prima di riprovare.') from None


def _acknowledged(reply):
    _family, status, _command, body = reply
    if status != 1 or body:
        raise CommandUncertain('Conferma non misurata: rileggere prima di riprovare.')


def digest(data):
    return hashlib.sha256(bytes(data)).hexdigest()


def _sources(origin, step, length):
    return [origin + step * offset for offset in range(length)]


def ipv6_text(raw):
    """IPv6 text as the SDK writes it (not Python's ipaddress form). Rule measured by the
    maintenance capture on 352 addresses (camera_native_fn_getset.ipv6_text, 2026-11-30) and
    rechecked here on the bulk 'v6' rows: ``::ffff:a.b.c.d`` when the first 80 bits are zero
    and the next 16 are ffff; ``::a.b.c.d`` when the first 96 bits are zero and word 6 is
    not; otherwise lowercase hex words with the first longest run of two or more zero
    words written ``::``."""
    raw = bytes(raw)
    words = struct.unpack('!8H', raw)
    dotted = '%d.%d.%d.%d' % tuple(raw[12:16])
    if words[:5] == (0,) * 5 and words[5] == 0xffff:
        return '::ffff:' + dotted
    if words[:6] == (0,) * 6 and words[6] != 0:
        return '::' + dotted
    best = start = index = 0
    while index < 8:
        end = index
        while end < 8 and words[end] == 0:
            end += 1
        if end - index > best:
            best, start = end - index, index
        index = max(end, index + 1)
    if best < 2:
        return ':'.join('%x' % word for word in words)
    return ':'.join('%x' % w for w in words[:start]) + '::' + ':'.join('%x' % w for w in words[start + best:])


def apply_segments(segments, source, size, rules=()):
    """Copies ('w'), constants ('c'), IPv4/IPv6 text ('v4'/'v6') and zero-default rules.

    Same semantics as the maintenance capture's layouts (both measured on the SDK):
    a rule (start, length, origin, step, value_hex) writes ``value`` when every input
    byte feeding that copy is zero.
    """
    out = bytearray(size)
    for start, length, kind, origin, step in segments:
        if kind == 'c':
            out[start:start + length] = bytes((origin,)) * length
        elif kind == 'v4':
            text = '.'.join(str(source[k]) for k in _sources(origin, step, 4)).encode('ascii')
            out[start:start + length] = text.ljust(length, b'\0')[:length]
        elif kind == 'v6':
            text = ipv6_text(bytes(source[origin:origin + 16])).encode('ascii')
            out[start:start + length] = text.ljust(length, b'\0')[:length]
        else:
            out[start:start + length] = bytes(source[k] for k in _sources(origin, step, length))
    for start, length, origin, step, value in rules:
        if not any(source[k] for k in _sources(origin, step, length)):
            out[start:start + length] = bytes.fromhex(value)
    return bytes(out)

try:
    from localcamhub_app.cameras.hikvision.camera_native_bulk_config_layouts import GETS, SETS, STDS
except ImportError:  # pragma: no cover - only before the first capture
    GETS, SETS, STDS = {}, {}, {}
try:
    from localcamhub_app.cameras.hikvision.camera_native_bulk_config_layouts import ALL_LISTS
except ImportError:  # pragma: no cover - layouts generated before the eleventh pass
    ALL_LISTS = {}

FAMILY = 0x63000000
HEADERS = ('none', 'u32', 'u16', 'u32m4', 'z32', 'u16m4', 'u16m2')
SECRET_MARKERS = ('USER', 'PASSWORD', 'PASSWD', 'PSW', 'PWD', 'KEY', 'WIFI', 'WLAN', 'ACCOUNT', 'CERT', 'SERVER',
                  'EMAIL', 'DDNS', 'FTP', 'SNMP', 'SIP', 'CLOUD', 'EZVIZ', 'GBT28181', '28181', 'PRIVILEGE', 'PIN',
                  'ENCRYPT', 'SMS', 'QUESTION', 'PPPOE', 'RADIUS', 'LDAP', 'VPN', 'SECURITY', 'NETCFG',
                  'NETAPPCFG', 'DEVSERVER', 'PLATFORM', 'CENTER', 'AUTH', 'TOKEN', 'LOGIN', '3G', '4G', 'DIAL',
                  'MOBILE', 'SECRET', 'EHOME', 'ISUP', 'NFS', 'ISCSI', 'MAIL', 'AP_', 'ONVIF', 'RTSP', 'NAT',
                  'UPNP', 'PRIVACY', 'LOCK', 'SAFE')
STATUS_UNSUPPORTED = 13
STATUS_REFUSED = 2  # empty reply with status 2: SetSTDConfig FALSE, error ``status2_error`` (measured)
# Device status of an empty reply -> SDK error of the GET (GetDVRConfig and GetSTDConfig gave
# the same table on six identifiers, loopback bench 2026-11-28, statuses 0..64, 100, 255,
# 1000; the statuses the SDK reported with error 0 are left out). Status 14 -> 11 was also
# seen on a real camera (GET_CLOUD_URL_CAP / GET_CLOUD_CFG_CAP).
STATUS_ERRORS = {
    0: 9, 2: 2, 3: 1, 4: 2, 5: 13, 6: 6, 7: 4, 8: 15, 9: 16, 10: 16, 11: 20, 12: 19, 13: 23,
    14: 11, 15: 18, 16: 22, 17: 14, 18: 5, 19: 19, 20: 20, 21: 21, 22: 48, 23: 49, 24: 24, 25: 25,
    26: 26, 27: 27, 28: 28, 29: 29, 30: 47, 31: 52, 32: 28, 33: 29, 34: 55, 35: 55, 36: 56, 37: 54,
    38: 57, 40: 40, 41: 41, 42: 90, 43: 59, 44: 60, 45: 61, 46: 62, 47: 63, 48: 78, 49: 79, 50: 80,
    51: 81, 52: 82, 53: 83, 54: 86, 55: 55, 56: 56, 57: 91, 58: 58, 59: 59, 60: 92, 61: 93, 62: 94,
    63: 95, 64: 87, 255: 255, 1000: 1000,
}


def secret_bearing(name):
    """Conservative name rule: anything that may hold credentials, keys or account identities."""
    return any(marker in name for marker in SECRET_MARKERS)


def header_bytes(kind, size):
    """Size word the SDK required at offset 0 of the reply body (measured per identifier)."""
    if kind == 'u32':
        return struct.pack('!I', size)
    if kind == 'u32m4':
        return struct.pack('!I', size - 4)
    if kind == 'u16':
        return struct.pack('!H', size) + b'\0\0'
    if kind == 'u16m4':
        # Framed reply (GET_ROI_DETECT_NUM, ALARM_LINKAGE_CFG, SELFCHECK_RESULT; the frame the
        # maintenance session found on VCA GETs, 18d0ef8): BE16 = reply length - 4 at offset 0.
        return struct.pack('!H', size - 4)
    if kind == 'u16m2':
        # BE16 = reply length - 2 at offset 0 (thirteenth pass: frame variant tried on every open GET).
        return struct.pack('!H', size - 2)
    if kind == 'none':
        return b''
    if kind == 'z32':
        # Measured on GET_PRESET_NAME: the SDK accepts the reply only when its first
        # DWORD is zero (every single nonzero byte there gave error 6).
        return bytes(4)
    raise ValueError('Forma del prefisso non misurata.')


def synthetic_body(number, seed, size, header):
    """Deterministic synthetic wire body used by the capture and by the tests."""
    body = bytearray(random.Random('bulk:%d:%d' % (number, seed)).randbytes(size))
    prefix = header_bytes(header, size)
    body[:len(prefix)] = prefix
    return bytes(body)


BASE_KINDS = frozenset(('w', 'c', 'v4', 'v6'))


def _f32(value):
    """Round a Python float to IEEE single precision (overflow -> inf)."""
    try:
        return struct.unpack('<f', struct.pack('<f', value))[0]
    except OverflowError:
        return math.copysign(math.inf, value)


_SPACE = b' \t\n\v\f\r'
IPV4_FIELD = 16
IPV6_FIELD = 128


class _Open(Exception):
    """The scan would read past the end of the field (no NUL inside it)."""


def _at(text, index, open_end):
    if index < len(text):
        return text[index]
    if open_end:
        raise _Open()
    return 0


def _scan_int(text, index, open_end):
    """One ``%d`` conversion as measured: optional blanks and sign, then decimal digits.
    Returns (value, next index) or (None, index). More than nine digits is outside the
    compared domain (the SDK result depends on its overflow handling)."""
    while _at(text, index, open_end) in _SPACE:
        index += 1
    sign = 1
    if _at(text, index, open_end) in b'+-':
        sign = -1 if text[index] == 0x2d else 1
        index += 1
    begin = index
    while 0x30 <= _at(text, index, open_end) <= 0x39:
        index += 1
    if index == begin:
        return None, index
    if index - begin > 9:
        raise ValueError('Indirizzo testuale fuori dal dominio verificato.')
    return sign * int(text[begin:index]), index


def ipv4_text_value(field):
    """IPv4 text -> four octets, or None when the SDK writes zeros (measured on the bench:
    four '%d' parts separated by dots, each 0..255, blanks before a number and any
    trailing text allowed, decimal even with leading zeros). The SDK reads past a
    16-byte field without NUL: such a text is refused unless the outcome is already
    decided inside the field."""
    field = bytes(field[:IPV4_FIELD])
    open_end = 0 not in field
    text = field.split(b'\0', 1)[0]
    parts, index = [], 0
    try:
        for position in range(4):
            if position:
                if _at(text, index, open_end) != 0x2e:
                    return None
                index += 1
            value, index = _scan_int(text, index, open_end)
            if value is None or not 0 <= value <= 255:
                return None
            parts.append(value)
    except _Open:
        raise ValueError('Indirizzo testuale senza terminatore.') from None
    return bytes(parts)


_IPV6_CHARS = frozenset(b'0123456789abcdefABCDEF:.%')


def ipv6_text_value(field, length=IPV6_FIELD):
    """IPv6 text -> sixteen bytes. Measured: empty text and text with a character no
    IPv6 form can contain give zeros (None); plain RFC 4291 forms are converted. Mixed
    dotted forms, zone ids and other rejected texts are outside the compared domain."""
    field = bytes(field[:length])
    text = field.split(b'\0', 1)[0]
    if not text or not set(text) <= _IPV6_CHARS:
        return None
    if 0 not in field:
        raise ValueError('Indirizzo testuale senza terminatore.')
    if b'.' in text or b'%' in text:
        raise ValueError('Indirizzo IPv6 fuori dal dominio verificato.')
    try:
        return ipaddress.IPv6Address(text.decode('ascii')).packed
    except ValueError:
        raise ValueError('Indirizzo IPv6 fuori dal dominio verificato.') from None


def _int64(value):
    """C float-to-integer conversion through 64 bits: NaN, infinities and out-of-range -> 2**63."""
    if value != value or not -2 ** 63 <= value < 2 ** 63:
        return -2 ** 63
    return int(value)


def _f32_or_inf(value):
    try:
        return struct.unpack('<f', struct.pack('<f', value))[0]
    except OverflowError:
        return math.copysign(float('inf'), value)


def milli32(value, offset=0):
    """Float -> BE32 thousandths as the SDK writes it. Rule measured by the maintenance session on
    SET_CALIBRATION (camera_native_fn_getset.milli32, commit 18c2c4f; ties, negatives, NaN,
    infinities, overflows), copied here: x = float32(float32(value) + offset); w = the low 32 bits
    of int64(float32(x * 1000)); w + 1 when the low 32 bits of int64(float32(x * 10000)) - 10 w
    (unsigned 32-bit arithmetic) are >= 5. Checked again on SET_CAMERA_SETUPCFG (offset 360,
    2400 values one and three at a time, 2026-11-30)."""
    x = _f32_or_inf(_f32_or_inf(value) + offset) if offset else _f32_or_inf(value)
    w = _int64(_f32_or_inf(x * 1000.0)) & 0xFFFFFFFF
    if ((_int64(_f32_or_inf(x * 10000.0)) & 0xFFFFFFFF) - 10 * w) & 0xFFFFFFFF >= 5:
        w = (w + 1) & 0xFFFFFFFF
    return w


def _float_k(value, divisor):
    """Two-branch float -> BE16 conversion measured on VCA SETs (thresholds of 16 values
    found by bisection on the float32 bit pattern, 0.0035 .. 32.731): t = (int)(f * 10D)
    in single precision; t <= 65535 gives (t + 5) / 10 (rounded), a larger t gives
    (int)(f * D) in single precision (truncated). Negative, non-finite and results
    above 65535 were never compared: refused."""
    if not math.isfinite(value):
        raise ValueError('Valore decimale non valido.')
    scaled = _f32(value * (10 * divisor))
    if not math.isfinite(scaled) or scaled < 0:
        raise ValueError('Valore decimale fuori intervallo.')
    tenths = int(scaled)
    result = (tenths + 5) // 10 if tenths <= 0xffff else int(_f32(value * divisor))
    if not 0 <= result <= 0xffff:
        raise ValueError('Valore decimale fuori intervallo.')
    return result


def _string(source, origin, length):
    data = bytes(source[origin:origin + length])
    head = data.split(b'\0', 1)[0]
    return head + bytes(length - len(head))


def bitmap_list(source, origin, bits, length, base=0, counted=True, truncate=False):
    """Channel list the SDK builds from a wire bitmap (GET, measured 2026-11-28): LE32
    count of set bits, then each set bit's index (bit b of byte j is index 8*j + b) as
    LE32 in ascending order, plus ``base`` (0, or 1 for 'blist1'), then 0xFFFFFFFF to
    fill ``length`` bytes ('blistn' / 'blistn1': no count word). More set bits than
    entries was never compared: ValueError."""
    found = [8 * j + b + base for j in range(bits // 8) for b in range(8) if source[origin + j] >> b & 1]
    capacity = (length - 4 * counted) // 4
    if len(found) > capacity:
        if not truncate:
            raise ValueError('Elenco di canali oltre la capienza misurata.')
        # 'blistt' / 'blistt1' (GET_RULECFG_V42, measured): the first ``capacity`` set bits
        # are listed and the count is the capacity.
        found = found[:capacity]
    entries = struct.pack('<%dI' % capacity, *(found + [0xffffffff] * (capacity - len(found))))
    return struct.pack('<I', len(found)) + entries if counted else entries


def flag_list(source, origin, flags, length, base=1):
    """Channel list the SDK builds from a flag-byte array without a count word
    (GET_WORK_STATUS_V50, measured 2026-11-30): for each of the ``flags`` bytes equal to 1
    (other values are ignored) its index + ``base`` as LE32, ascending, then 0xFFFFFFFF to
    fill ``length`` bytes ('flist1'). More flags than entries was never compared: ValueError."""
    found = [k + base for k in range(flags) if source[origin + k] == 1]
    capacity = length // 4
    if len(found) > capacity:
        raise ValueError('Elenco oltre la capienza misurata.')
    return struct.pack('<%dI' % capacity, *(found + [0xffffffff] * (capacity - len(found))))


def flag_pairs(source, origin, step, length):
    """Pair list the SDK builds from a flag-byte array (GET_ALARMINCFG_V40, measured
    2026-11-28): LE32 count, then for each flag byte equal to 1 (other values are
    ignored) the pair (flag index + 1, byte ``second + index``) as two LE32, ascending,
    then 0xFFFFFFFF to fill ``length`` bytes. ``step`` = [flags, second]."""
    flags, second = step
    found = [(k + 1, source[second + k]) for k in range(flags) if source[origin + k] == 1]
    capacity = (length - 4) // 8
    if len(found) > capacity:
        raise ValueError('Elenco oltre la capienza misurata.')
    words = [w for pair in found for w in pair] + [0xffffffff] * (2 * (capacity - len(found)))
    return struct.pack('<%dI' % (1 + 2 * capacity), len(found), *words)


def apply(segments, source, size, rules=()):
    """apply_segments plus the conversions measured on this bench.

    'wc'/'orw' (SET): BE word constant, then structure byte ``origin`` shifted by
    ``step`` OR-ed into the BE word of ``length`` bytes; 'f16'/'f32' (GET): float32 LE = wire BE16/BE32 at ``origin`` divided by ``step``
    (double division rounded to float32); 'f16a'/'f32a' (GET): the same plus an offset,
    ``step`` = [divisor, offset]; 'bit' (GET): one byte = bit ``step`` of
    wire byte ``origin``; 'f16r'/'f16t' (SET): wire BE16 = float32 LE at ``origin``
    times ``step``, rounded / truncated (ValueError outside 0..65535 or not finite:
    those inputs were never compared); 'pack' (SET): wire bit ``step`` = 1 when
    structure byte ``origin`` is nonzero; 'or': constant bits of a packed byte.
    Value-dependent kinds measured by the second pass (value sweeps):
    'z': string copy, NUL and every byte after it in the field written as zero;
    'a4' (SET): IPv4 text at ``origin`` -> four wire bytes (``step`` 1: octets
    reversed, 0: in order; zeros when the SDK rejects the text); 'a6': IPv6 text ->
    16 bytes; 'bl'/'b1' (SET): wire bit ``step`` = lowest bit of / equality to 1 of
    structure byte ``origin``; 't': one byte through a 256-entry table (``step``, hex);
    'g16'/'g32'/'g16s'/'g32s' (GET): float32 = wire BE16/BE32 (unsigned/signed) / ``step``
    computed as float32(value) / float32(step) in single precision.
    Sixteenth pass: 'pt16'/'rc16' (SET): clamped LE16 point / rectangle -> BE16 (see below).
    Seventeenth pass: 'ilist' (SET): LE32 index list -> wire bitmap (see below).
    Nineteenth pass: 'xor': source bytes XOR a measured constant per byte (see below).
    Third pass: 'f16k' (SET) two-branch float rule (see _float_k); 'f32t'/'f32r' (SET)
    BE32 = float32 * ``step`` truncated / rounded in single precision; 'tor': cell |=
    table[structure byte ``origin``] (``step`` = 256-entry table, hex); 'sbd'/'sba': BE word
    built source by source (descending / ascending ``origin``): bit ``step`` cleared, then
    the byte shifted by ``step`` OR-ed in.
    Seventh pass: 'blist' (GET): wire bitmap of ``step`` bits at ``origin`` (lowest bit
    of each byte first) -> LE32 number of set bits, then their indices (from 0, LE32,
    ascending; 'blist1': from 1), then 0xFFFFFFFF up to ``length`` bytes (see bitmap_list);
    'fpair' (GET): flag bytes equal to 1 -> LE32 count and (index + 1, second byte) pairs
    (see flag_pairs); 'gate' (GET, applied last): the cells stay zero unless wire byte
    ``origin`` equals ``step``; 'cgate' (GET, applied last): the cells stay zero unless
    wire byte ``origin`` (a count) is above ``step`` (the record index); 'union' (GET):
    wire byte ``origin`` selects one of the measured whole views in ``step``.
    """
    for start, length, kind, origin, step in segments:
        if kind == 'union':
            # Measured union (GET_PLAY_INFO): wire byte ``origin`` selects a whole view;
            # ``step`` = {value: [segments, rules]}; other values use the remaining segments.
            variant = step.get(str(source[origin]))
            if variant is not None:
                return apply(variant[0], source, size, variant[1])
            segments = [s for s in segments if s[2] != 'union']
            break
    out = bytearray(apply_segments([s for s in segments if s[2] in BASE_KINDS], source, size, rules))
    for start, length, kind, origin, step in segments:
        if kind in BASE_KINDS:
            continue
        if kind == 'f16':
            out[start:start + 4] = struct.pack('<f', struct.unpack_from('!H', source, origin)[0] / step)
        elif kind == 'f32':
            out[start:start + 4] = struct.pack('<f', struct.unpack_from('!I', source, origin)[0] / step)
        elif kind in ('f16a', 'f32a'):
            # Affine float (GET_CAMERA_SETUPCFG, measured): float32 of the unsigned BE16/BE32
            # wire word / divisor + offset, computed in double precision; ``step`` = [divisor, offset].
            divisor, offset = step
            word = struct.unpack_from('!H' if kind == 'f16a' else '!I', source, origin)[0]
            out[start:start + 4] = struct.pack('<f', word / divisor + offset)
        elif kind in ('g16', 'g32', 'g16s', 'g32s'):
            form = {'g16': '!H', 'g32': '!I', 'g16s': '!h', 'g32s': '!i'}[kind]
            value = _f32(_f32(struct.unpack_from(form, source, origin)[0]) / _f32(step))
            out[start:start + 4] = struct.pack('<f', value)
        elif kind == 'z':
            out[start:start + length] = _string(source, origin, length)
        elif kind == 'a4':
            value = ipv4_text_value(source[origin:origin + IPV4_FIELD])
            value = bytes(4) if value is None else value[::-1] if step == 1 else value
            out[start:start + 4] = value
        elif kind == 'a6':
            value = ipv6_text_value(source[origin:origin + IPV6_FIELD])
            out[start:start + 16] = bytes(16) if value is None else value[::-1] if step == 1 else value
        elif kind == 't':
            out[start] = bytes.fromhex(step)[source[origin]]
        elif kind == 'bit':
            out[start] = (source[origin] >> step) & 1
        elif kind in ('f16r', 'f16t', 'f32r', 'f32t'):
            # Single-precision arithmetic, as measured: 0.0155f * 1000 -> 15.5 -> 16.
            value = _f32(struct.unpack_from('<f', source, origin)[0] * step)
            if not math.isfinite(value):
                raise ValueError('Valore decimale non valido.')
            value = int(_f32(value + .5)) if kind[-1] == 'r' else int(value)
            if not 0 <= value <= (0xffff if kind.startswith('f16') else 0xffffffff):
                raise ValueError('Valore decimale fuori intervallo.')
            struct.pack_into('!H' if kind.startswith('f16') else '!I', out, start, value)
        elif kind == 'f16k':
            out[start:start + 2] = struct.pack('!H', _float_k(struct.unpack_from('<f', source, origin)[0], step))
        elif kind == 'm32a':
            # SET of a GET 'f32a' field: BE32 = milli32(float LE at ``origin`` + ``step``).
            struct.pack_into('!I', out, start, milli32(struct.unpack_from('<f', source, origin)[0], step))
        elif kind == 'orsh':
            # Twenty-first pass (SET_USERCFG rights, measured): BE word of ``length`` bytes =
            # OR of each LE32 at ``origin`` shifted left by ``shift``, ``step`` = [[origin, shift], ...].
            word = 0
            for source_at, shift in step:
                word |= struct.unpack_from('<I', source, source_at)[0] << shift
            out[start:start + length] = (word & ((1 << 8 * length) - 1)).to_bytes(length, 'big')
        elif kind == 'xor':
            # Nineteenth pass (USER_RIGHT_CFG, measured): byte i = source byte ``origin`` + i
            # XOR byte i of ``step`` (hex); the SDK's user and password fields go through
            # the constant cycle 73 8B 55 44.
            key = bytes.fromhex(step)
            out[start:start + length] = bytes(source[origin + i] ^ key[i] for i in range(length))
        elif kind == 'pt16':
            # Sixteenth pass (SET_PICCFG, measured): LE16 point (x, y) at ``origin`` -> BE16
            # pair with x <= W and y <= H, ``step`` = [W, H].
            x, y = struct.unpack_from('<HH', source, origin)
            struct.pack_into('!HH', out, start, min(x, step[0]), min(y, step[1]))
        elif kind == 'rc16':
            # The same for an LE16 rectangle (x, y, w, h): the size is clamped to what is
            # left of the W x H frame after the clamped origin.
            x, y, w, h = struct.unpack_from('<HHHH', source, origin)
            x, y = min(x, step[0]), min(y, step[1])
            struct.pack_into('!HHHH', out, start, x, y, min(w, step[0] - x), min(h, step[1] - y))
        elif kind == 'ilist':
            # Seventeenth pass (SET_PICCFG_V40, measured): LE32 indices from ``origin`` up to the
            # first 0xFFFFFFFF (at most ``capacity``) set their bit (lowest bit of each byte
            # first) in a wire bitmap of ``length`` bytes; indices >= ``limit`` are skipped;
            # a nonzero ``gate`` byte clears the whole bitmap, except 1, which the SDK refused
            # (error 17) and is refused here before any I/O. ``step`` = [capacity, limit, gate].
            # Eighteenth pass (SET_JPEG_CAPTURE_CFG_V40): an optional fourth item ``first`` (1
            # there) is the index of bit 0; indices below it are skipped too.
            capacity, limit, gate = step[:3]
            first = step[3] if len(step) > 3 else 0
            if gate is not None and source[gate] == 1:
                raise ValueError('Valore non misurato.')
            bitmap = bytearray(length)
            if gate is None or not source[gate]:
                for i in range(capacity):
                    value = struct.unpack_from('<I', source, origin + 4 * i)[0]
                    if value == 0xFFFFFFFF:
                        break
                    if first <= value < limit + first:
                        bitmap[(value - first) // 8] |= 1 << ((value - first) % 8)
            out[start:start + length] = bitmap
        elif kind == 'or':
            out[start] = origin
        elif kind == 'wc':
            out[start:start + length] = origin.to_bytes(length, 'big')
        elif kind == 'fpair':
            out[start:start + length] = flag_pairs(source, origin, step, length)
        elif kind == 'flist1':
            out[start:start + length] = flag_list(source, origin, step, length)
        elif kind in ('blist', 'blist1', 'blistn', 'blistn1', 'blistt', 'blistt1'):
            out[start:start + length] = bitmap_list(source, origin, step, length, 1 if kind.endswith('1') else 0,
                                                    counted=not kind.startswith('blistn'), truncate=kind.startswith('blistt'))
        elif kind not in ('pack', 'orw', 'bl', 'b1', 'tor', 'sba', 'sbd', 'gate', 'cgate', 'union', 'x', 'cumlists'):  # 'x' (unmapped) only occurs in rows that are never generated
            raise ValueError('Segmento non misurato.')
    for start, length, kind, origin, step in segments:
        if kind == 'tor':
            out[start] |= bytes.fromhex(step)[source[origin]]
        elif kind == 'pack' and source[origin]:
            out[start] |= 1 << step
        elif kind == 'bl' and source[origin] & 1:
            out[start] |= 1 << step
        elif kind == 'b1' and source[origin] == 1:
            out[start] |= 1 << step
        elif kind == 'orw':
            # Measured: the SDK ORs a structure byte shifted by ``step`` into a BE word.
            word = int.from_bytes(out[start:start + length], 'big') | ((source[origin] << step) & ((1 << 8 * length) - 1))
            out[start:start + length] = word.to_bytes(length, 'big')
    words = {}
    for segment in segments:
        if segment[2] in ('sba', 'sbd'):
            words.setdefault((segment[0], segment[1], segment[2]), []).append(segment)
    for (start, length, kind), items in words.items():
        # Measured (8 random structures): bit ``step`` of the BE word is cleared, then the
        # whole structure byte shifted by ``step`` is OR-ed in, one source after the
        # other, by descending ('sbd') or ascending ('sba') structure offset.
        word = int.from_bytes(out[start:start + length], 'big'); limit = (1 << 8 * length) - 1
        for _s, _n, _k, origin, step in sorted(items, key=lambda s: s[3], reverse=kind == 'sbd'):
            word = ((word & ~(1 << step)) | (source[origin] << step)) & limit
        out[start:start + length] = word.to_bytes(length, 'big')
    for start, length, kind, origin, step in segments:
        if kind == 'gate' and source[origin] != step:
            # Measured union (GET_PLAY_INFO): the cells are written only when wire byte
            # ``origin`` holds ``step``; otherwise the SDK leaves them zero.
            out[start:start + length] = bytes(length)
        elif kind == 'cgate' and source[origin] <= step:
            # Measured counted list (GET_PLAYLIST): record ``step`` is written only when the
            # count byte ``origin`` is above its index; otherwise the SDK leaves it zero.
            out[start:start + length] = bytes(length)
    for start, length, kind, origin, step in segments:
        if kind == 'cumlists':
            cumulative_lists(out, source, start, origin, step)
    return bytes(out)


def cumulative_lists(out, source, start, origin, step):
    """Eighteenth pass (GET_JPEG_CAPTURE_CFG_V40, measured): ``count`` wire bitmaps of
    ``bits`` bits, ``wire_stride`` bytes apart from ``origin``, become lists of LE32 indices
    from 1, one region of ``list_bytes`` per bitmap, ``stride`` bytes apart from ``start``.
    Every region is first filled with 0xFF; then each list is written from its region's
    start shifted by 4 bytes per index written before it in its group (a group starts at
    each bitmap number in ``groups``), so a list can run into the regions after it. An
    index past the end of the structure (the SDK writes past the caller's buffer there)
    is refused. ``step`` = [count, stride, list_bytes, bits, wire_stride, groups]."""
    count, stride, list_bytes, bits, wire_stride, groups = step
    for i in range(count):
        out[start + stride * i:start + stride * i + list_bytes] = b'\xff' * list_bytes
    shift = 0
    for i in range(count):
        if i in groups:
            shift = 0
        position = start + stride * i + shift
        bitmap = source[origin + wire_stride * i:origin + wire_stride * i + (bits + 7) // 8]
        for k in range(bits):
            if bitmap[k // 8] >> (k % 8) & 1:
                if position + 4 > len(out):
                    raise ValueError('Elenco oltre la struttura.')
                struct.pack_into('<I', out, position, k + 1)
                position += 4; shift += 4


def _fixed(data, fixed):
    data = bytearray(data)
    for offset, value in fixed:
        value = bytes.fromhex(value) if isinstance(value, str) else bytes(value)
        data[offset:offset + len(value)] = value
    return bytes(data)


def union_arm_body(gate, value, seed, size, fixed=()):
    """Check body of one arm of a 'union' view (capture and tests): random bytes, the
    fixed header, the selector byte ``gate`` at ``value``."""
    body = bytearray(_fixed(random.Random('unionarm:%d:%d:%d' % (gate, value, seed)).randbytes(size), fixed))
    body[gate] = value
    return bytes(body)


def synthetic_input(number, label, size, fixed=()):
    """Deterministic SET/condition check inputs: randomN, ones, v4text0/4, v6text.

    The text inputs put a valid dotted IPv4 (every 8 bytes, two alignments) or IPv6
    ("::9", every 4 bytes) string at each 4-aligned offset, so that a text field the
    SDK converts to binary on the wire is exercised by the check.
    """
    if label.startswith('random'):
        data = random.Random('bulkset:%d:%s' % (number, label[6:])).randbytes(size)
    elif label == 'ones':
        data = b'\xff' * size
    elif label in ('v4text0', 'v4text4'):
        unit = b'9.8.7.6\0'
        data = (unit[4:] + unit * (size // 8 + 2) if label == 'v4text4' else unit * (size // 8 + 2))[:size]
    elif label == 'v6text':
        data = (b'::9\0' * (size // 4 + 1))[:size]
    elif label == 'zero':
        data = bytes(size)
    elif label.startswith('float'):
        # Valid floats in every 4-aligned word: (offset/4 % 50 + 5 + offset % 7 / 10) / D.
        divisor = int(label[5:]); data = bytearray(size)
        for offset in range(0, size - 3, 4):
            struct.pack_into('<f', data, offset, ((offset // 4) % 50 + 5 + (offset % 7) / 10) / divisor)
        data = bytes(data)
    else:
        raise ValueError('Etichetta di prova sconosciuta.')
    return _fixed(data, fixed)


def default_condition(size, channel):
    """Condition as measured on the bench: a 4-byte condition is the LE32 channel itself;
    a larger one is LE32 dwSize, LE32 channel, zeros."""
    data = bytearray(size)
    if size == 4:
        struct.pack_into('<I', data, 0, channel)
    elif size >= 8:
        struct.pack_into('<II', data, 0, size, channel)
    elif size:
        struct.pack_into('<I', data, 0, size)
    return bytes(data)


def condition_fixed(size):
    """Bytes of a condition the capture keeps fixed: the dwSize word, when there is one."""
    return [(0, struct.pack('<I', size).hex())] if size >= 8 else []


def condition_channel(cond):
    return struct.unpack_from('<I', cond, 0 if len(cond) == 4 else 4)[0]


def _channel(value):
    if type(value) is not int or not 0 <= value <= 0xffffffff:
        raise ValueError('Canale non valido.')
    return value


def _packet(device, spec, tail, header_channel):
    packet = bytearray(device.command(spec['wire'], tail))
    struct.pack_into('!I', packet, 4, spec['family'])
    if header_channel is not None:
        struct.pack_into('!H', packet, 30, header_channel & 0xffff)
    return bytes(packet)


def _condition(spec, channel, cond):
    if cond is None:
        return default_condition(spec['cond_size'], _channel(channel))
    if type(cond) is not bytes or len(cond) != spec['cond_size'] or _fixed(cond, condition_fixed(len(cond))) != cond:
        raise ValueError('Condizione di dimensione non valida.')
    return cond


def _header_channel(spec, channel, cond):
    form = spec.get('header_channel', 'none')
    if form == 'none':
        return None
    if form == 'cond':
        return condition_channel(cond)
    return channel


def request(device, spec, channel=1, body=b'', cond=None):
    """Packet in the measured request form (tail, size, command, family, bytes 30:32)."""
    if spec['path'] == 'device':
        cond = _condition(spec, channel, cond)
        if 'serialize' in spec:
            tail = body
        else:
            # Empty condition (measured: non-NULL buffer of size 0): a constant tail.
            tail = bytes.fromhex(spec['tail_const']) if spec.get('tail_const') is not None else \
                apply(spec['cond_serialize'], cond, spec['tail_size'])
        return _packet(device, spec, tail, _header_channel(spec, channel, cond))
    channel = _channel(channel)
    if spec['channel'] == 'tail_at':
        # Constant block with the channel as BE32 at one offset (measured for channels 1, 2, 13).
        block = bytearray(bytes.fromhex(spec['tail_template']))
        struct.pack_into('!I', block, spec['channel_offset'], channel)
        return _packet(device, spec, bytes(block) + body, None)
    tail = (struct.pack('!I', channel) if spec['channel'] in ('tail_be32', 'header_and_tail_be32') else b'') + body
    return _packet(device, spec, tail, channel if spec['channel'] in ('header', 'header_and_tail_be32') else None)


def validated_other(data, validated, fixed):
    """Check input of the capture: ``data`` with each validated byte at another accepted
    value (the middle one of the accepted values other than the base value)."""
    base = {int(k): bytes.fromhex(v)[0] for k, v in fixed}
    other = bytearray(data)
    for offset, table in sorted((int(k), v) for k, v in validated.items()):
        accepted = [value for value in range(256) if table[value] == '1' and value != base.get(offset)]
        if accepted:
            other[offset] = accepted[len(accepted) // 2]
    return bytes(other)


def check_validated(spec, data):
    """Refuse an input whose validated byte holds a value the SDK refused (measured
    acceptance table per byte: the SDK sent nothing or returned FALSE for it)."""
    gates = spec.get('validated_gate', {})
    for offset, table in spec.get('validated', {}).items():
        gate = gates.get(offset)
        if gate is not None and data[gate[0]] <= gate[1]:
            continue  # byte of a record beyond the count: not validated by the SDK (measured)
        if table[data[offset]] != '1':
            raise BulkConfigError('Valore non accettato dall\'SDK nel byte %d.' % offset)


def _header_ok(spec, body):
    """Measured size-word rule: 'equal' (default) the word must be the reply length;
    'nonzero' the SDK accepted other nonzero words with the same structure and refused 0
    (tools/bulk_config_capture.py remeasure, after a real camera sent another value);
    'lead_nonzero' (no size word): the SDK refused a reply whose first DWORD is zero."""
    prefix = header_bytes(spec['header'], spec['wire_size'])
    head = bytes(body[:len(prefix)])
    if spec.get('header_rule') == 'nonzero':
        return any(head)
    if spec.get('header_rule') == 'lead_nonzero':
        return head == prefix and any(body[:4])
    return head == prefix


def _status_error(status, body):
    """Empty non-success reply -> the SDK error the GET returns (measured table)."""
    if status != 1 and not body and status in STATUS_ERRORS:
        raise BulkConfigError('La telecamera ha rifiutato la lettura (stato %d, errore SDK %d).' % (status, STATUS_ERRORS[status]),
                              outcome='acknowledged', sdk_error=STATUS_ERRORS[status])


def sdk_view(number, body):
    """Wire reply body -> the SDK structure bytes the GET call would return."""
    spec = GETS.get(number)
    if spec is None:
        raise NotMeasured('Struttura non misurata sull\'SDK.')
    if type(body) not in (bytes, bytearray) or len(body) != spec['wire_size'] or not _header_ok(spec, body):
        raise BulkConfigError('Formato della risposta non verificato.')
    check_validated(spec, body)
    return apply(spec['view'], bytes(body), spec['abi_size'], spec.get('view_rules', ()))


INVERTIBLE = frozenset(('c', 'w', 'blist', 'blist1', 'blistn', 'blistn1', 'fpair'))  # not 'blistt': truncation loses bits


def invert_view(view, abi, wire_size, const_wire):
    """Wire body whose GET view is ``abi`` (SET = inverse of a verified GET, measured
    2026-11-30 on SET_ALARMINCFG_V40): the bytes the view does not read hold the SDK's
    constants (``const_wire``); copies are written back; bitmap lists set the bits of
    their entries; flag-pair lists write flag 1 and the second byte of each pair, 0 for
    the other flags. Raises ValueError for a segment kind it cannot invert or a list
    the GET could not have produced."""
    out = bytearray(bytes.fromhex(const_wire))
    if len(out) != wire_size:
        raise ValueError('Profilo di inversione non valido.')
    for start, length, kind, origin, step in view:
        if kind not in INVERTIBLE:
            raise ValueError('Segmento non invertibile.')
        if kind == 'w':
            for k in range(length):
                out[origin + k * step] = abi[start + k]
        elif kind in ('blist', 'blist1', 'blistn', 'blistn1'):
            base = 1 if kind.endswith('1') else 0
            counted = not kind.startswith('blistn')
            words = struct.unpack_from('<%dI' % (length // 4), abi, start)
            entries = words[1:1 + words[0]] if counted else [w for w in words if w != 0xffffffff]
            out[origin:origin + step // 8] = bytes(step // 8)
            for entry in entries:
                index = entry - base
                if not 0 <= index < step:
                    raise ValueError('Canale fuori dalla bitmap misurata.')
                out[origin + index // 8] |= 1 << (index % 8)
        elif kind == 'fpair':
            flags, second = step
            count = struct.unpack_from('<I', abi, start)[0]
            out[origin:origin + flags] = bytes(flags)
            out[second:second + flags] = bytes(flags)
            for k in range(count):
                index, value = struct.unpack_from('<2I', abi, start + 4 + 8 * k)
                if not 1 <= index <= flags or value > 0xff:
                    raise ValueError('Coppia fuori dal campo misurato.')
                out[origin + index - 1] = 1
                out[second + index - 1] = value
    return bytes(out)


def inverse_reads_back(view, rules, body, abi, dwsize=False):
    """The GET view of ``body`` is ``abi`` (with ``dwsize``: except the dwSize word, which
    the GET view leaves 0 and the SET structure carries)."""
    back = apply(view, body, len(abi), rules)
    if dwsize:
        return abi[:4] == struct.pack('<I', len(abi)) and back[4:] == abi[4:]
    return back == abi


SENTINEL = 0xFFFFFFFF


def sentinel_input(number, label, size, fixed, offsets):
    """Check input of a terminated list (capture and tests): synthetic input ``label`` with the
    LE32 fields at ``offsets`` set to 0xFFFFFFFF."""
    data = bytearray(synthetic_input(number, label, size, fixed))
    for offset in offsets:
        struct.pack_into('<I', data, offset, SENTINEL)
    return bytes(data)


def wire_body(number, abi, cond=None, channel=1):
    """SDK structure bytes -> wire SET tail as the SDK serializes it.

    ``dvr`` path: the channel prefix is excluded (added by ``request``); ``device``
    path: the whole tail, from the condition followed by the parameter structure.
    """
    spec = SETS.get(number)
    if spec is None:
        raise NotMeasured('Serializzazione non misurata sull\'SDK.')
    if type(abi) is not bytes or len(abi) != spec['abi_size']:
        raise ValueError('Struttura SDK di dimensione non valida.')
    source = abi
    if spec['path'] == 'device':
        source = _condition(spec, channel, cond) + abi
    if spec.get('validated'):
        try:
            check_validated(spec, source)
        except BulkConfigError as error:
            raise ValueError(str(error)) from None
    if spec.get('inverse_view') is not None:
        # The structure must be one the verified GET view produces from the built wire:
        # anything else was never compared with the SDK.
        body = invert_view(spec['inverse_view'], abi, spec['body_size'], spec['const_wire'])
        if not inverse_reads_back(spec['inverse_view'], spec.get('inverse_rules', ()), body, abi, spec.get('inverse_dwsize')):
            raise ValueError("Struttura non prodotta da una lettura: non confrontata con l'SDK.")
        return body
    body = apply(spec['serialize'], source, spec['body_size'], spec.get('serialize_rules', ()))
    if spec.get('tlist'):
        # Terminated list (SET_ALARM_RELATE, measured): the LE32 entries from ``origin`` are sent
        # up to the first 0xFFFFFFFF, their number as a BE32 at ``count_at``.
        t = spec['tlist']
        count = next((i for i in range(t['max']) if struct.unpack_from('<I', source, t['origin'] + 4 * i)[0] == SENTINEL), t['max'])
        body = bytearray(body[:t['entries_at'] + 4 * count])
        struct.pack_into('!I', body, t['count_at'], count)
        body = bytes(body)
    return body


def read(device, number, channel=1, *, cond=None, _allow_secret_bytes=False):
    """One GET; returns the SDK-structure bytes. No retry, fail closed on shape."""
    spec = GETS.get(number)
    if spec is None:
        raise NotMeasured('Comando non misurato sull\'SDK: nessuna lettura inviata.')
    if secret_bearing(spec['name']) and _allow_secret_bytes is not True:
        raise OptInRequired('Struttura con possibili segreti: serve _allow_secret_bytes=True esplicito.')
    _login_gate(spec, device)
    _login_require(spec, device)
    packet = request(device, spec, channel, cond=cond)
    with device.wire() as wire:
        wire.send(packet)
        _family, status, _command, body = wire.frame()
    if status == STATUS_UNSUPPORTED and not body and spec.get('status13_error') is not None:
        raise BulkConfigError('Comando non supportato dalla telecamera (errore SDK %d).' % spec['status13_error'],
                               outcome='acknowledged', sdk_error=spec['status13_error'])
    _status_error(status, body)
    if status != 1:
        raise BulkConfigError('Lettura non confermata dalla telecamera.')
    if not body:
        raise BulkConfigError('Risposta vuota della telecamera.', outcome='acknowledged', sdk_error=spec.get('empty_error'))
    return sdk_view(number, body)


def count_words(body, capacity):
    """dwCount 0xFFFFFFFF list in the count-word form (GET_ALARMIN_STATUS / ALARMOUT_STATUS
    under login bit 5 of byte 65, measured 2026-11-30): reply BE32 n then n BE32 words ->
    LE32 n, the n words as LE32, zeros up to ``capacity`` entries. A body shorter than its
    count reads as if zero-padded (measured at 1, 3, 5, 8 and 15 bytes); bytes after the
    n words are ignored; n above ``capacity`` is SDK error 43."""
    if type(body) not in (bytes, bytearray):
        raise BulkConfigError('Formato della risposta non verificato.')
    padded = bytes(body) + bytes(max(0, 4 - len(body)))
    count = struct.unpack_from('>I', padded)[0]
    if count > capacity:
        raise BulkConfigError('Elenco oltre la capienza misurata (errore SDK 43).', outcome='acknowledged', sdk_error=43)
    words = bytes(body[4:4 + 4 * count]); words += bytes(4 * count - len(words))
    values = struct.unpack('>%dI' % count, words)
    return struct.pack('<%dI' % (1 + capacity), count, *(values + (0,) * (capacity - count)))


COUNT_WORD_LABELS = ('empty', 'n3', 'n3_tail', 'full', 'over', 'short8', 'short15', 'len1', 'len3', 'len5')


def count_word_input(number, label, capacity):
    """Check bodies of the count-word lists (capture and tests): random BE32 words from a
    seed of the identifier."""
    rng = random.Random('allwords:%d' % number)
    words = [rng.getrandbits(32) for _ in range(capacity + 1)]
    body = {'empty': b'', 'n3': struct.pack('>4I', 3, *words[:3]),
            'full': struct.pack('>%dI' % (capacity + 1), capacity, *words[:capacity]),
            'over': struct.pack('>%dI' % (capacity + 2), capacity + 1, *words[:capacity + 1]),
            'short8': struct.pack('>2I', 3, words[0]), 'len1': bytes(1), 'len3': bytes(3), 'len5': bytes(5)}
    body['n3_tail'] = body['n3'] + bytes(range(40))
    body['short15'] = body['n3'][:15]
    return body[label]


def read_all_list(device, number):
    """One dwCount 0xFFFFFFFF list GET in a measured form (``ALL_LISTS``). The form depends
    on the login: it is read only when the login reply has the measured bit; otherwise the
    SDK uses another, unmeasured exchange and nothing is sent."""
    spec = ALL_LISTS.get(number)
    if spec is None:
        raise NotMeasured('Elenco non misurato sull\'SDK: nessuna lettura inviata.')
    gate = spec['login_require']
    info = getattr(device, 'login_info', None)
    if type(info) not in (bytes, bytearray) or len(info) <= gate['byte']:
        raise BulkConfigError('Serve il corpo della risposta di accesso (login_info) per questa lettura.')
    if not info[gate['byte']] >> gate['bit'] & 1:
        raise NotMeasured("Con questo accesso l'SDK usa un altro scambio, non misurato: nessun invio.")
    packet = _packet(device, spec, bytes.fromhex(spec['tail_const']), None)
    with device.wire() as wire:
        wire.send(packet)
        _family, status, _command, body = wire.frame()
    _status_error(status, body)
    if status != 1:
        raise BulkConfigError('Lettura non confermata dalla telecamera.')
    return count_words(body, spec['capacity'])


def _login_require(spec, device):
    """GETs measured only under a login whose reply has one bit set (GET_ALARMIN_PARAM_V50:
    bit 7 of byte 95 -> another request, measured; the plain-login form is not): refused before
    any I/O without that bit or without the login reply body."""
    need = spec.get('login_require')
    if not need:
        return
    info = getattr(device, 'login_info', None)
    if type(info) not in (bytes, bytearray) or len(info) <= need['byte']:
        raise BulkConfigError('Serve il corpo della risposta di accesso (login_info) per questo comando.')
    if not info[need['byte']] >> need['bit'] & 1:
        raise NotMeasured("Con questo accesso l'SDK usa un'altra forma, non misurata: nessun invio.")


def _login_gate(spec, device):
    """Forms the SDK changes under some logins (measured 2026-11-30): SETs whose tail changes
    with bit 7 of byte 86 of the second login reply (tools/bulk_config_capture.py
    login-gates), GET_AID_RULECFG_V41, which sends another command with bit 3 of byte 64
    (GET_LOGIN_GATES). With the bit set the SDK sends an unmeasured form. Refused before any
    I/O; without the login reply body the bit cannot be checked, so the call is refused too."""
    gate = spec.get('login_gate')
    if not gate:
        return
    info = getattr(device, 'login_info', None)
    if type(info) not in (bytes, bytearray) or len(info) <= gate['byte']:
        raise BulkConfigError('Serve il corpo della risposta di accesso (login_info) per questo comando.')
    if info[gate['byte']] >> gate['bit'] & 1:
        raise NotMeasured("Con questo accesso l'SDK usa un'altra forma, non misurata: nessun invio.")


def write(device, number, channel, abi, *, cond=None, _allow_write=False, _allow_secret_bytes=False):
    """One SET of SDK-structure bytes in the measured serialization. Never retried."""
    _require(_allow_write, '_allow_write')
    spec = SETS.get(number)
    if spec is None:
        raise NotMeasured('Comando non misurato sull\'SDK: nessun invio.')
    if secret_bearing(spec['name']):
        _require(_allow_secret_bytes, '_allow_secret_bytes')
    _login_gate(spec, device)
    if spec.get('parts'):
        return _write_parts(device, spec, number, channel, abi)
    if spec['path'] == 'device':
        packet = request(device, spec, channel, wire_body(number, abi, cond, channel), cond=cond)
    else:
        packet = request(device, spec, channel, wire_body(number, abi))
    _acknowledged(_send_once(device, packet))
    return {'sdk_command': number, 'acknowledged': True, 'device_state_verified': False}


def part_requests(device, spec, channel, body):
    """Twentieth pass (SET_CCDPARAMCFG_EX, measured): one structure, several requests. The
    serialized body is the parts' tails one after the other; each part has its command,
    family and header channel (``'channel'``: the requested channel; a number: that value
    for every channel). Returns the packets in the order the SDK sends them."""
    _channel(channel)
    packets, offset = [], 0
    for part in spec['parts']:
        tail = body[offset:offset + part['size']]; offset += part['size']
        header = channel if part['header'] == 'channel' else part['header']
        packets.append(_packet(device, part, tail, header))
    if offset != len(body):
        raise ValueError('Corpo diviso in parti non misurate.')
    return packets


def _write_parts(device, spec, number, channel, abi):
    """The parts one by one, each on its own connection, never retried. The SDK goes on
    only after an acknowledged part; a part marked ``skip_unsupported`` answered with status
    13 is passed over (measured on the first two parts of SET_CCDPARAMCFG_EX). Any other
    answer stops: if an earlier part was acknowledged the device is partly written."""
    packets = part_requests(device, spec, channel, wire_body(number, abi))
    acknowledged = 0
    for part, packet in zip(spec['parts'], packets):
        try:
            reply = _send_once(device, packet)
        except CommandNotSent:
            if acknowledged:
                raise CommandUncertain('Scrittura parziale: rileggere prima di riprovare.') from None
            raise
        _family, status, _command, body = reply
        if status == STATUS_UNSUPPORTED and part.get('skip_unsupported') and not body:
            continue
        _acknowledged(reply)
        acknowledged += 1
    return {'sdk_command': number, 'acknowledged': True, 'parts': len(packets), 'device_state_verified': False}


# ---------------------------------------------------------------- STD config, XML mode

MAX_XML = 256 * 1024


def _block(data):
    return struct.pack('!2I', 12 + len(data), len(data)) + b'\1\0\0\0' + data


SLOT_ALNUM = frozenset(b'abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789._-')


def slot_values(spec, cond):
    """NUL-terminated string fields of the condition that the SDK copies into the request
    text (measured slots). A field without NUL inside its measured length, or with bytes
    outside the compared character set, is refused."""
    if type(cond) is not bytes or len(cond) != spec['cond_size'] or _fixed(cond, condition_fixed(len(cond))) != cond:
        raise ValueError('Condizione di dimensione non valida.')
    values = {}
    for name, offset, length in spec['slots']:
        field = cond[offset:offset + length]
        if 0 not in field and length:
            raise ValueError('Campo di testo senza terminatore.')
        value = field.split(b'\0', 1)[0]
        charset = spec.get('charset', 'alnum')
        # Measured per byte value: '1' = the SDK copies it verbatim into the text.
        if not all((byte in SLOT_ALNUM) if charset == 'alnum' else charset[byte] == '1' for byte in value):
            raise ValueError('Carattere fuori dal dominio confrontato.')
        values[name] = value.decode('latin-1')
    return values


DECIMAL_MAX = 9999


def decimal_values(spec, cond):
    """Decimal slots (GET_ALARMIN_PARAM_LIST(_V50), measured 2026-11-28): ``words`` LE32
    of the condition at ``offset`` written as '%04u' each, concatenated. Compared for
    values 0..9999 only (32 characters); larger values made the SDK overrun its field
    (process killed): refused."""
    if type(cond) is not bytes or len(cond) != spec['cond_size'] or _fixed(cond, condition_fixed(len(cond))) != cond:
        raise ValueError('Condizione di dimensione non valida.')
    values = {}
    for name, offset, words in spec['decimal']:
        numbers = struct.unpack_from('<%dI' % words, cond, offset)
        if max(numbers) > DECIMAL_MAX:
            raise ValueError('Valore numerico fuori dal dominio confrontato (0..%d).' % DECIMAL_MAX)
        values[name] = ''.join('%04u' % number for number in numbers)
    return values


def std_request(device, spec, channel=1, xml=b'', cond=None):
    """0x1170xx packet as Get/SetSTDConfig (byDataType 1) sends it for this identifier."""
    channel = _channel(channel)
    if spec.get('decimal'):
        values = decimal_values(spec, default_condition(spec['cond_size'], channel) if cond is None else cond)
        line = spec['template'].format(channel=channel, **values).encode('latin-1')
        xml = spec.get('body_template', '').format(channel=channel, **values).encode('latin-1') or xml
    elif spec.get('slots'):
        values = slot_values(spec, default_condition(spec['cond_size'], channel) if cond is None else cond)
        line = spec['template'].format(channel=channel, **values).encode('latin-1')
        xml = spec.get('body_template', '').format(channel=channel, **values).encode('latin-1') or xml
    else:
        line = spec['template'].format(channel=channel).encode('ascii')
    tail = b'\0' * 8 + _block(line) + (_block(xml) if xml else b'')
    return _packet(device, spec, tail, channel if spec['header_channel'] == 'cond' else None)


def _std_spec(number, direction):
    spec = STDS.get(number)
    if spec is None or spec['direction'] != direction:
        raise NotMeasured('Comando STD non misurato sull\'SDK: nessun invio.')
    return spec


def read_xml(device, number, channel=1, *, cond=None, _allow_secret_bytes=False):
    """GetSTDConfig with byDataType 1: returns the XML the SDK would copy to lpXmlBuffer."""
    spec = _std_spec(number, 'GET')
    if secret_bearing(spec['name']) and _allow_secret_bytes is not True:
        raise OptInRequired('Struttura con possibili segreti: serve _allow_secret_bytes=True esplicito.')
    packet = std_request(device, spec, channel, cond=cond)
    with device.wire() as wire:
        wire.send(packet)
        _family, status, _command, body = wire.frame()
    if status == STATUS_UNSUPPORTED and not body and spec.get('status13_error') is not None:
        raise BulkConfigError('Comando non supportato dalla telecamera (errore SDK %d).' % spec['status13_error'],
                               outcome='acknowledged', sdk_error=spec['status13_error'])
    _status_error(status, body)
    if status != 1 or len(body) < 12:
        raise BulkConfigError('Lettura non confermata dalla telecamera.')
    length, reserved, form = struct.unpack_from('<3I', body)
    if length != len(body) or reserved != 0 or form != 1 or len(body) - 12 > MAX_XML:
        # Only the descriptor form measured on a real camera is accepted (fail closed).
        raise BulkConfigError('Descrittore della risposta non verificato.')
    return bytes(body[12:])


def std_struct_xml(spec, abi):
    """STD structure mode (byDataType 0): the XML body SetSTDConfig builds from the C
    structure, for the flat documents measured by tools/bulk_config_std_struct.py
    (trailing NUL included, as the SDK sends it). Inputs outside the compared domain
    (non-finite or very large floats, enum values the SDK rejected) raise ValueError."""
    if type(abi) is not bytes or len(abi) != spec['size'] or abi[:4] != struct.pack('<I', spec['size']):
        raise ValueError('Struttura SDK di dimensione non valida.')
    used = set(range(4))
    for field in spec['fields']:
        if 'offset' in field:
            used |= set(range(field['offset'], field['offset'] + (4 if field['kind'] == 'float' else field.get('width', 1))))
    if any(abi[k] for k in range(len(abi)) if k not in used):
        raise ValueError('Byte fuori dai campi misurati: non confrontato con l\'SDK.')
    lines = []
    for field in spec['fields']:
        kind = field['kind']
        if kind == 'const':
            text = field['text']
        elif kind == 'enum':
            text = field['table'][abi[field['offset']]]
            if text == '\0invalid':
                raise ValueError('Valore non accettato dall\'SDK.')
        elif kind == 'int':
            value = int.from_bytes(abi[field['offset']:field['offset'] + field['width']], 'little', signed=field['signed'])
            text = None if field.get('omit_zero') and value == 0 else str(value)
        elif kind == 'float':
            value = struct.unpack_from('<f', abi, field['offset'])[0]
            if not math.isfinite(value) or abs(value) >= 1e7:
                raise ValueError('Valore decimale fuori dal dominio verificato.')
            text = '%.*f' % (field['digits'], value)
        else:
            raise ValueError('Campo non misurato.')
        if text is not None:
            lines.append('    <%s>%s</%s>\n' % (field['tag'], text, field['tag']))
    if not lines:
        return ('<%s version="%s" />\n' % (spec['root'], spec['version'])).encode('ascii') + b'\0'
    return ('<%s version="%s">\n%s</%s>\n' % (spec['root'], spec['version'], ''.join(lines), spec['root'])).encode('latin-1') + b'\0'


def std_struct_inputs(number, spec):
    """Check structures of the structure-mode capture (same generator as the capture):
    zero, index, then eight random ones with random values in the field bytes only."""
    size = spec['size']; keep = struct.pack('<I', size); zero = keep + bytes(size - 4)
    items = [('zero', zero), ('index', keep + bytes(k & 255 for k in range(4, size)))]
    rng = random.Random('stdstruct:%d' % number)
    for n in range(8):
        noise = rng.randbytes(size); data = bytearray(zero)
        for field in spec['fields']:
            if field['kind'] == 'float':
                struct.pack_into('<f', data, field['offset'], rng.uniform(-400, 400))
            elif field['kind'] in ('int', 'enum'):
                width = field.get('width', 1)
                data[field['offset']:field['offset'] + width] = noise[field['offset']:field['offset'] + width]
        items.append(('random%d' % (n + 1), bytes(data)))
    return items


try:
    from localcamhub_app.cameras.hikvision.camera_native_bulk_config_layouts import STD_STRUCTS
except ImportError:  # pragma: no cover - before the structure-mode capture
    STD_STRUCTS = {}
MOTION_MARKERS = ('PTZ', 'ABSOLUTE')


def write_struct(device, number, channel, abi, *, _allow_write=False, _allow_motion=False, _allow_secret_bytes=False):
    """SetSTDConfig in structure mode: the C structure is turned into the XML the SDK
    would send (measured flat documents only). PTZ-moving identifiers also need
    ``_allow_motion=True``. Never retried."""
    _require(_allow_write, '_allow_write')
    spec = STD_STRUCTS.get(number)
    if spec is not None and any(marker in spec['name'] for marker in MOTION_MARKERS):
        _require(_allow_motion, '_allow_motion')
    if spec is None:
        raise NotMeasured('Modalita\' struttura non misurata sull\'SDK: nessun invio.')
    if secret_bearing(spec['name']):
        _require(_allow_secret_bytes, '_allow_secret_bytes')
    _login_gate(STDS.get(number, spec), device)
    body = std_struct_xml(spec, abi)
    _acknowledged(_send_once(device, std_request(device, spec, channel, body)))
    return {'sdk_command': number, 'acknowledged': True, 'device_state_verified': False}


def write_xml(device, number, channel, xml, *, _allow_write=False, _allow_secret_bytes=False):
    """SetSTDConfig with byDataType 1: the XML is sent unchanged. Never retried."""
    _require(_allow_write, '_allow_write')
    spec = _std_spec(number, 'SET')
    if secret_bearing(spec['name']):
        _require(_allow_secret_bytes, '_allow_secret_bytes')
    if type(xml) is not bytes or not xml or len(xml) > MAX_XML:
        raise ValueError('XML non valido.')
    _login_gate(spec, device)
    reply = _send_once(device, std_request(device, spec, channel, xml))
    _family, status, _command, body = reply
    # Empty replies with status 13 / 2: the SDK error measured on the bench for this
    # identifier (``status13_error`` / ``status2_error``, SetSTDConfig FALSE). The device
    # answered: the command was refused, not uncertain.
    for code, key, text in ((STATUS_UNSUPPORTED, 'status13_error', 'Comando non supportato dalla telecamera'),
                            (STATUS_REFUSED, 'status2_error', 'Comando rifiutato dalla telecamera')):
        if status == code and not body and spec.get(key) is not None:
            raise BulkConfigError('%s (errore SDK %d).' % (text, spec[key]), outcome='acknowledged', sdk_error=spec[key])
    _acknowledged(reply)
    return {'sdk_command': number, 'acknowledged': True, 'device_state_verified': False}
