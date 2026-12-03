# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Private native playback family, second part: pure serializers and reply parsers. No I/O.

Every form here was found black-box on the loopback bench (tools/playback_ext_sdk_capture.py,
fixture test_playback_ext_sdk_fixtures.json, 2026-11-27): the original HCNetSDK V6.1.9.4
was given structures laid out from the public structure documentation (open.hikvision.com),
the accepted shape was found by scanning sizes until it stopped answering error 17, then
each input byte was perturbed to see where it lands in the request, and synthetic replies
with marker bytes showed how the SDK decodes each reply byte. No DLL code or data was
read. Field names follow the public structure order; a field whose bytes the SDK did not
move is written as zero and refused when non-zero.

Requests (control family 0x63000000, built by camera_native.Session.command):

* event search 0x90413 (FindFileByEvent, _V40, _V50): 336-byte tail; times are DWORDs of
  "wall clock minus the client's UTC offset" and bytes 12:14 carry that offset as a
  signed BE16 of minutes (the SDK used the PC's standard-time offset, -60 on the bench);
  motion channels and alarm inputs become LSB-first bitmasks at 80;
* picture search 0x111148 (FindPicture), label search 0x111158 (FindRecordLabel),
  label delete 0x111157, label modify 0x111165, time-span query 0x116107;
* locks 0x30114/0x30115 (Lock/UnlockFileByTime), 0x30118/0x30119 (stream variants),
  LockFileByNameV40 = the 0x30112/0x30113 forms of camera_native_playback;
* reverse playback 0x30123 (by name, also _V50) and 0x30124 (by time, PLAYCOND form);
* smart search 0x1110c1 (legacy NET_DVR_SmartSearch): motion grid packed LSB first.

Replies use the search blocks 25/27/26 of camera_native_playback with other entry sizes:
event 256, picture 144, label 148, legacy FindFile 44; V50 file entries are the 80-byte
form. Nothing here was sent to a real camera.
"""
import calendar
from datetime import datetime

import struct

from localcamhub_app.cameras.hikvision import camera_native_playback as wire
from localcamhub_app.cameras.hikvision.camera_native_playback import PlaybackError, UnmeasuredWire, UnmeasuredReply

EVENT_SEARCH = 0x90413
PICTURE_SEARCH = 0x111148
LABEL_SEARCH = 0x111158
LABEL_DELETE = 0x111157
LABEL_MODIFY = 0x111165
TIME_SPAN = 0x116107
LOCK_BY_TIME = 0x30114
UNLOCK_BY_TIME = 0x30115
LOCK_STREAM_BY_TIME = 0x30118
UNLOCK_STREAM_BY_TIME = 0x30119
REVERSE_BY_NAME = 0x30123
REVERSE_BY_TIME = 0x30124
SMART_SEARCH = 0x1110c1

EVENT_TAIL_BYTES = 336
EVENT_ENTRY_BYTES = 256
PICTURE_TAIL_BYTES = 140
PICTURE_ENTRY_BYTES = 144
LABEL_TAIL_BYTES = 136
LABEL_ENTRY_BYTES = 148
LEGACY_ENTRY_BYTES = 44
LABEL_DELETE_TAIL_BYTES = 1608
LABEL_MODIFY_TAIL_BYTES = 176
TIME_LOCK_TAIL_BYTES = 76
STREAM_LOCK_TAIL_BYTES = 144
TIME_SPAN_TAIL_BYTES = 72
TIME_SPAN_REPLY_BYTES = 88
SMART_TAIL_BYTES = 832
LABEL_NAME_BYTES = 40
LABEL_ID_BYTES = 64
MAX_DELETE_LABELS = 20
PICTURE_NAME_BYTES = 64
CARD_BYTES_V30 = 40
LICENSE_BYTES = 16
STREAM_ID_BYTES = 32
MOTION_ROWS, MOTION_COLUMNS = 64, 96

# Event major types with a measured union packing (public enum EVENT_MOT_DET, EVENT_ALARM_IN).
EVENT_MOTION = 0
EVENT_ALARM_IN = 1
EVENT_ANY_MINOR = 0xFFFF
MOTION_CHANNELS = 64     # bitmask bytes 80..88
ALARM_INPUTS = 128       # bitmask bytes 80..96
# FindNextEvent* / FindNextPicture* / FindNextLabel share the FindNextFile states.
FIND_SUCCESS, FIND_NO_FILE, FIND_NO_MORE = wire.FIND_SUCCESS, wire.FIND_NO_FILE, wire.FIND_NO_MORE


def _int(value, low, high, what):
    return wire._int(value, low, high, what)


def _bytes(value, size, what, *, allow_empty=True):
    if type(value) is not bytes or len(value) > size or (not allow_empty and not value):
        raise PlaybackError('Invalid %s: up to %d bytes.' % (what, size))
    return value.ljust(size, b'\0')


def _time(value, what):
    return wire._naive(value, what)


def _interval(start, end):
    wire._interval(start, end)


def _bitmask(numbers, count, size, what):
    if type(numbers) not in (list, tuple, set, frozenset):
        raise PlaybackError('Invalid %s list.' % what)
    mask = bytearray(size)
    for number in numbers:
        _int(number, 1, count, what)
        mask[(number - 1) // 8] |= 1 << ((number - 1) % 8)
    return bytes(mask)


def _unmask(mask):
    return [index * 8 + bit + 1 for index, byte in enumerate(mask) for bit in range(8) if byte >> bit & 1]


# -- event search ---------------------------------------------------------------------
def event_time_word(value, utc_offset_minutes):
    """Request time word: the wall clock minus the client's UTC offset, in seconds."""
    _time(value, 'event time')
    _int(utc_offset_minutes, -14 * 60, 14 * 60, 'UTC offset minutes')
    word = calendar.timegm(value.timetuple()) - utc_offset_minutes * 60
    if not 0 <= word <= 0xFFFFFFFF:
        raise PlaybackError('Event time outside the wire range.')
    return word


def event_search_tail(major, start, end, *, utc_offset_minutes, minor=EVENT_ANY_MINOR, lock_type=0xFF,
                      channels=(), alarm_inputs=()):
    """Tail of 0x90413, byte-identical to FindFileByEvent, _V40 and _V50 for motion
    (major 0: ``channels`` 1..64) and alarm-input (major 1: ``alarm_inputs`` 1..128) searches.

    ``utc_offset_minutes`` is explicit: the SDK took it from the PC clock (standard time,
    no daylight saving on the bench) and the camera-side meaning is not verified. Other
    major types have no measured union packing and are refused.
    """
    _int(major, 0, 0xFFFF, 'major type'); _int(minor, 0, 0xFFFF, 'minor type'); _int(lock_type, 0, 0xFF, 'lock type')
    _interval(start, end)
    tail = bytearray(EVENT_TAIL_BYTES)
    struct.pack_into('!HHIIhB', tail, 0, major, minor, event_time_word(start, utc_offset_minutes),
                     event_time_word(end, utc_offset_minutes), -utc_offset_minutes, lock_type)
    if major == EVENT_MOTION:
        if alarm_inputs:
            raise PlaybackError('Alarm inputs belong to the alarm-input search.')
        tail[80:88] = _bitmask(channels, MOTION_CHANNELS, 8, 'channel')
    elif major == EVENT_ALARM_IN:
        if channels:
            raise PlaybackError('Channels belong to the motion search.')
        tail[80:96] = _bitmask(alarm_inputs, ALARM_INPUTS, 16, 'alarm input')
    else:
        raise UnmeasuredWire('Event major type %d has no measured condition packing.' % major)
    return bytes(tail)


def _event_times(entry):
    begin, finish = struct.unpack_from('!II', entry, 4)
    return wire.wall_clock(begin), wire.wall_clock(finish)


def parse_event_entry(entry):
    """One 256-byte event result as FindNextEvent/_V40/_V50 decode it.

    Times: the SDK turns each DWORD into a calendar time as UTC (no offset is applied on
    the way back, unlike the request). Channels: 32 bytes of LSB-first bitmask (bytes
    12:44), returned as channel numbers. Bytes 44:256 (the per-type union) were not moved
    by the SDK for the measured major types and are returned raw.
    """
    if type(entry) is not bytes or len(entry) != EVENT_ENTRY_BYTES:
        raise UnmeasuredReply('Event entry size not recognized.')
    major, minor = struct.unpack_from('!HH', entry)
    start, end = _event_times(entry)
    return {'major': major, 'minor': minor, 'start': start, 'end': end, 'channels': _unmask(entry[12:44]),
            'channel_mask': entry[12:44], 'extra': entry[44:]}


# -- picture search -------------------------------------------------------------------
def picture_search_tail(channel, start, end, *, file_type=0xFF, need_card=0, province=0xFF, card_number=b'',
                        traffic_type=0, vehicle_type=0, illegal_type=0, lane=0, sub_hvt_type=0, license=b'',
                        region=0, country=0):
    """Tail of 0x111148, byte-identical to NET_DVR_FindPicture (NET_DVR_FIND_PICTURE_PARAM).

    Layout measured: BE32 structure size 140, BE32 channel, file type, need-card flag,
    province, a constant 1, card[40], start and stop as six BE DWORDs, traffic, vehicle
    and illegal type words, lane, sub-type, two zero bytes, license[16], region, country,
    six zero bytes.
    """
    _int(channel, 1, 64, 'channel'); _interval(start, end)
    for value, what in ((file_type, 'file type'), (need_card, 'need-card flag'), (province, 'province'), (lane, 'lane'),
                        (sub_hvt_type, 'vehicle sub-type'), (region, 'region'), (country, 'country')):
        _int(value, 0, 0xFF, what)
    for value, what in ((traffic_type, 'traffic type'), (vehicle_type, 'vehicle type'), (illegal_type, 'illegal type')):
        _int(value, 0, 0xFFFFFFFF, what)
    tail = (struct.pack('!II4B', PICTURE_TAIL_BYTES, channel, file_type, need_card, province, 1)
            + _bytes(card_number, CARD_BYTES_V30, 'card number') + wire.packed_time(start) + wire.packed_time(end)
            + struct.pack('!III4B', traffic_type, vehicle_type, illegal_type, lane, sub_hvt_type, 0, 0)
            + _bytes(license, LICENSE_BYTES, 'license') + bytes([region, country]) + bytes(6))
    assert len(tail) == PICTURE_TAIL_BYTES
    return tail


def parse_picture_entry(entry):
    """One 144-byte picture result (FindNextPicture, _V40, _V50).

    name[64], time DWORD (decoded as UTC like the catalog), size, then 60 bytes: card[40],
    plate colour, vehicle logo, file type, recognition result, license[16]. The legacy
    FindNextPicture copies the 60 bytes in that order; _V40/_V50 copy card, colour and logo,
    put byte 114 into byEventSearchStatus and bytes 115..132 from the recognition result on.
    """
    if type(entry) is not bytes or len(entry) != PICTURE_ENTRY_BYTES:
        raise UnmeasuredReply('Picture entry size not recognized.')
    size = struct.unpack_from('!I', entry, 68)[0]
    return {'name': entry[:PICTURE_NAME_BYTES].split(b'\0', 1)[0], 'time': wire.wall_clock(struct.unpack_from('!I', entry, 64)[0]),
            'size': size, 'card': entry[72:112], 'plate_color': entry[112], 'vehicle_logo': entry[113], 'file_type': entry[114],
            'recognition': entry[115], 'license': entry[116:132], 'trailer': entry[132:]}


# -- record labels --------------------------------------------------------------------
def label_search_tail(channel, start, end, *, name=b'', draw_frame=0):
    """Tail of 0x111158 (NET_DVR_FindRecordLabel): BE32 size 136, BE32 channel, times,
    name[40] (empty = all labels), draw-frame flag, zero padding."""
    _int(channel, 1, 64, 'channel'); _interval(start, end); _int(draw_frame, 0, 0xFF, 'draw-frame flag')
    tail = (struct.pack('!Ii', LABEL_TAIL_BYTES, channel) + wire.packed_time(start) + wire.packed_time(end)
            + _bytes(name, LABEL_NAME_BYTES, 'label name') + bytes([draw_frame])).ljust(LABEL_TAIL_BYTES, b'\0')
    return tail


def parse_label_entry(entry):
    """One 148-byte label result as NET_DVR_FindNextLabel fills NET_DVR_FINDLABEL_DATA:
    name[40], time DWORD (UTC calendar decode), identifier[64]; bytes 123, 126 and 127
    land in reserved output bytes and are returned raw with the rest."""
    if type(entry) is not bytes or len(entry) != LABEL_ENTRY_BYTES:
        raise UnmeasuredReply('Label entry size not recognized.')
    return {'name': entry[:LABEL_NAME_BYTES].split(b'\0', 1)[0], 'time': wire.wall_clock(struct.unpack_from('!I', entry, 40)[0]),
            'identifier': entry[44:108], 'trailer': entry[108:]}


def label_delete_tail(identifiers, *, mode=1):
    """Tail of 0x111157 (NET_DVR_DelRecordLabel): BE32 size 1608, mode, zero, BE16 count,
    20 slots of identifier[64] + 8 zero bytes, 160 zero bytes. Write-class."""
    _int(mode, 0, 0xFF, 'delete mode')
    if type(identifiers) not in (list, tuple) or not 1 <= len(identifiers) <= MAX_DELETE_LABELS:
        raise PlaybackError('1..20 label identifiers required.')
    tail = bytearray(struct.pack('!IBBH', LABEL_DELETE_TAIL_BYTES, mode, 0, len(identifiers)))
    for item in identifiers:
        tail += _bytes(item, LABEL_ID_BYTES, 'label identifier', allow_empty=False) + bytes(8)
    return bytes(tail.ljust(LABEL_DELETE_TAIL_BYTES, b'\0'))


def label_modify_tail(identifier, name):
    """Tail of 0x111165 (NET_DVR_ModifyRecordLabel): identifier[64], 32 zero bytes,
    new name[40], 40 zero bytes. Write-class."""
    return (_bytes(identifier, LABEL_ID_BYTES, 'label identifier', allow_empty=False) + bytes(32)
            + _bytes(name, LABEL_NAME_BYTES, 'label name') + bytes(40))


# -- locks by time --------------------------------------------------------------------
LOCK_ALL_CHANNELS = 0xFFFFFFFF
LOCK_ALL_TYPES = 0xFFFFFFFF
LOCK_FOREVER = 0xFFFFFFFF


def _time_ex(value):
    """NET_DVR_TIME_EX as the SDK serializes it: BE16 year, month, day, hour, minute,
    second, one zero byte. ``None`` = all zero (no unlock time point)."""
    if value is None:
        return bytes(8)
    _time(value, 'unlock time')
    return struct.pack('!H5Bx', value.year, value.month, value.day, value.hour, value.minute, value.second)


def time_lock_tail(channel, start, end, *, record_type=LOCK_ALL_TYPES, duration=LOCK_FOREVER, unlock_time=None):
    """Tail of 0x30114/0x30115 (Lock/UnlockFileByTime, NET_DVR_TIME_LOCK): BE32 size 76,
    times, channel (0xFFFFFFFF = all), record type, lock duration, TIME_EX, 4 zero bytes."""
    if channel != LOCK_ALL_CHANNELS:
        _int(channel, 1, 64, 'channel')
    _interval(start, end)
    _int(record_type, 0, 0xFFFFFFFF, 'record type'); _int(duration, 0, 0xFFFFFFFF, 'lock duration')
    tail = (struct.pack('!I', TIME_LOCK_TAIL_BYTES) + wire.packed_time(start) + wire.packed_time(end)
            + struct.pack('!III', channel, record_type, duration) + _time_ex(unlock_time) + bytes(4))
    assert len(tail) == TIME_LOCK_TAIL_BYTES
    return tail


def stream_info(channel, stream_id=b''):
    """NET_DVR_STREAM_INFO on the wire: BE32 72, stream id[32], BE32 channel, 32 zero bytes."""
    _int(channel, 1, 64, 'channel')
    return struct.pack('!I', 72) + _bytes(stream_id, STREAM_ID_BYTES, 'stream id') + struct.pack('!I', channel) + bytes(32)


def stream_time_lock_tail(channel, start, end, *, stream_id=b'', record_type=LOCK_ALL_TYPES, duration=LOCK_FOREVER,
                          unlock_time=None):
    """Tail of 0x30118/0x30119 (Lock/UnlockStreamFileByTime, NET_DVR_STREAM_TIME_LOCK):
    BE32 size 144, times, STREAM_INFO, record type, duration, TIME_EX, 4 zero bytes."""
    _interval(start, end)
    _int(record_type, 0, 0xFFFFFFFF, 'record type'); _int(duration, 0, 0xFFFFFFFF, 'lock duration')
    tail = (struct.pack('!I', STREAM_LOCK_TAIL_BYTES) + wire.packed_time(start) + wire.packed_time(end)
            + stream_info(channel, stream_id) + struct.pack('!II', record_type, duration) + _time_ex(unlock_time) + bytes(4))
    assert len(tail) == STREAM_LOCK_TAIL_BYTES
    return tail


def parse_lock_reply(frame):
    """Lock/unlock by time: only the positive 16-byte ACK is measured (SDK TRUE); a
    measured status 0/2 is WriteRejected; anything else is unmeasured."""
    return wire.parse_write_ack(frame)


# -- time span ------------------------------------------------------------------------
def time_span_tail(channel, *, record_type=0):
    """Tail of 0x116107 (NET_DVR_InquiryRecordTimeSpan): BE32 channel, BE32 68 (input
    structure size), record type, 63 zero bytes."""
    _int(channel, 1, 64, 'channel'); _int(record_type, 0, 0xFF, 'record type')
    return struct.pack('!IIB', channel, 68, record_type) + bytes(63)


def parse_time_span(body):
    """88-byte reply body with BE32 size word 88 (the only size the SDK accepted):
    begin and end as six BE DWORDs, record type at 52, 35 bytes the SDK zeroes."""
    if type(body) is not bytes or len(body) != TIME_SPAN_REPLY_BYTES or struct.unpack_from('!I', body)[0] != TIME_SPAN_REPLY_BYTES:
        raise UnmeasuredReply('Time-span reply shape not measured.')
    begin = struct.unpack_from('!6I', body, 4); finish = struct.unpack_from('!6I', body, 28)
    return {'begin': begin, 'end': finish, 'record_type': body[52]}


def time_span_sdk_view(body):
    """The NET_DVR_RECORD_TIME_SPAN bytes the SDK fills from the same reply."""
    parse_time_span(body)
    words = struct.unpack_from('!13I', body)
    return struct.pack('<13I', *words) + bytes([body[52]]) + bytes(35)


# -- reverse playback and V50 openings ------------------------------------------------
def reverse_by_name_tail(name):
    """Tail of 0x30123 (PlayBackReverseByName, _V50): the exact catalog name."""
    return wire.open_by_name_tail(name)


def reverse_by_time_tail(channel, start, end, *, stream_type=0):
    """Tail of 0x30124 (PlayBackReverseByTime_V40): the 64-byte PLAYCOND form of OPEN by
    time with the download flag cleared."""
    return wire.open_by_time_tail(channel, start, end, download=False, stream_type=stream_type)


def vod_v50_tail(channel, start, end, *, stream_type=0, draw_frame=0, volume_type=0, volume_num=0, file_index=0,
                 audio_file=0, course_file=0):
    """Tail of OPEN 0x30102 sent by PlayBackByTime_V50 (NET_DVR_VOD_PARA_V50 with the
    channel in its STREAM_INFO and NET_DVR_TIME_SEARCH_COND times). Measured positions:
    52 draw frame, 54 volume type, 55 volume number, 56..60 BE file index, 60 stream type,
    61 audio file, 62 course file. The stream id must be empty (a non-empty id changed the
    request form)."""
    for value, what in ((draw_frame, 'draw frame'), (volume_type, 'volume type'), (volume_num, 'volume number'),
                        (audio_file, 'audio file flag'), (course_file, 'course file flag')):
        _int(value, 0, 0xFF, what)
    _int(file_index, 0, 0xFFFFFF, 'file index')
    tail = bytearray(wire.open_by_time_tail(channel, start, end, download=False, stream_type=stream_type))
    tail[52] = draw_frame; tail[54] = volume_type; tail[55] = volume_num
    struct.pack_into('!I', tail, 56, file_index); tail[60] = stream_type
    tail[61] = audio_file; tail[62] = course_file
    return bytes(tail)


# -- legacy FindFile and V50 file entries ----------------------------------------------
def parse_legacy_entry(entry):
    """One 44-byte entry of the legacy 0x30100 search (NET_DVR_FindNextFile):
    name[32], start, end, size (BE DWORDs; times decoded like the 80-byte catalog)."""
    if type(entry) is not bytes or len(entry) != LEGACY_ENTRY_BYTES:
        raise UnmeasuredReply('Legacy catalog entry size not recognized.')
    name = entry[:32].split(b'\0', 1)[0]
    begin, finish, size = struct.unpack_from('!3I', entry, 32)
    begin, finish = wire.wall_clock(begin), wire.wall_clock(finish)
    if not name or finish < begin:
        raise UnmeasuredReply('Catalog entry metadata not valid.')
    return {'name': name, 'start': begin, 'end': finish, 'size': size}


class EntryStream(wire.SearchStream):
    """25/27/26 search blocks with a family-specific entry size and parser."""
    def __init__(self, size, parse):
        super().__init__(); self.size, self.parse = size, parse

    def feed(self, kind, payload):
        if self.done:
            raise UnmeasuredReply('Search block after the end block.')
        self.bytes += 8 + len(payload)
        if self.bytes > wire.MAX_SEARCH_BYTES:
            raise PlaybackError('Search result over the size limit: choose a shorter interval.')
        if kind == wire.SEARCH_BEGIN and not payload and not self.begun:
            self.begun = True; return []
        if kind == wire.SEARCH_END and not payload and self.begun:
            self.done = True; return []
        if kind != wire.SEARCH_ITEMS or not self.begun or len(payload) < 4:
            raise UnmeasuredReply('Search block not recognized.')
        count = struct.unpack_from('!I', payload)[0]
        if not 1 <= count <= wire.MAX_ENTRIES or len(payload) != 4 + count * self.size:
            raise UnmeasuredReply('Search block incomplete.')
        self.count += count
        if self.count > wire.MAX_ENTRIES:
            raise PlaybackError('Too many results: choose a shorter interval.')
        return [self.parse(payload[offset:offset + self.size]) for offset in range(4, len(payload), self.size)]


SMART_ENTRY_BYTES = 112


def parse_smart_entry(entry):
    """One 112-byte smart-search result (NET_DVR_SearchNextInfo): start and end as six BE
    DWORDs each (the SDK swaps them into NET_DVR_TIME); bytes 48..112 are returned raw
    (the SDK copied a few of them into its reserved bytes, not mapped)."""
    if type(entry) is not bytes or len(entry) != SMART_ENTRY_BYTES:
        raise UnmeasuredReply('Smart-search entry size not recognized.')
    try:
        start = datetime(*struct.unpack_from('!6I', entry, 0)); end = datetime(*struct.unpack_from('!6I', entry, 24))
    except ValueError:
        raise UnmeasuredReply('Smart-search entry times not valid.') from None
    return {'start': start, 'end': end, 'trailer': entry[48:]}


STREAMS = {SMART_SEARCH: (SMART_ENTRY_BYTES, parse_smart_entry), EVENT_SEARCH:(EVENT_ENTRY_BYTES, parse_event_entry), PICTURE_SEARCH: (PICTURE_ENTRY_BYTES, parse_picture_entry),
           LABEL_SEARCH: (LABEL_ENTRY_BYTES, parse_label_entry), wire.LEGACY_SEARCH: (LEGACY_ENTRY_BYTES, parse_legacy_entry),
           wire.SEARCH: (wire.ENTRY_BYTES, wire.parse_entry)}


def entry_stream(command):
    size, parse = STREAMS[command]
    return EntryStream(size, parse)


# -- smart search (legacy) --------------------------------------------------------------
def smart_search_tail(channel, start, end, *, cond_type=0, wide_channel=0, motion_cells=()):
    """Tail of 0x1110c1 (NET_DVR_SmartSearch, NET_DVR_SMARTSEARCH_PARAM).

    channel byte, search-condition type, a BE16 word (the WORD after them), start and
    stop as six BE DWORDs, then the 64 x 96 motion grid packed LSB first (cell r,c is bit
    (r*96+c) of bytes 52..820), 12 zero bytes. ``motion_cells``: (row, column) pairs.
    """
    _int(channel, 1, 0xFF, 'channel'); _int(cond_type, 0, 0, 'condition type (only the motion grid, 0, is measured)'); _int(wide_channel, 0, 0xFFFF, 'channel word')
    _interval(start, end)
    grid = bytearray(MOTION_ROWS * MOTION_COLUMNS // 8)
    if type(motion_cells) not in (list, tuple, set, frozenset):
        raise PlaybackError('Invalid motion cells.')
    for cell in motion_cells:
        if type(cell) is not tuple or len(cell) != 2:
            raise PlaybackError('Motion cells are (row, column) pairs.')
        row, column = _int(cell[0], 0, MOTION_ROWS - 1, 'row'), _int(cell[1], 0, MOTION_COLUMNS - 1, 'column')
        bit = row * MOTION_COLUMNS + column
        grid[bit // 8] |= 1 << (bit % 8)
    tail = struct.pack('!BBH', channel, cond_type, wide_channel) + wire.packed_time(start) + wire.packed_time(end) + bytes(grid) + bytes(12)
    assert len(tail) == SMART_TAIL_BYTES
    return tail



