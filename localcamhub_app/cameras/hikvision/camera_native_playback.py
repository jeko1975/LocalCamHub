# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Private native playback family: pure serializers, parsers and guards. No I/O.

Every wire form here was captured from the original HCNetSDK V6.1.9.4 on a loopback
fake device with synthetic inputs (tools/playback_sdk_capture.py, fixture
test_playback_sdk_fixtures.json, 2026-11-27) and, for search/download, is also the
form the production microSD path already uses with real cameras:

* search 0x111040 (FindFile_V30/_V40): 148-byte tail = channel, file type, lock
  state, use-card word, first 20 card bytes, start, end, then the V40 extension
  (quick-search byte at 86, stream-type byte at 116); positive ACK, blocks 25/27/26,
  80-byte entries: name[32], start, end, size, card[32], lock byte, one unmapped
  byte, quick-search byte, stream-type byte;
* OPEN by time 0x30102: channel, start, end, 4 flag bytes (byte 1 = 1 for
  GetFileByTime*, 0 for PlayBackByTime*), byte 60 = stream type; OPEN by name
  0x30101 = exact name; START 0x30103 + BE offset (0 only); keepalive 0x30109;
  PAUSE 0x30107, RESTART 0x30108, SETPOS 0x30105 + BE percent, SETTIME 0x30120 +
  NET_DVR_TIME, SETSPEED 0x30122 + BE kbps (the SDK wraps SETPOS/SETTIME between
  PAUSE and RESTART); STOP = connection close, no packet;
* LockFileByName 0x30112 / UnlockFileByName 0x30113: 548-byte tail, name in a
  32-byte NUL-terminated field; UpdateRecordIndex 0x116108 + BE channel.

The SDK silently truncates card numbers to 20 bytes and lock names to 31; the
native serializers refuse longer values instead of acting on a different value.
Everything without a captured form raises ``UnmeasuredWire`` before any byte is
produced. Write-class operations check the private ``_allow_write`` argument first.
No SDK error code is invented: unknown replies raise ``UnmeasuredReply`` and are
never retried. FindNextFile codes and data-callback types come from pyEzvizApi
``pyezvizapi/hcnetsdk.py`` rev. 06d7783509da10ced86cd04c1ae842a996b08070
(Apache-2.0); control codes from the official NET_DVR_PlayBackControl_V40 page.
"""
from datetime import datetime, timezone
import struct

from localcamhub_app.cameras.hikvision import camera_native_download_name as by_name

# Wire commands (control family 0x63000000, built by camera_native.Session.command).
SEARCH = 0x111040
LEGACY_SEARCH = 0x30100
OPEN_BY_NAME = by_name.COMMAND
OPEN_BY_TIME = 0x30102
START = 0x30103
SETPOS_WIRE = 0x30105
PAUSE_WIRE = 0x30107
RESTART_WIRE = 0x30108
KEEPALIVE = 0x30109
LOCK_BY_NAME = 0x30112
UNLOCK_BY_NAME = 0x30113
SETTIME_WIRE = 0x30120
SETSPEED_WIRE = 0x30122
UPDATE_INDEX = 0x116108
KEEPALIVE_SECONDS = 2

# Block kinds of the search stream and of the media stream.
SEARCH_BEGIN, SEARCH_ITEMS, SEARCH_END = 25, 27, 26
MEDIA_HEADER, MEDIA_DATA, MEDIA_END = 19, 20, 21
ENTRY_BYTES = 80
NAME_BYTES = 32
CARD_WIRE_BYTES = 20
SEARCH_TAIL_BYTES = 148
OPEN_BY_TIME_TAIL_BYTES = 64
LOCK_TAIL_BYTES = 548
LOCK_NAME_MAX = 31
MAX_SEARCH_BYTES = 4 * 1024 ** 2
MAX_ENTRIES = 10000
MAX_TRANSFER_BYTES = 900 * 1024 ** 2

FILE_TYPE_ALL = 0xFF
LOCK_STATE_ALL = 0xFF

# NET_DVR_FindNextFile* return codes (client-side states of a search handle).
FIND_SUCCESS = 1000
FIND_NO_FILE = 1001
FIND_IS_FINDING = 1002
FIND_NO_MORE = 1003
FIND_EXCEPTION = 1004

# Play data callback types (pyEzvizApi HcNetSdkRealDataType; 1 and 2 seen on the bench).
SYSHEAD = 1
STREAMDATA = 2

# NET_DVR_PlayBackControl(_V40) codes.
PLAYSTART = 1
PLAYSTOP = 2
PLAYPAUSE = 3
PLAYRESTART = 4
PLAYFAST = 5
PLAYSLOW = 6
PLAYNORMAL = 7
PLAYFRAME = 8
PLAYSTARTAUDIO = 9
PLAYSTOPAUDIO = 10
PLAYAUDIOVOLUME = 11
PLAYSETPOS = 12
PLAYGETPOS = 13
PLAYGETTIME = 14
PLAYGETFRAME = 15
GETTOTALFRAMES = 16
GETTOTALTIME = 17
THROWBFRAME = 20
SETSPEED = 24
PLAY_KEEPALIVE = 25
PLAYSETTIME = 26
PLAYGETTOTALLEN = 27
PLAY_FORWARD = 29
PLAY_REVERSE = 30
SET_TRANS_TYPE = 32
PLAY_CONVERT = 33
START_DRAWFRAME = 34
STOP_DRAWFRAME = 35
CHANGEWNDRESOLUTION = 36
VOD_DRAG_ING = 37
VOD_DRAG_END = 38
CONTROL_CODES = frozenset({
    PLAYSTART, PLAYSTOP, PLAYPAUSE, PLAYRESTART, PLAYFAST, PLAYSLOW, PLAYNORMAL, PLAYFRAME,
    PLAYSTARTAUDIO, PLAYSTOPAUDIO, PLAYAUDIOVOLUME, PLAYSETPOS, PLAYGETPOS, PLAYGETTIME,
    PLAYGETFRAME, GETTOTALFRAMES, GETTOTALTIME, THROWBFRAME, SETSPEED, PLAY_KEEPALIVE,
    PLAYSETTIME, PLAYGETTOTALLEN, PLAY_FORWARD, PLAY_REVERSE, SET_TRANS_TYPE, PLAY_CONVERT,
    START_DRAWFRAME, STOP_DRAWFRAME, CHANGEWNDRESOLUTION, VOD_DRAG_ING, VOD_DRAG_END})
# Codes for which the SDK sent a request on the bench.
WIRE_CONTROLS = frozenset({PLAYSTART, PLAYPAUSE, PLAYRESTART, PLAYSETPOS, PLAYSETTIME, SETSPEED})
# Codes the SDK accepted without sending anything: renderer-side effects.
RENDERER_CONTROLS = frozenset({PLAYFAST, PLAYSLOW, PLAYNORMAL, PLAYSTARTAUDIO, PLAYSTOPAUDIO, PLAYGETTOTALLEN})
# Codes the SDK accepted without sending anything and the native session answers itself.
LOCAL_CONTROLS = frozenset({PLAYSTOP, PLAYGETPOS, PLAY_KEEPALIVE})


class PlaybackError(ValueError):
    """Invalid argument or unusable reply; nothing is retried."""


class UnmeasuredWire(PlaybackError):
    """No captured wire form exists for this request: nothing was or will be sent."""


class UnmeasuredReply(PlaybackError):
    """Reply shape never measured: fail closed, no SDK error code is inferred."""


class SearchRefused(PlaybackError):
    """Search ACK other than a positive form."""


class DeviceBusy(PlaybackError):
    """Busy refusal of an OPEN (44, 0x3a000000, 18, 0) + 24 zero + BE 40 (SDK error 5)."""


class WriteBlocked(PlaybackError):
    """Write-class call without the private explicit ``_allow_write=True``."""


class WriteRejected(PlaybackError):
    """Negative status in the ACK header (the SDK fails too). Never retried."""
    def __init__(self, message, status):
        super().__init__(message); self.status = status


class RendererOnly(PlaybackError):
    """The SDK handles this control in its local renderer and sends nothing; the
    native session has no renderer, so it refuses instead of faking an effect."""


def _int(value, low, high, what):
    if type(value) is not int or not low <= value <= high:
        raise PlaybackError('Invalid %s.' % what)
    return value


def _naive(value, what):
    # Camera wall-clock time, as in the production search: never a UTC instant.
    if type(value) is not datetime or value.tzinfo is not None or value.microsecond:
        raise PlaybackError('Invalid %s: naive camera wall-clock datetime required.' % what)
    if not 2000 <= value.year <= 2037:
        raise PlaybackError('Invalid %s.' % what)
    return value


def packed_time(value):
    """NET_DVR_TIME on the wire: six big-endian DWORDs (same as camera_native)."""
    return struct.pack('!6I', value.year, value.month, value.day, value.hour, value.minute, value.second)


def _interval(start, end):
    _naive(start, 'start time'); _naive(end, 'end time')
    if end <= start:
        raise PlaybackError('End time must follow start time.')


def search_tail(channel, start, end, *, file_type=FILE_TYPE_ALL, lock_state=LOCK_STATE_ALL,
                card_number=None, quick_search=0, stream_type=0, draw_frame=0, find_type=0,
                special_find_type=0, volume_num=0, device_guid=b'', audio_file=0):
    """Tail of the 0x111040 search, byte-identical to FindFile_V30/_V40/_V50.

    ``card_number`` (bytes, 1..20) sets the use-card word; the SDK keeps only the
    first 20 bytes of its 32-byte field, so longer values are refused here.
    ``quick_search`` and ``stream_type`` are the two FILECOND_V40 extension bytes
    observed at tail offsets 86 and 116 (names follow the public structure order).
    FindFile_V50 also moves draw-frame (84), find type (85), special find type (87),
    BE volume number (88..92), working-device GUID (92..108) and the audio-file flag
    (117) there (black-box byte perturbation, 2026-11-27); its lock state is a byte.
    The special-find union (108..116) is not produced: special find type must be 0.
    """
    _int(channel, 1, 64, 'channel'); _interval(start, end)
    _int(file_type, 0, 0xFFFFFFFF, 'file type'); _int(lock_state, 0, 0xFFFFFFFF, 'lock state')
    _int(quick_search, 0, 0xFF, 'quick search flag'); _int(stream_type, 0, 0xFF, 'stream type')
    _int(draw_frame, 0, 0xFF, 'draw frame'); _int(find_type, 0, 0xFF, 'find type'); _int(audio_file, 0, 0xFF, 'audio file flag')
    _int(special_find_type, 0, 0, 'special find type'); _int(volume_num, 0, 0xFFFFFFFF, 'volume number')
    if type(device_guid) is not bytes or len(device_guid) > 16:
        raise PlaybackError('Invalid working-device GUID: up to 16 bytes.')
    card = b''
    if card_number is not None:
        if type(card_number) is not bytes or not 1 <= len(card_number) <= CARD_WIRE_BYTES or b'\0' in card_number:
            raise PlaybackError('Invalid card number: 1..20 bytes without NUL.')
        card = card_number
    tail = bytearray(struct.pack('!4I', channel, file_type, lock_state, 1 if card else 0) + card.ljust(CARD_WIRE_BYTES, b'\0')
                     + packed_time(start) + packed_time(end) + bytes(64))
    tail[84] = draw_frame; tail[85] = find_type; tail[86] = quick_search; tail[87] = special_find_type
    struct.pack_into('!I', tail, 88, volume_num); tail[92:108] = device_guid.ljust(16, b'\0')
    tail[116] = stream_type; tail[117] = audio_file
    assert len(tail) == SEARCH_TAIL_BYTES
    return bytes(tail)


def legacy_search_tail(channel, start, end, *, file_type=FILE_TYPE_ALL):
    """Tail of 0x30100 sent by the legacy NET_DVR_FindFile (also FindFileByCard type 0).

    Its reply entries are 44 bytes (name, start, end, size), not the 80-byte form;
    camera_native_playback_ext.parse_legacy_entry decodes them (FindNextFile).
    """
    _int(channel, 1, 64, 'channel'); _interval(start, end); _int(file_type, 0, 0xFFFFFFFF, 'file type')
    return struct.pack('!2I', channel, file_type) + bytes(24) + packed_time(start) + packed_time(end)


def parse_search_ack(header, body=b''):
    """Positive search ACK: family 1, status 1, no body, size word 16 or 0.

    The SDK accepts size 16 and fails with error 43 on size 0; the production path
    reads size 0 from real cameras. Both are accepted; any other form is a refusal.
    """
    if type(header) is not bytes or len(header) != 16:
        raise UnmeasuredReply('Search reply header not recognized.')
    size, family, status, _ = struct.unpack('!4I', header)
    if size in (0, 16) and family == 1 and status == 1 and not body:
        return True
    raise SearchRefused('Search refused by the camera.')


def wall_clock(word):
    """Unix-like DWORD of the catalog -> naive camera wall-clock datetime."""
    return datetime.fromtimestamp(word, timezone.utc).replace(tzinfo=None)


def parse_entry(item):
    """One 80-byte catalog entry, decoded as FindNextFile_V30/_V40 do.

    The SDK copies bytes 44..76 to sCardNum, 76 to byLocked, 78 to byQuickSearch and
    79 to byStreamType. Byte 77 is kept raw: the SDK reported byFileType 132 for every
    synthetic entry (0 when quick-search was set), so its source is not mapped and no
    file type is returned. There is no size high word in this form.
    """
    if type(item) is not bytes or len(item) != ENTRY_BYTES:
        raise UnmeasuredReply('Catalog entry size not recognized.')
    name = item[:NAME_BYTES].split(b'\0', 1)[0]
    begin, finish, size = struct.unpack_from('!3I', item, NAME_BYTES)
    begin, finish = wall_clock(begin), wall_clock(finish)
    if not name or finish < begin:
        raise UnmeasuredReply('Catalog entry metadata not valid.')
    return {'name': name, 'start': begin, 'end': finish, 'size': size, 'card': item[44:76], 'locked': item[76],
            'quick_search': item[78], 'stream_type': item[79], 'unmapped_byte': item[77]}


class SearchStream:
    """State machine of the 25/27/26 search blocks; ``feed`` returns new entries."""
    def __init__(self):
        self.begun = False; self.done = False; self.bytes = 0; self.count = 0

    def feed(self, kind, payload):
        if self.done:
            raise UnmeasuredReply('Search block after the end block.')
        self.bytes += 8 + len(payload)
        if self.bytes > MAX_SEARCH_BYTES:
            raise PlaybackError('Search result over the size limit: choose a shorter interval.')
        if kind == SEARCH_BEGIN and not payload and not self.begun:
            self.begun = True; return []
        if kind == SEARCH_END and not payload and self.begun:
            self.done = True; return []
        if kind != SEARCH_ITEMS or not self.begun or len(payload) < 4:
            raise UnmeasuredReply('Search block not recognized.')
        count = struct.unpack_from('!I', payload)[0]
        if not 1 <= count <= MAX_ENTRIES or len(payload) != 4 + count * ENTRY_BYTES:
            raise UnmeasuredReply('Search block incomplete.')
        self.count += count
        if self.count > MAX_ENTRIES:
            raise PlaybackError('Too many files: choose a shorter interval.')
        return [parse_entry(payload[offset:offset + ENTRY_BYTES]) for offset in range(4, len(payload), ENTRY_BYTES)]


def open_by_time_tail(channel, start, end, *, download=True, stream_type=0):
    """Tail of OPEN 0x30102: GetFileByTime/_V40 (download) or PlayBackByTime/_V40.

    The second flag byte is 1 for downloads and 0 for playback; byte 60 carries the
    PLAYCOND stream type (0, 1 and 2 captured).
    """
    _int(channel, 1, 64, 'channel'); _interval(start, end); _int(stream_type, 0, 0xFF, 'stream type')
    if type(download) is not bool:
        raise PlaybackError('download must be a bool.')
    tail = bytearray(struct.pack('!I', channel) + packed_time(start) + packed_time(end) + bytes([0, int(download), 0, 0]) + bytes(8))
    tail[60] = stream_type
    assert len(tail) == OPEN_BY_TIME_TAIL_BYTES
    return bytes(tail)


def open_by_name_tail(name):
    """Tail of OPEN 0x30101: exact catalog name (1..32 safe ASCII bytes)."""
    try:
        return by_name.request(name)[1]
    except by_name.DownloadNameError:
        raise PlaybackError('Invalid file name.') from None


def parse_open_ack(frame):
    """Exactly the two measured OPEN replies. Busy raises DeviceBusy (no retry)."""
    if type(frame) is not bytes or len(frame) < 16:
        raise UnmeasuredReply('OPEN reply not recognized.')
    header = struct.unpack('!4I', frame[:16])
    if header == (16, 0x29000000, 1, 0) and len(frame) == 16:
        return True
    if header == (44, 0x3a000000, 18, 0) and frame[16:] == bytes(24) + struct.pack('!I', 40):
        raise DeviceBusy('Camera busy: the request was refused, try again later.')
    raise UnmeasuredReply('OPEN reply not recognized.')


def start_tail(offset=0):
    """START 0x30103 tail. The SDK documents a 4-byte start offset; only 0 was captured."""
    _int(offset, 0, 0xFFFFFFFF, 'start offset')
    if offset:
        raise UnmeasuredWire('Only START offset 0 has a captured wire form.')
    return struct.pack('!I', offset)


def keepalive_tail():
    return bytes(4)


class MediaStream:
    """State machine of the 19/20/21 media blocks (download and playback).

    ``feed`` returns ``(data_type, payload)`` for the data callback, or ``None`` on
    the end block. The first block must be the IMKH system header with the measured
    16-byte prefix; data before it, a second header or a non-empty end are refused.
    """
    def __init__(self, minimum=1024):
        self.header = None; self.done = False; self.bytes = 0; self.blocks = 0; self.minimum = minimum

    def feed(self, kind, payload):
        if self.done:
            raise UnmeasuredReply('Media block after the end block.')
        self.blocks += 1
        if kind == MEDIA_HEADER and self.header is None:
            if len(payload) < 20 or struct.unpack_from('!I', payload, 12)[0] != len(payload) - 16 or payload[16:20] != b'IMKH':
                raise UnmeasuredReply('Media system header not supported.')
            self.header = payload[16:]; self.bytes += len(self.header)
            return SYSHEAD, self.header
        if kind == MEDIA_DATA and self.header is not None:
            self.bytes += len(payload)
            return STREAMDATA, payload
        if kind == MEDIA_END and not payload and self.header is not None and self.bytes >= self.minimum:
            self.done = True
            return None
        raise UnmeasuredReply('Media block not recognized or stream incomplete.')


def control_request(code, value=None, *, by_name=False):
    """PlayBackControl code -> list of (wire command, tail) the SDK sends, in order.

    An empty list means the SDK sent nothing and the native session answers itself
    (STOP, GETPOS, KEEPALIVE). Renderer-only codes raise RendererOnly; codes never
    exercised raise UnmeasuredWire. SETPOS was captured on a by-name handle and
    SETTIME on a by-time handle only, so each is refused on the other kind.
    """
    _int(code, 0, 0xFFFFFFFF, 'control code')
    if code not in CONTROL_CODES:
        raise PlaybackError('Unknown playback control code.')
    if code == PLAYSTART:
        return [(START, start_tail(0 if value is None else value))]
    if code in LOCAL_CONTROLS or code in (PLAYPAUSE, PLAYRESTART):
        if value is not None:
            raise PlaybackError('This playback control takes no input value.')
        if code == PLAYPAUSE:
            return [(PAUSE_WIRE, bytes(4))]
        if code == PLAYRESTART:
            return [(RESTART_WIRE, bytes(4))]
        return []
    if code in RENDERER_CONTROLS:
        raise RendererOnly('Playback control %d is handled by the SDK renderer; no device request.' % code)
    if code == PLAYSETPOS:
        if not by_name:
            raise UnmeasuredWire('SETPOS was captured on by-name playback only.')
        _int(value, 0, 100, 'position percent')
        return [(PAUSE_WIRE, bytes(4)), (SETPOS_WIRE, struct.pack('!I', value)), (RESTART_WIRE, bytes(4))]
    if code == PLAYSETTIME:
        if by_name:
            raise UnmeasuredWire('SETTIME was captured on by-time playback only.')
        _naive(value, 'playback time')
        return [(PAUSE_WIRE, bytes(4)), (SETTIME_WIRE, packed_time(value)), (RESTART_WIRE, bytes(4))]
    if code == SETSPEED:
        _int(value, 256, 0xFFFFFFFF, 'speed kbps')
        return [(SETSPEED_WIRE, struct.pack('!I', value))]
    raise UnmeasuredWire('Playback control %d has no measured wire form.' % code)


def lock_tail(name):
    """LockFileByName/UnlockFileByName tail: name in a 32-byte NUL-terminated field,
    zero padding to 548 bytes. Names over 31 bytes are refused (the SDK truncates)."""
    if type(name) is not bytes or not 1 <= len(name) <= LOCK_NAME_MAX:
        raise PlaybackError('Invalid file name.')
    open_by_name_tail(name)  # same safe-name policy as by-name OPEN
    return name.ljust(LOCK_TAIL_BYTES, b'\0')


def update_index_tail(channel):
    return struct.pack('!I', _int(channel, 1, 64, 'channel'))


def parse_write_ack(frame):
    """ACK of lock/unlock/update-index.

    (16, 1, 1, 0) is the positive control ACK measured on the cameras for SETs and
    accepted by the SDK; header status 0 or 2 made the SDK fail (WriteRejected, raw
    status kept, no error mapping); anything else is unmeasured.
    """
    if type(frame) is not bytes or len(frame) != 16:
        raise UnmeasuredReply('Write reply not recognized.')
    size, family, status, returned = struct.unpack('!4I', frame)
    if (size, family, status, returned) == (16, 1, 1, 0):
        return True
    if size == 16 and family == 1 and returned == 0 and status in (0, 2):
        raise WriteRejected('The camera rejected the request.', status)
    raise UnmeasuredReply('Write reply not recognized.')


# SDK entry points of the family that have no measured wire form (or, for the legacy
# FindFile pair, no measured reply form). The native stand-in raises UnmeasuredWire;
# write-class ones check _allow_write first.
# The forms measured later (event, picture, label, smart and legacy searches, V50 and
# reverse openings, locks by time, label delete/modify) are in camera_native_playback_ext;
# PlayBackByTime_NEW, ClosePlayBack, the backup family, the local-output playback and
# SetPlaybackResponseCallBack in camera_native_playback_rest; PlaybackRequest and
# SmartSearch_V40 in camera_native_devfam (layouts); PlayBackCaptureFile and
# SetPlayBackESCallBack in camera_native_render_client.
WRITE_CLASS = frozenset({'NET_DVR_InsertRecordLabel'})
UNMEASURED_READS = frozenset({
    'NET_DVR_GetFileByName_V50', 'NET_DVR_PlaybackGetNPQStat', 'NET_DVR_PlaybackSetNPQNotifyParam',
    'NET_DVR_SetPlayBackSecretKey'})


def refuse(name, *, _allow_write=False):
    """Native stand-in for an SDK entry point without a measured wire form.

    Never returns. For write-class names the private ``_allow_write`` must be
    exactly True before even the wire question is considered, so a missing
    opt-in is always reported as WriteBlocked.
    """
    if name in WRITE_CLASS:
        if _allow_write is not True:
            raise WriteBlocked('%s is a write-class operation: private _allow_write=True required.' % name)
        raise UnmeasuredWire('%s has no measured wire form: nothing sent.' % name)
    if name in UNMEASURED_READS:
        raise UnmeasuredWire('%s has no measured wire form: nothing sent.' % name)
    raise PlaybackError('Not an unmeasured playback-family entry point.')
