# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Remaining playback-family forms measured on 2026-11-27 (private candidate, no SDK).

Measured with the original HCNetSDK V6.1.9.4 on loopback fake devices with synthetic data
(tools/fn_preview_alarm_sdk_capture.py -> test_fn_preview_alarm_sdk_fixtures.json).
Nothing here was sent to a camera; no production route imports it.

* NET_DVR_PlayBackByTime_NEW(lUserID, lChannel, lpStart, lpStop, a, b): the two values the
  earlier bench saw as "varying" are the 5th and 6th arguments. OPEN 0x3010c, 60-byte
  tail = channel BE32, start and stop as six BE32 words each, a BE32, b BE32 (low 32
  bits). Status 1 -> handle; 0/2/closed -> SDK errors 9/2/9. What follows the OPEN
  (START, media) was not measured for this entry point.
* NET_DVR_ClosePlayBack(lUserID, value): 0x111430 + value BE32 on a short connection;
  status 1 -> TRUE; 0/2/23/body/closed -> 9/2/49/43/9; an unknown user id -> 47.
* NET_DVR_InsertRecordLabel(lPlayHandle, NET_DVR_RECORD_LABEL, NET_DVR_LABEL_IDENTIFY):
  on the playback connection 0x111156 = 16-byte token + dwSize BE32 (112) + time as six
  BE32 + byQuickAdd + 3 zero bytes + sLabelName[40] + 40 zero bytes, then 0x111154 = the
  same token + 20 zero bytes. The token is a fresh random GUID per call (Windows GUID
  byte order, version 4): ``label_token()`` makes one the same way. Replies (bench
  2026-11-28, tools/rest_functions_sdk_capture.py section 'record_label'): the SDK sends the
  two packets back to back and returns TRUE at once whatever the device answers to either
  (ACK, status 0/2/13/23, a body of 16..200 bytes, silence or a closed connection); it
  zeroes the first 64 bytes of NET_DVR_LABEL_IDENTIFY and fills nothing else.
  ``insert_record_label`` does the same on a playback handle (behind ``_allow_write``).
* NET_DVR_GetFileByName_V50: see ``get_file_by_name_v50`` below.
* Local-output playback (PlayBackByName/ByTimeLocDisplay, PlayControlLocDisplay,
  StopLocDisplayPlay) and the backup family: see their sections below
  (tools/rest_functions_sdk_capture.py, tools/devfam_functions_sdk_capture.py).
"""
from __future__ import annotations
from datetime import datetime
import struct
import uuid

from localcamhub_app.cameras.hikvision import camera_native_playback as wire
from localcamhub_app.cameras.hikvision import camera_native_playback_session as session_api

PLAYBACK_BY_TIME_NEW = 0x3010c
CLOSE_PLAYBACK = 0x111430
LABEL_INSERT = 0x111156
LABEL_INSERT_COMMIT = 0x111154
RECORD_LABEL_SIZE = 112
REPLY_ERRORS = {0: 9, 2: 2, 23: 49}
SDK_ERROR_BUFFER = 43
SDK_ERROR_RECV = 9


class PlaybackRestRefused(wire.PlaybackError):
    def __init__(self, message, sdk_error=None):
        super().__init__(message); self.sdk_error = sdk_error


def _u32(value, name):
    if type(value) is not int:
        raise wire.PlaybackError('Invalid %s.' % name)
    return value & 0xffffffff


def by_time_new_tail(channel, start, end, value5=0, value6=0):
    wire._int(channel, 1, 0xFFFFFFFF, 'channel'); wire._interval(start, end)
    return (struct.pack('!I', channel) + wire.packed_time(start) + wire.packed_time(end)
            + struct.pack('!2I', _u32(value5, 'argument 5'), _u32(value6, 'argument 6')))


def close_playback_tail(value):
    return struct.pack('!I', _u32(value, 'value'))


def _status(header, body):
    size, family, status, returned = struct.unpack('!4I', header)
    if status == 1 and size == 16:
        return True
    if status == 1:
        raise PlaybackRestRefused('Reply body not accepted by the SDK.', SDK_ERROR_BUFFER)
    if size == 16 and status in REPLY_ERRORS:
        raise PlaybackRestRefused('The camera refused the request.', REPLY_ERRORS[status])
    raise wire.UnmeasuredReply('Reply not recognized.')


def close_play_back(session, value, *, _allow_control=False):
    """NET_DVR_ClosePlayBack: one request, never retried."""
    if _allow_control is not True:
        raise wire.WriteBlocked('ClosePlayBack acts on device playback state: _allow_control=True required.')
    packet = session.command(CLOSE_PLAYBACK, close_playback_tail(value))
    with session.wire() as transport:
        transport.send(packet)
        try:
            header = transport.read(16)
        except Exception:
            raise PlaybackRestRefused('Connection closed before the reply.', SDK_ERROR_RECV) from None
        size = int.from_bytes(header[:4], 'big')
        body = transport.read(size - 16) if 16 < size <= 16 + 4096 else b''
        return _status(header, body)


class _NewTransfer(session_api.Transfer):
    def __init__(self, session, tail, **options):
        super().__init__(session, wire.OPEN_BY_TIME, tail, **options)
        self.command = PLAYBACK_BY_TIME_NEW


def play_back_by_time_new(session, channel, start, end, value5=0, value6=0, on_data=None, **options):
    """PlayBackByTime_NEW handle (OPEN 0x3010c checked like the other OPENs; not started)."""
    return _NewTransfer(session, by_time_new_tail(channel, start, end, value5, value6), on_data=on_data, **options).open()


def label_token():
    """A random GUID in the byte order the SDK used (Windows GUID layout, version 4)."""
    return uuid.uuid4().bytes_le


def is_label_token(token):
    if type(token) is not bytes or len(token) != 16:
        return False
    value = uuid.UUID(bytes_le=token)
    return value.version == 4 and value.variant == uuid.RFC_4122


def insert_label_tails(token, when, name, *, quick_add=0):
    """(0x111156 tail, 0x111154 tail) of InsertRecordLabel, byte-identical to the SDK's
    for the same token."""
    if not is_label_token(token):
        raise wire.PlaybackError('Invalid label token.')
    if type(when) is not datetime:
        raise wire.PlaybackError('Invalid label time.')
    wire._naive(when, 'label time')
    if type(name) is not bytes or len(name) > 40 or quick_add not in (0, 1):
        raise wire.PlaybackError('Invalid label name or flag.')
    first = token + struct.pack('!I', RECORD_LABEL_SIZE) + wire.packed_time(when) + bytes((quick_add, 0, 0, 0)) + name.ljust(40, b'\0') + bytes(40)
    return first, token + bytes(20)


LABEL_IDENTIFY_ZEROED = 64


def insert_record_label(transfer, when, name, *, quick_add=0, token=None, _allow_write=False):
    """InsertRecordLabel on an open playback handle (``camera_native_playback_session.Transfer``):
    the two packets on its connection, nothing read back, as the SDK did. The result says
    what the SDK reported: TRUE and a zeroed 64-byte LABEL_IDENTIFY; whether the device
    stored the label is unknown (``device_state_verified`` False). Never retried."""
    if _allow_write is not True:  # checked before any other argument
        raise wire.WriteBlocked('InsertRecordLabel writes a label on the device: _allow_write=True required.')
    first, second = insert_label_tails(label_token() if token is None else token, when, name, quick_add=quick_add)
    transfer._send(LABEL_INSERT, first)
    transfer._send(LABEL_INSERT_COMMIT, second)
    return {'ok': True, 'identify': bytes(LABEL_IDENTIFY_ZEROED), 'device_state_verified': False}

# NET_DVR_GetFileByName_V50(lUserID, structure), measured black-box on 2026-11-28
# (tools/rest_functions_sdk_capture.py section 'file_by_name_v50'): the structure starts with
# two pointers, the device file name at offset 0 and the local file name at offset 8 (either
# NULL -> 17; a NULL structure crashed the SDK). A nonzero byte at offset 16 gives error 7
# with nothing sent on port 8000 (the path it selects was not measured); bytes 17 and later
# are ignored. Otherwise the SDK sends exactly the OPEN 0x30101 of GetFileByName for the same
# name (names of 1, 13, 32 and 33 bytes compared; a 100-byte name is cut to 99 bytes, where
# GetFileByName sends 100), the busy reply gives 5 for both, and a whole download (START,
# progress 0 -> 100, StopGetFile) wrote the same file as GetFileByName.
V50_NAME_LIMIT = 99


def get_file_by_name_v50(session, name, path, *, byte16=0, **options):
    """GetFileByName_V50 equivalent: the GetFileByName download (``get_file_by_name``) with the
    V50 checks; names past the native 32-byte catalog limit are refused like GetFileByName."""
    if name is None or path is None:
        raise PlaybackRestRefused('Device or local file name missing.', 17)
    if byte16 != 0:
        raise wire.PlaybackError('Byte 16 of the V50 structure selects a form not measured (SDK error 7).')
    if type(name) is bytes:
        name = name[:V50_NAME_LIMIT]
    return session_api.get_file_by_name(session, name, path, **options)

class PlaybackResponseCallbacks:
    """SetPlaybackResponseCallBack: the SDK returned TRUE for any arguments (also none or an
    unknown user), sent nothing and never called the callback, not even after an accepted
    PlaybackRequest (tools/rest_functions_sdk_capture.py section 'response_callbacks')."""
    def __init__(self):
        self.callback = None

    def set(self, *args):
        self.callback = args or None
        return True


def playback_request(device, request, *, _allow_control=False):
    """NET_DVR_PlaybackRequest sent once (camera_native_devfam.passive_request). Byte 0 of
    the 1024-byte request selects the measured form (1 -> 0x30101, 2 -> 0x30102); other
    forms are refused (NotMeasured). On the bench the SDK returned TRUE on the empty ACK,
    reset the connection at once and wrote the request token (its client tick, little
    endian) into the caller's structure at offset 252; no media follows. Returns
    {'accepted': True, 'token': ...}."""
    from localcamhub_app.cameras.hikvision import camera_native_devfam as devfam
    if _allow_control is not True:  # checked before any other argument
        raise devfam.OptInRequired('Richiesta di flusso al dispositivo: serve _allow_control=True esplicito.')
    if type(request) is not bytes or not request or request[0] not in (1, 2):
        raise devfam.NotMeasured('Forma di PlaybackRequest non misurata.')
    return devfam.passive_request(device, 'NET_DVR_PlaybackRequest:%d' % request[0], {}, request, _allow_control=True)


def smart_search_v40(device, condition):
    """NET_DVR_SmartSearch_V40 with its SearchNextInfo results, through the measured form in
    camera_native_devfam (6240-byte condition; the byte at 76 selects the search type: 0 =
    motion grid sent as bits, 4..255 = no union, 1..3 refused with NotMeasured)."""
    from localcamhub_app.cameras.hikvision import camera_native_devfam as devfam
    return devfam.search(device, 'NET_DVR_SmartSearch_V40', {}, condition)


# ------------------------------------------------------------------ device local output
# Playback on the device's own video output (measured 2026-11-27,
# tools/rest_functions_sdk_capture.py section 'locdisplay'). One short connection per
# call, no handle: status 1 without body -> TRUE; a body -> 43; status 0/2/13 -> 9/2/23;
# closed -> 9.
# * PlayBackByNameLocDisplay(user, name): 0x30301 + the name bytes up to its NUL (no
#   padding, no terminator; 0..1000 bytes and an unterminated 8 KiB buffer were sent whole).
# * PlayBackByTimeLocDisplay(user, channel, start, stop): the same 0x30301 with channel
#   BE32 + start + stop (six BE32 words each). Refused locally (17) unless every field is a
#   real Gregorian date and time (hour 24 also passed) and stop >= start in time order.
# * PlayControlLocDisplay(user, code): codes 5, 6, 7, 8, 18, 19 send 0x30303, 0x30304,
#   0x30306, 0x30305, 0x30308, 0x30307 with no tail; every other code 0..255 (and the large
#   values tried) is refused locally with error 17; extra arguments change nothing.
# * StopLocDisplayPlay(user): 0x3030b, no tail.
LOC_DISPLAY_START = 0x30301
LOC_DISPLAY_STOP = 0x3030b
LOC_DISPLAY_CONTROL = {5: 0x30303, 6: 0x30304, 7: 0x30306, 8: 0x30305, 18: 0x30308, 19: 0x30307}
LOC_DISPLAY_NAME_MAX = 1000
LOC_REPLY_ERRORS = {0: 9, 2: 2, 13: 23}
SDK_ERROR_PARAMETER = 17


def loc_display_name_tail(name):
    if type(name) is not bytes or b'\0' in name or len(name) > LOC_DISPLAY_NAME_MAX:
        raise PlaybackRestRefused('Invalid file name (bytes without NUL, at most %d).' % LOC_DISPLAY_NAME_MAX, SDK_ERROR_PARAMETER)
    return name


def loc_display_time_tail(channel, start, end):
    for value, what in ((start, 'start time'), (end, 'stop time')):
        if type(value) is not datetime or value.tzinfo is not None or value.microsecond:
            raise PlaybackRestRefused('Invalid %s: naive camera wall-clock datetime required.' % what, SDK_ERROR_PARAMETER)
    if end < start:
        raise PlaybackRestRefused('Stop time before start time.', SDK_ERROR_PARAMETER)
    return struct.pack('!I', _u32(channel, 'channel')) + wire.packed_time(start) + wire.packed_time(end)


def _loc_status(header):
    size, _family, status, _returned = struct.unpack('!4I', header)
    if status == 1 and size == 16:
        return True
    if status == 1:
        raise PlaybackRestRefused('Reply body not accepted by the SDK.', SDK_ERROR_BUFFER)
    if size == 16 and status in LOC_REPLY_ERRORS:
        raise PlaybackRestRefused('The camera refused the request.', LOC_REPLY_ERRORS[status])
    raise wire.UnmeasuredReply('Reply not recognized.')


def _loc_call(session, command, tail):
    packet = session.command(command, tail)
    with session.wire() as transport:
        transport.send(packet)
        try:
            header = transport.read(16)
        except Exception:
            raise PlaybackRestRefused('Connection closed before the reply.', SDK_ERROR_RECV) from None
        return _loc_status(header)


def _loc_guard(allow):
    if allow is not True:  # checked before any other argument
        raise wire.WriteBlocked('Local-output playback acts on the device monitor: _allow_control=True required.')


def loc_display_by_name(session, name, *, _allow_control=False):
    """NET_DVR_PlayBackByNameLocDisplay: one request, never retried."""
    _loc_guard(_allow_control)
    return _loc_call(session, LOC_DISPLAY_START, loc_display_name_tail(name))


def loc_display_by_time(session, channel, start, end, *, _allow_control=False):
    """NET_DVR_PlayBackByTimeLocDisplay: one request, never retried."""
    _loc_guard(_allow_control)
    return _loc_call(session, LOC_DISPLAY_START, loc_display_time_tail(channel, start, end))


def loc_display_control(session, code, *, _allow_control=False):
    """NET_DVR_PlayControlLocDisplay: only the six measured codes are sent."""
    _loc_guard(_allow_control)
    if type(code) is not int or code not in LOC_DISPLAY_CONTROL:
        raise PlaybackRestRefused('Control code not accepted by the SDK.', SDK_ERROR_PARAMETER)
    return _loc_call(session, LOC_DISPLAY_CONTROL[code], b'')


def stop_loc_display(session, *, _allow_control=False):
    """NET_DVR_StopLocDisplayPlay: one request, never retried."""
    _loc_guard(_allow_control)
    return _loc_call(session, LOC_DISPLAY_STOP, b'')


# ------------------------------------------------------------------ backups
# NET_DVR_BackupByName / ByTime / Picture and NET_DVR_Backup(user, dwBackupType 1..5,
# buffer, size): request forms generated in camera_native_devfam_layouts (keys
# 'NET_DVR_BackupByName', ..., 'NET_DVR_Backup:<type>'), compared byte for byte with the
# SDK on the bench (tools/devfam_functions_sdk_capture.py). The SDK keeps the connection
# open after the positive ACK and returns a handle. Progress (measured with pushed frames,
# tools/rest_functions_sdk_capture.py): every 8-byte-headed frame (BE32 size, BE32 value,
# size - 8 more bytes) sets GetBackupProgress to the value; after 100 later frames are
# ignored; a broken frame or a closed connection gives 400. StopBackup sends nothing,
# closes the connection and returns TRUE once (then error 12).
BACKUP_DONE = 100
BACKUP_EXCEPTION = 400
BACKUP_NAMES = ('NET_DVR_BackupByName', 'NET_DVR_BackupByTime', 'NET_DVR_BackupPicture') + tuple('NET_DVR_Backup:%d' % k for k in range(1, 6))


class BackupJob:
    """One backup handle. ``progress()`` plays GetBackupProgress, ``stop()`` StopBackup."""
    def __init__(self, device, name, structure, *, _allow_write=False, idle=24 * 3600):
        import threading
        from localcamhub_app.cameras.hikvision import camera_native_devfam as devfam
        if _allow_write is not True:  # checked before any other argument
            raise devfam.OptInRequired('Backup writes to the device media: _allow_write=True required.')
        if name not in BACKUP_NAMES:
            raise devfam.NotMeasured('Backup form not measured.')
        self._devfam = devfam; self.state = 0; self._wire = None; self._stopped = False
        self._lock = threading.Lock(); self._opened = threading.Event(); self._error = None
        packet = devfam.request(device, name, {}, structure)
        self._thread = threading.Thread(target=self._run, args=(device, packet, idle), daemon=True)
        self._thread.start(); self._opened.wait(30)
        if self._error is not None:
            raise self._error
        if not self._opened.is_set():
            self.stop(); raise devfam.CommandUncertain('No reply to the backup request: check the device before resending.')

    def _run(self, device, packet, idle):
        devfam = self._devfam; stage = 'connect'
        try:
            with device.wire(idle=idle) as transport:
                self._wire = transport
                stage = 'send'; transport.send(packet)
                stage = 'reply'; _family, status, _returned, body = transport.frame()
                if status != 1 or body:
                    self._error = devfam.DevfamError('Backup refused by the device (status %d).' % status, outcome='acknowledged',
                                                     sdk_error={0: 9, 13: 23}.get(status) if not body else 43)
                    self._opened.set(); return
                stage = 'open'; self._opened.set()
                while True:
                    kind, _payload = transport.block()
                    with self._lock:
                        if self.state != BACKUP_DONE:
                            self.state = kind
        except Exception:
            if stage == 'connect':
                self._error = devfam.CommandNotSent('Connection unavailable: nothing sent.')
            elif stage != 'open':
                self._error = devfam.CommandUncertain('Backup request interrupted: check the device before resending.')
            with self._lock:
                if self.state != BACKUP_DONE:
                    self.state = BACKUP_EXCEPTION
            self._opened.set()

    def progress(self):
        if self._stopped:
            raise self._devfam.DevfamError('Backup handle closed (SDK error 12).', sdk_error=12)
        with self._lock:
            return self.state

    def stop(self):
        if self._stopped:
            raise self._devfam.DevfamError('Backup handle already closed (SDK error 12).', sdk_error=12)
        self._stopped = True
        transport = self._wire
        if transport is not None:
            transport.close()
        return True
