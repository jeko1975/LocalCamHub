# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Private native DVR log search: FindDVRLog/_V30/_V50, FindNextLog/_V30/_V50, FindLogClose/_V30.

Never selected by production HTTP or the worker; it does not load the vendor SDK.
Every rule below was measured black-box on the loopback bench of tools/sdk_oracle.py
(tools/fn_maintenance_sdk_capture.py, fixture test_fn_maintenance_sdk_fixtures.json,
2026-11-27): the original HCNetSDK V6.1.9.4 was called with synthetic arguments and fed
synthetic replies by a fake device on 127.0.0.1. No camera was contacted and no DLL code
or data was read; structure field names follow the public documentation.

Request (control family 0x63000000, built by ``device.command``): command 0x30e00 for
FindDVRLog, 0x111000 for FindDVRLog_V30/_V50 and 0x111001 when bOnlySmart is nonzero; the
56-byte tail is BE32 major, BE32 minor, six BE32 start words, six BE32 stop words.

* select mode 0 (all) / 2 (time): major and minor are sent as 0xFFFF; modes 1/3 send them
  as given, 0 becoming 0xFFFF; other modes fail locally with SDK error 17;
* modes 0/1 ignore the time pointers (NULL accepted) and send 1970-01-01 00:00:00 ..
  2150-01-01 00:00:00; modes 2/3 validate both times (Gregorian calendar, any DWORD year,
  24:00:00 accepted but not 24:mm:ss, NULL or invalid field -> 17) and require
  start <= stop (equal accepted);
* _V50 takes NET_DVR_FIND_LOG_COND (168 bytes: mode, main type, sub type, two 12-byte
  NET_DVR_TIME_V50, bOnlySmart, 128 reserved bytes); the ISO8601 flag, milliseconds,
  time-zone bytes and reserved bytes do not reach the wire.

Reply on the same connection: the 16-byte positive ACK, then blocks (8-byte BE size, kind):
25 begin (optional), 27 data, 26 end. A data block is a BE32 word followed by fixed-size
entries: 68 bytes for FindDVRLog, 4,492 for _V30/_V50. A trailing partial entry is ignored
by the SDK. The search ends with 1003 (no more) when some data block had a nonzero first
word and at least one entry, else with 1001 (nothing found). Header-only replies: status 13
-> SDK error 23, status 0 -> 9, status 2 -> 2. Entry decoding (to NET_DVR_LOG 100 bytes, NET_DVR_LOG_V30
12,072 bytes, NET_DVR_LOG_V50 12,188 bytes): BE32 Unix time at 0 converted as UTC; BE32
major at 4 and minor at 8; panel and network user names copied from 12:44; wire 44:48 as
dotted IPv4 text; V30/V50: wire 48:64 as IPv6 text, 64:68 not used, six BE32 words at 68
(para type, channel, disk, alarm in, alarm out, info length) and the information bytes at
92 copied only when the length is <= 4,400 (else sInfo stays zero); FindDVRLog: five BE32
words at 48.

Stricter than the SDK on purpose (unknown shapes fail closed): only the exact 16-byte ACK
is accepted (the SDK also took a status-1 ACK with a body); unknown block kinds, a data
block shorter than one entry (the SDK returned it padded), EOF or silence before the end
block raise ``UnmeasuredReply`` (the SDK kept answering 1002 forever). The SDK's 1002
("still searching") is a timing artefact of its background thread: the native search
reads the whole answer first and never returns it.
"""
import ipaddress
import struct
from datetime import datetime, timezone

from localcamhub_app.cameras.hikvision.camera_native_fn_common import FunctionError as MaintenanceError

SEARCH_OLD = 0x30e00
SEARCH_V30 = 0x111000
SEARCH_SMART = 0x111001
OLD, V30, V50 = 'old', 'v30', 'v50'
TAIL_BYTES = 56
ANY_TYPE = 0xFFFF
DEFAULT_START = (1970, 1, 1, 0, 0, 0)
DEFAULT_STOP = (2150, 1, 1, 0, 0, 0)
MODES = range(4)

ENTRY_BYTES = {OLD: 68, V30: 4492, V50: 4492}
SDK_ENTRY_BYTES = {OLD: 100, V30: 12072, V50: 12188}
INFO_WIRE_BYTES = 4400
INFO_SDK_BYTES = 11840
FIND_LOG_COND_BYTES = 168

BLOCK_BEGIN, BLOCK_END, BLOCK_DATA = 25, 26, 27
ACK = (1, 0)
MAX_REPLY_BYTES = 64 * 1024 * 1024
MAX_ENTRIES = 100000

SUCCESS, NOT_FOUND, SEARCHING, NO_MORE, EXCEPTION = 1000, 1001, 1002, 1003, 1004
SDK_PARAMETER_ERROR = 17
WIRE_ERRORS = {13: 23, 0: 9, 2: 2}  # header-only status -> SDK error, measured


class LogError(MaintenanceError):
    pass


class LocalRefusal(LogError):
    """The SDK refuses these arguments locally (nothing sent); ``sdk_error`` is its code."""
    def __init__(self, message, sdk_error=SDK_PARAMETER_ERROR):
        super().__init__(message, outcome='not_sent', sdk_error=sdk_error)


class UnmeasuredReply(LogError):
    def __init__(self, message):
        super().__init__(message, outcome='acknowledged')


# ---------------------------------------------------------------- request

def _leap(year):
    return year % 4 == 0 and (year % 100 != 0 or year % 400 == 0)


def _days(year, month):
    return (31, 29 if _leap(year) else 28, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31)[month - 1]


def valid_time(value):
    """The SDK's local time check (modes 2/3): six integers, Gregorian date, any DWORD year."""
    if type(value) is not tuple or len(value) != 6 or any(type(v) is not int for v in value):
        return False
    year, month, day, hour, minute, second = value
    return (0 <= year <= 0xFFFFFFFF and 1 <= month <= 12 and 1 <= day <= _days(year, month)
            and 0 <= minute < 60 and 0 <= second < 60 and (hour < 24 or (hour, minute, second) == (24, 0, 0)))


def _dword(value, what):
    if type(value) is not int or not 0 <= value <= 0xFFFFFFFF:
        raise LocalRefusal('%s non valido.' % what)
    return value


def search_tail(mode, major=0, minor=0, start=None, stop=None):
    """56-byte request tail. ``start``/``stop`` are (y, m, d, h, mi, s) tuples or None."""
    if type(mode) is not int or mode not in MODES:
        raise LocalRefusal('Modo di ricerca non valido.')
    major = _dword(major, 'Tipo principale'); minor = _dword(minor, 'Sottotipo')
    by_type = mode in (1, 3)
    major = (major or ANY_TYPE) if by_type else ANY_TYPE
    minor = (minor or ANY_TYPE) if by_type else ANY_TYPE
    if mode in (2, 3):
        if not (valid_time(start) and valid_time(stop)) or start > stop:
            raise LocalRefusal('Intervallo di ricerca non valido.')
    else:
        start, stop = DEFAULT_START, DEFAULT_STOP
    return struct.pack('!14I', major, minor, *start, *stop)


def search_command(api, only_smart=0):
    if api == OLD:
        return SEARCH_OLD
    if api not in (V30, V50):
        raise ValueError('API di ricerca sconosciuta.')
    if type(only_smart) is not int or not -2 ** 31 <= only_smart < 2 ** 32:
        raise LocalRefusal('bOnlySmart non valido.')
    return SEARCH_SMART if only_smart else SEARCH_V30


def time_from_abi(abi):
    """NET_DVR_TIME (24 bytes, six LE DWORDs) -> tuple; None for a NULL pointer."""
    if abi is None:
        return None
    if type(abi) is not bytes or len(abi) != 24:
        raise ValueError('NET_DVR_TIME di 24 byte richiesto.')
    return struct.unpack('<6I', abi)


def time_v50_from_abi(abi):
    """NET_DVR_TIME_V50 (12 bytes): only year, month, day, hour, minute, second are used."""
    if type(abi) is not bytes or len(abi) != 12:
        raise ValueError('NET_DVR_TIME_V50 di 12 byte richiesto.')
    year, month, day, hour, minute, second = struct.unpack_from('<H5B', abi)
    return (year, month, day, hour, minute, second)


def find_log_cond(abi):
    """NET_DVR_FIND_LOG_COND (168 bytes) -> keyword arguments of ``request``."""
    if type(abi) is not bytes or len(abi) != FIND_LOG_COND_BYTES:
        raise ValueError('NET_DVR_FIND_LOG_COND di 168 byte richiesto.')
    mode, major, minor = struct.unpack_from('<iII', abi)
    smart = struct.unpack_from('<i', abi, 36)[0]
    return {'mode': mode, 'major': major, 'minor': minor, 'start': time_v50_from_abi(abi[12:24]),
            'stop': time_v50_from_abi(abi[24:36]), 'only_smart': smart}


def request(device, api, mode, major=0, minor=0, start=None, stop=None, only_smart=0):
    """Full request packet (pure apart from ``device.command``)."""
    if api == OLD and only_smart:
        raise ValueError('FindDVRLog non ha bOnlySmart.')
    command = search_command(api, only_smart)
    return device.command(command, search_tail(mode, major, minor, start, stop))


# ---------------------------------------------------------------- reply

def _utc(seconds):
    value = datetime.fromtimestamp(seconds, timezone.utc)
    return value.year, value.month, value.day, value.hour, value.minute, value.second


def _ipv4_text(raw):
    return ('%d.%d.%d.%d' % tuple(raw)).encode('ascii').ljust(16, b'\0')


def _ipv6_text(raw):
    return str(ipaddress.IPv6Address(bytes(raw))).encode('ascii').ljust(128, b'\0')


def entry_sdk_view(api, entry):
    """One wire entry -> the SDK structure FindNextLog/_V30/_V50 writes."""
    if api not in ENTRY_BYTES:
        raise ValueError('API di ricerca sconosciuta.')
    if type(entry) not in (bytes, bytearray) or len(entry) != ENTRY_BYTES[api]:
        raise UnmeasuredReply('Voce di registro di lunghezza non misurata.')
    entry = bytes(entry)
    seconds, major, minor = struct.unpack_from('!3I', entry)
    when = _utc(seconds)
    if api == V50:
        head = struct.pack('<H5B', *when) + bytes(5)
    else:
        head = struct.pack('<6I', *when)
    out = bytearray(head + struct.pack('<2I', major, minor) + entry[12:44] + _ipv4_text(entry[44:48]))
    if api == OLD:
        out += struct.pack('<5I', *struct.unpack_from('!5I', entry, 48))
    else:
        out += _ipv6_text(entry[48:64])
        words = struct.unpack_from('!6I', entry, 68)
        out += struct.pack('<6I', *words)
        info = bytearray(INFO_SDK_BYTES)
        if words[5] <= INFO_WIRE_BYTES:
            info[:words[5]] = entry[92:92 + words[5]]
        out += info
        if api == V50:
            out += bytes(128)
    assert len(out) == SDK_ENTRY_BYTES[api]
    return bytes(out)


def decode_entry(api, entry):
    """Readable form of one wire entry (no raw information bytes beyond the length)."""
    entry_sdk_view(api, entry)
    seconds, major, minor = struct.unpack_from('!3I', entry)
    item = {'time_utc': datetime.fromtimestamp(seconds, timezone.utc).replace(tzinfo=None).isoformat(),
            'major_type': major, 'minor_type': minor,
            'panel_user': bytes(entry[12:28]).split(b'\0', 1)[0].decode('latin-1'),
            'net_user': bytes(entry[28:44]).split(b'\0', 1)[0].decode('latin-1'),
            'remote_ipv4': str(ipaddress.IPv4Address(bytes(entry[44:48])))}
    names = ('para_type', 'channel', 'disk_number', 'alarm_in_port', 'alarm_out_port')
    if api == OLD:
        item.update(zip(names, struct.unpack_from('!5I', entry, 48)))
    else:
        item['remote_ipv6'] = str(ipaddress.IPv6Address(bytes(entry[48:64])))
        words = struct.unpack_from('!6I', entry, 68)
        item.update(zip(names, words[:5]))
        item['info_length'] = words[5]
        item['info'] = bytes(entry[92:92 + words[5]]) if words[5] <= INFO_WIRE_BYTES else b''
    return item


class LogStream:
    """State machine of the 25/27/26 blocks of one search; ``feed`` returns new entries."""
    def __init__(self, api):
        if api not in ENTRY_BYTES:
            raise ValueError('API di ricerca sconosciuta.')
        self.api = api; self.size = ENTRY_BYTES[api]
        self.begun = False; self.done = False; self.found = False; self.bytes = 0; self.count = 0

    def feed(self, kind, payload):
        if self.done:
            raise UnmeasuredReply('Blocco dopo la fine della ricerca.')
        self.bytes += 8 + len(payload)
        if self.bytes > MAX_REPLY_BYTES:
            raise LogError('Registro oltre il limite: restringere la ricerca.', outcome='acknowledged')
        if kind == BLOCK_BEGIN and not payload and not self.begun and not self.count:
            self.begun = True; return []
        if kind == BLOCK_END and not payload:
            self.done = True; return []
        if kind != BLOCK_DATA:
            raise UnmeasuredReply('Blocco di ricerca non misurato.')
        if len(payload) < 4:
            return []  # measured: the SDK treats it as a block without entries
        body = payload[4:]
        count = len(body) // self.size
        if body and not count:
            raise UnmeasuredReply('Voce di registro incompleta.')
        self.count += count
        if self.count > MAX_ENTRIES:
            raise LogError('Troppe voci di registro: restringere la ricerca.', outcome='acknowledged')
        if count and struct.unpack_from('!I', payload)[0]:
            self.found = True
        return [bytes(body[i * self.size:(i + 1) * self.size]) for i in range(count)]

    def final_code(self):
        if not self.done:
            raise UnmeasuredReply('Ricerca non conclusa dal dispositivo.')
        return NO_MORE if self.found else NOT_FOUND


def check_ack(frame):
    """``frame`` = (family, status, returned, body) of the first reply."""
    _family, status, returned, body = frame
    if (status, returned) == ACK and not body:
        return
    if not body and returned == 0 and status in WIRE_ERRORS:
        raise LogError('Ricerca del registro rifiutata dal dispositivo.', outcome='acknowledged', sdk_error=WIRE_ERRORS[status])
    raise UnmeasuredReply('Risposta alla ricerca non misurata.')


def read_frame(wire, limit=1024 * 1024):
    """First reply as (family, status, returned, body); a size word other than 16+len fails."""
    size, family, status, returned = struct.unpack('!4I', wire.read(16))
    if not 16 <= size <= limit:
        raise UnmeasuredReply('Intestazione di risposta non misurata.')
    return family, status, returned, wire.read(size - 16)


class LogSearch:
    """A finished search: ``next()`` gives (code, SDK structure or None) like FindNextLog*."""
    def __init__(self, api, entries, final):
        self.api = api; self.entries = list(entries); self.final = final; self.position = 0; self.closed = False

    @classmethod
    def from_blocks(cls, api, blocks):
        stream = LogStream(api); entries = []
        for kind, payload in blocks:
            entries.extend(stream.feed(kind, payload))
        return cls(api, entries, stream.final_code())

    def next(self):
        if self.closed:
            raise LogError('Ricerca gia\' chiusa.')
        if self.position < len(self.entries):
            entry = self.entries[self.position]; self.position += 1
            return SUCCESS, entry_sdk_view(self.api, entry)
        return self.final, None

    def close(self):
        self.closed = True
        return True


# How long the device may stay silent after the ACK or between two blocks. Measured on the bench
# (case ``log_timing``): FindNextLog_V30 kept answering 1002 and then returned every entry after
# pauses of 5..30 s before the first block and between blocks, and after 60, 120 and 200 s
# before the first block (exploration): no SDK timeout was reached. The generic 8 s idle of
# camera_native.Session.wire made the native search fail on a C90 under load (physical check
# 2026-11-28) and leave the camera's search running, which then answered the next search empty.
# The session deadline still bounds the whole search.
LOG_SEARCH_IDLE = 200


def search(device, api, mode, major=0, minor=0, start=None, stop=None, only_smart=0, idle=LOG_SEARCH_IDLE):
    """One search on a dedicated connection; no retry. Returns a ``LogSearch``."""
    packet = request(device, api, mode, major, minor, start, stop, only_smart)
    stream = LogStream(api); entries = []
    with device.wire(idle=idle) as wire:
        wire.send(packet)
        check_ack(read_frame(wire))
        while not stream.done:
            kind, payload = wire.block()
            entries.extend(stream.feed(kind, payload))
    return LogSearch(api, entries, stream.final_code())
