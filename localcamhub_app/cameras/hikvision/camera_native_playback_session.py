# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Private native playback sessions over an authenticated camera_native.Session.

Semantic stand-ins, on the SDK-captured wire forms of camera_native_playback, for:

* FindFile_V30/_V40 + FindNextFile_V30/_V40 + FindClose/_V30 -> ``FileFinder``;
* GetFileByTime/_V40, GetFileByName + GetDownloadPos + StopGetFile -> ``Transfer``
  with a destination file (``get_file_by_time``/``get_file_by_name``);
* PlayBackByTime/_V40, PlayBackByName + SetPlayDataCallBack/_V40 +
  PlayBackControl/_V40 + GetPlayBackPos + PlayBackSaveData/StopPlayBackSave +
  StopPlayBack -> ``Transfer`` with a Python data callback;
* LockFileByName/UnlockFileByName, UpdateRecordIndex -> guarded single-shot writes;
* second part (forms in camera_native_playback_ext): event, picture, label, smart and
  legacy searches (``ResultFinder``), InquiryRecordTimeSpan, V50 and reverse playback
  openings, locks by time, LockFileByNameV40, label delete/modify (guarded writes).

Like the SDK on the bench, STOP sends no packet (the connection is closed), PAUSE
and RESTART are device requests, SETPOS/SETTIME are wrapped in PAUSE/RESTART.
Nothing is ever retried after a send. Not imported by production code.
"""
from contextlib import ExitStack
from pathlib import Path
import threading
import time

from localcamhub_app.cameras.hikvision import camera_native as native
from localcamhub_app.cameras.hikvision import camera_native_playback as wire
from localcamhub_app.cameras.hikvision import camera_native_playback_ext as ext


class PlaybackStopped(native.NativeError):
    """Raised inside the receive loop when StopPlayBack/StopGetFile was requested."""


class FileFinder:
    """One search handle: ``next()`` mirrors FindNextFile result codes.

    Returns ``(FIND_SUCCESS, entry)``, ``(FIND_NO_FILE, None)`` when the search
    ended without results or ``(FIND_NO_MORE, None)`` after the last entry. A
    transport or reply error closes the handle, sets ``state = FIND_EXCEPTION`` and
    is raised. The camera answers the whole list at once, so FIND_IS_FINDING is
    never produced.
    """
    def __init__(self, session, channel, start, end, **condition):
        self.session = session
        self.tail = wire.search_tail(channel, start, end, **condition)
        self.stack = None; self.wire = None; self.stream = wire.SearchStream(); self.pending = []
        self.returned = 0; self.state = None

    def open(self):
        if self.stack is not None or self.state is not None:
            raise wire.PlaybackError('Search handle already used.')
        self.stack = ExitStack()
        try:
            self.wire = self.stack.enter_context(self.session.wire())
            self.wire.send(self.session.command(wire.SEARCH, self.tail))
            header = self.wire.read(16)
            size = int.from_bytes(header[:4], 'big')
            body = self.wire.read(size - 16) if size > 16 else b''
            wire.parse_search_ack(header, body)
        except BaseException:
            self._fail(); raise
        return self

    def next(self):
        if self.state in (wire.FIND_NO_MORE, wire.FIND_NO_FILE):
            return self.state, None
        if self.wire is None:
            raise wire.PlaybackError('Search handle not open.')
        try:
            while not self.pending and not self.stream.done:
                kind, payload = self.wire.block()
                self.pending.extend(self.stream.feed(kind, payload))
        except BaseException:
            self._fail(); raise
        if self.pending:
            self.returned += 1
            return wire.FIND_SUCCESS, self.pending.pop(0)
        self.state = wire.FIND_NO_MORE if self.returned else wire.FIND_NO_FILE
        self.close()
        return self.state, None

    def __iter__(self):
        while True:
            state, entry = self.next()
            if state != wire.FIND_SUCCESS:
                return
            yield entry

    def _fail(self):
        self.state = wire.FIND_EXCEPTION; self.close()

    def close(self):
        """FindClose/_V30: release the connection (no packet is sent)."""
        stack, self.stack, self.wire = self.stack, None, None
        if stack is not None:
            stack.close()

    def __enter__(self):
        return self.open()

    def __exit__(self, *exc):
        self.close()


def search(session, channel, start, end, **condition):
    """All entries of one search (FindFile + FindNextFile loop + FindClose)."""
    with FileFinder(session, channel, start, end, **condition) as finder:
        return list(finder)


class SaveNotActive(wire.PlaybackError):
    """StopPlayBackSave without an active save: the SDK's FALSE with error 12."""
    sdk_error = 12


class Transfer:
    """One OPEN/START/receive lifecycle (download or playback handle).

    ``on_data(data_type, payload)`` receives SYSHEAD (the IMKH system header) then
    STREAMDATA blocks in the receiving thread; an exception inside it aborts the
    transfer. ``path`` (download) or ``save()`` (PlayBackSaveData) write the raw
    stream to a NEW file. An incomplete download file is removed unless
    ``keep_partial``; files opened by ``save`` are always kept, like the SDK's.
    Controls may be called from another thread: every send is serialized.
    """
    def __init__(self, session, command, tail, *, path=None, on_data=None, expected_size=None,
                 max_bytes=wire.MAX_TRANSFER_BYTES, idle=90, keep_partial=False):
        if command not in (wire.OPEN_BY_TIME, wire.OPEN_BY_NAME, ext.REVERSE_BY_NAME, ext.REVERSE_BY_TIME):
            raise wire.PlaybackError('Unknown OPEN command.')
        if expected_size is not None:
            wire._int(expected_size, 1, wire.MAX_TRANSFER_BYTES, 'expected size')
        wire._int(max_bytes, 1024, wire.MAX_TRANSFER_BYTES, 'byte limit')
        if on_data is not None and not callable(on_data):
            raise wire.PlaybackError('Data callback must be callable.')
        self.session, self.command, self.tail = session, command, tail
        self.on_data, self.expected_size, self.max_bytes, self.idle = on_data, expected_size, max_bytes, idle
        self.keep_partial = keep_partial; self.path = None if path is None else Path(path)
        self.stream = wire.MediaStream(); self.state = 'new'; self.stack = None; self.wire = None
        self.outputs = []; self.stop_requested = threading.Event(); self.save_active = False
        self.next_keepalive = 0.0; self.keepalives = 0; self.lock = threading.Lock(); self.send_lock = threading.Lock()

    @property
    def by_name(self):
        return self.command in (wire.OPEN_BY_NAME, ext.REVERSE_BY_NAME)

    def _send(self, command, tail):
        with self.send_lock:
            if self.wire is None:
                raise wire.PlaybackError('Handle not connected.')
            self.wire.send(self.session.command(command, tail))

    # -- lifecycle -----------------------------------------------------------------
    def open(self):
        """Send OPEN once and check the measured ACK. Busy -> DeviceBusy, no retry."""
        if self.state != 'new':
            raise wire.PlaybackError('Transfer handle already used.')
        if self.path is not None and self.path.exists():
            # Checked before the OPEN is sent; open('xb') still guards the race.
            raise FileExistsError('Destination file already exists.')
        self.state = 'opening'; self.stack = ExitStack()
        try:
            self.wire = self.stack.enter_context(self.session.wire(idle=self.idle))
            self._send(self.command, self.tail)
            header = self.wire.read(16); size = int.from_bytes(header[:4], 'big')
            if size not in (16, 44):
                raise wire.UnmeasuredReply('OPEN reply not recognized.')
            wire.parse_open_ack(header + self.wire.read(size - 16))
            if self.path is not None:
                self._add_output(self.path)
        except BaseException:
            self._abort(); raise
        self.state = 'open'
        return self

    def start(self, offset=0):
        """PlayBackControl(PLAYSTART): START 0x30103 with the captured zero offset."""
        requests = wire.control_request(wire.PLAYSTART, offset)
        with self.lock:
            if self.state != 'open':
                raise wire.PlaybackError('START requires an open handle.')
            try:
                for command, tail in requests:
                    self._send(command, tail)
            except BaseException:
                self._abort(); raise
            self.state = 'started'; self.next_keepalive = time.monotonic() + wire.KEEPALIVE_SECONDS
            self.wire.on_tick = self._tick
        return True

    def run(self):
        """Receive until the end block, a stop request or an error.

        Returns ``'complete'`` or ``'stopped'``. Errors (truncated block, EOF
        without end block, unmeasured block, size limit, callback failure) close
        the connection and are raised; the request is never sent again.
        """
        with self.lock:
            if self.state != 'started':
                raise wire.PlaybackError('run() requires a started handle.')
            self.state = 'running'
        try:
            while True:
                self._tick()
                kind, payload = self.wire.block()
                item = self.stream.feed(kind, payload)
                if item is None:
                    self.state = 'complete'; self._finish(True)
                    return 'complete'
                if self.stream.bytes > self.max_bytes:
                    raise wire.PlaybackError('Recording over the byte limit.')
                for output in list(self.outputs):
                    output['handle'].write(item[1])
                if self.on_data is not None:
                    self.on_data(*item)
        except PlaybackStopped:
            self.state = 'stopped'; self._finish(self.keep_partial)
            return 'stopped'
        except BaseException:
            self._abort(); raise

    def _tick(self):
        if self.stop_requested.is_set():
            raise PlaybackStopped('Playback stopped.')
        if time.monotonic() >= self.next_keepalive:
            self._send(wire.KEEPALIVE, wire.keepalive_tail())
            self.keepalives += 1; self.next_keepalive = time.monotonic() + wire.KEEPALIVE_SECONDS

    # -- controls ------------------------------------------------------------------
    def control(self, code, value=None):
        """PlayBackControl/_V40. Sends exactly the requests the SDK sent on the bench.

        Renderer-only and never-captured codes raise before any send. GETPOS is
        answered locally (the SDK sent nothing for it either).
        """
        requests = wire.control_request(code, value, by_name=self.by_name)
        if code == wire.PLAYSTART:
            return self.start(0 if value is None else value)
        if code == wire.PLAYSTOP:
            return self.stop()
        if code == wire.PLAYGETPOS:
            return self.position()
        if code == wire.PLAY_KEEPALIVE:
            return True  # the session sends 0x30109 itself every two seconds
        if self.state not in ('started', 'running'):
            raise wire.PlaybackError('Playback control requires a started handle.')
        for command, tail in requests:
            self._send(command, tail)
        return True

    def position(self):
        """GetDownloadPos/GetPlayBackPos: percent 0..100, None without a size hint."""
        if self.state == 'complete':
            return 100
        if not self.expected_size:
            return None
        return min(99, self.stream.bytes * 100 // self.expected_size)

    def save(self, path):
        """PlayBackSaveData: from now on also write the stream to a NEW file.

        The system header is written first so the saved file stays decodable.
        """
        if self.state not in ('open', 'started', 'running'):
            raise wire.PlaybackError('Saving requires an active handle.')
        handle = self._add_output(Path(path), 'save')
        if self.stream.header is not None:
            handle.write(self.stream.header)
        self.save_active = True
        return True

    def stop_save(self):
        """StopPlayBackSave: close and keep the files opened by ``save``. Without an active
        save the SDK returned FALSE with error 12 (a second stop, or no save at all; section
        'file_outputs' of tools/rest_functions_sdk_capture.py): ``SaveNotActive`` likewise."""
        if not self.save_active:  # files already closed by the end of the transfer still count as one save
            raise SaveNotActive('No active PlayBackSaveData on this handle (SDK error 12).')
        for output in [o for o in self.outputs if o['kind'] == 'save']:
            output['handle'].close(); self.outputs.remove(output)
        self.save_active = False
        return True

    def stop(self):
        """StopPlayBack/StopGetFile: no packet, the connection is closed (as the SDK).

        From another thread the receive loop notices within about one second; on
        a handle that is not running the connection is closed at once.
        """
        self.stop_requested.set()
        with self.lock:
            if self.state in ('open', 'started'):
                self.state = 'stopped'; self._finish(self.keep_partial)
        return True

    # -- files ---------------------------------------------------------------------
    def _add_output(self, path, kind='download'):
        handle = path.open('xb')  # never overwrite an existing file
        self.outputs.append({'path': path, 'handle': handle, 'kind': kind})
        return handle

    def _close_outputs(self, keep_download):
        for output in self.outputs:
            output['handle'].close()
            if output['kind'] == 'download' and not keep_download:
                output['path'].unlink(missing_ok=True)
        self.outputs = []

    def _finish(self, keep_download):
        self._close_outputs(keep_download); self._close_wire()

    def _abort(self):
        self.state = 'failed'; self._close_outputs(self.keep_partial); self._close_wire()

    def _close_wire(self):
        with self.send_lock:
            stack, self.stack = self.stack, None
            if self.wire is not None:
                self.wire.on_tick = None
            self.wire = None
        if stack is not None:
            stack.close()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        if self.state == 'new':
            self.state = 'stopped'
        elif self.state not in ('complete', 'stopped', 'failed'):
            self.stop()


def get_file_by_time(session, channel, start, end, path, *, stream_type=0, **options):
    """GetFileByTime/_V40 equivalent: OPEN (download flag), START, receive into ``path``."""
    tail = wire.open_by_time_tail(channel, start, end, download=True, stream_type=stream_type)
    return _download(Transfer(session, wire.OPEN_BY_TIME, tail, path=path, **options))


def get_file_by_name(session, name, path, **options):
    """GetFileByName equivalent: OPEN by catalog name, START, receive into ``path``."""
    return _download(Transfer(session, wire.OPEN_BY_NAME, wire.open_by_name_tail(name), path=path, **options))


def _download(transfer):
    with transfer:
        transfer.open(); transfer.start(); return transfer.run()


def play_back_by_time(session, channel, start, end, on_data=None, *, stream_type=0, **options):
    """PlayBackByTime/_V40 handle (opened, not started): control(PLAYSTART) then run()."""
    tail = wire.open_by_time_tail(channel, start, end, download=False, stream_type=stream_type)
    return Transfer(session, wire.OPEN_BY_TIME, tail, on_data=on_data, **options).open()


def play_back_by_name(session, name, on_data=None, **options):
    """PlayBackByName handle (opened, not started)."""
    return Transfer(session, wire.OPEN_BY_NAME, wire.open_by_name_tail(name), on_data=on_data, **options).open()


# -- write-class operations: the private opt-in is checked before any argument --------
def _write_once(session, command, tail):
    """One request, one 16-byte ACK, no retry. A failed read after the send is
    reported as uncertain by the transport error itself (NativeNetworkError)."""
    with session.wire() as transport:
        transport.send(session.command(command, tail))
        return wire.parse_write_ack(transport.read(16))


def _guard(allow):
    if allow is not True:
        raise wire.WriteBlocked('Write-class operation: private _allow_write=True required.')


def lock_file_by_name(session, name, *, _allow_write=False):
    """LockFileByName: 0x30112 + 548-byte name field. Changes the card's lock state."""
    _guard(_allow_write)
    return _write_once(session, wire.LOCK_BY_NAME, wire.lock_tail(name))


def unlock_file_by_name(session, name, *, _allow_write=False):
    """UnlockFileByName: 0x30113, same tail as the lock."""
    _guard(_allow_write)
    return _write_once(session, wire.UNLOCK_BY_NAME, wire.lock_tail(name))


def update_record_index(session, channel, *, _allow_write=False):
    """UpdateRecordIndex: 0x116108 + BE channel (asks the device to rebuild its index)."""
    _guard(_allow_write)
    return _write_once(session, wire.UPDATE_INDEX, wire.update_index_tail(channel))


def lock_file_by_time(session, channel, start, end, *, _allow_write=False, **condition):
    """LockFileByTime: 0x30114 + NET_DVR_TIME_LOCK form (record_type, duration, unlock_time)."""
    _guard(_allow_write)
    return _write_once(session, ext.LOCK_BY_TIME, ext.time_lock_tail(channel, start, end, **condition))


def unlock_file_by_time(session, channel, start, end, *, _allow_write=False, **condition):
    """UnlockFileByTime: 0x30115, same tail as the lock."""
    _guard(_allow_write)
    return _write_once(session, ext.UNLOCK_BY_TIME, ext.time_lock_tail(channel, start, end, **condition))


def lock_stream_file_by_time(session, channel, start, end, *, _allow_write=False, **condition):
    """LockStreamFileByTime: 0x30118 + NET_DVR_STREAM_TIME_LOCK form."""
    _guard(_allow_write)
    return _write_once(session, ext.LOCK_STREAM_BY_TIME, ext.stream_time_lock_tail(channel, start, end, **condition))


def unlock_stream_file_by_time(session, channel, start, end, *, _allow_write=False, **condition):
    """UnlockStreamFileByTime: 0x30119, same tail as the stream lock."""
    _guard(_allow_write)
    return _write_once(session, ext.UNLOCK_STREAM_BY_TIME, ext.stream_time_lock_tail(channel, start, end, **condition))


def lock_file_by_name_v40(session, name, lock=True, *, _allow_write=False):
    """LockFileByNameV40: the SDK sends the LockFileByName/UnlockFileByName forms."""
    _guard(_allow_write)
    if type(lock) is not bool:
        raise wire.PlaybackError('lock must be a bool.')
    return _write_once(session, wire.LOCK_BY_NAME if lock else wire.UNLOCK_BY_NAME, wire.lock_tail(name))


def insert_record_label(session, channel, when, label, *, _allow_write=False, **_):
    """Refused: the SDK's request carries a 16-byte token that differed between runs on the
    bench (not reproducible natively) and is followed by a second request 0x111154."""
    wire.refuse('NET_DVR_InsertRecordLabel', _allow_write=_allow_write)


def delete_record_label(session, identifiers, *, mode=1, _allow_write=False):
    """DelRecordLabel: 0x111157 with up to 20 label identifiers (from FindNextLabel)."""
    _guard(_allow_write)
    return _write_once(session, ext.LABEL_DELETE, ext.label_delete_tail(identifiers, mode=mode))


def modify_record_label(session, identifier, name, *, _allow_write=False):
    """ModifyRecordLabel: 0x111165 renames the label with this identifier."""
    _guard(_allow_write)
    return _write_once(session, ext.LABEL_MODIFY, ext.label_modify_tail(identifier, name))


# -- second part: other searches, time span, reverse and V50 playback --------------------
class ResultFinder(FileFinder):
    """Search handle for the event, picture, label, smart and legacy searches: same ACK
    and 25/27/26 blocks as FileFinder, family-specific entry size and parser."""
    def __init__(self, session, command, tail):
        self.session = session; self.command = command; self.tail = tail
        self.stack = None; self.wire = None; self.stream = ext.entry_stream(command); self.pending = []
        self.returned = 0; self.state = None

    def open(self):
        if self.stack is not None or self.state is not None:
            raise wire.PlaybackError('Search handle already used.')
        self.stack = ExitStack()
        try:
            self.wire = self.stack.enter_context(self.session.wire())
            self.wire.send(self.session.command(self.command, self.tail))
            header = self.wire.read(16)
            size = int.from_bytes(header[:4], 'big')
            body = self.wire.read(size - 16) if size > 16 else b''
            wire.parse_search_ack(header, body)
        except BaseException:
            self._fail(); raise
        return self


def _results(session, command, tail):
    with ResultFinder(session, command, tail) as finder:
        return list(finder)


def find_events(session, major, start, end, **condition):
    """FindFileByEvent/_V40/_V50 + FindNextEvent* + FindClose_V30 (motion/alarm-input)."""
    return _results(session, ext.EVENT_SEARCH, ext.event_search_tail(major, start, end, **condition))


def find_pictures(session, channel, start, end, **condition):
    """FindPicture + FindNextPicture* + CloseFindPicture."""
    return _results(session, ext.PICTURE_SEARCH, ext.picture_search_tail(channel, start, end, **condition))


def find_labels(session, channel, start, end, **condition):
    """FindRecordLabel + FindNextLabel + StopFindLabel."""
    return _results(session, ext.LABEL_SEARCH, ext.label_search_tail(channel, start, end, **condition))


def find_files_legacy(session, channel, start, end, *, file_type=wire.FILE_TYPE_ALL):
    """Legacy FindFile + FindNextFile + FindClose (0x30100, 44-byte entries)."""
    return _results(session, wire.LEGACY_SEARCH, wire.legacy_search_tail(channel, start, end, file_type=file_type))


def find_file_by_card(session, channel, start, end, card_number, *, file_type=wire.FILE_TYPE_ALL, find_type=0):
    """FindFileByCard: with find type 0 the SDK sent the legacy 0x30100 search and did not
    send the card number; any other find type was refused locally (error 17)."""
    if type(card_number) is not bytes or not card_number:
        raise wire.PlaybackError('Card number required.')
    if find_type != 0:
        raise wire.UnmeasuredWire('Only FindFileByCard find type 0 has a captured form.')
    return find_files_legacy(session, channel, start, end, file_type=file_type)


def smart_search(session, channel, start, end, **condition):
    """SmartSearch + SearchNextInfo + StopSearch (motion grid condition only)."""
    return _results(session, ext.SMART_SEARCH, ext.smart_search_tail(channel, start, end, **condition))


def inquiry_record_time_span(session, channel, *, record_type=0):
    """InquiryRecordTimeSpan: 0x116107; only the 88-byte reply with its BE32 size word was
    accepted by the SDK (an empty positive ACK made it fail with error 6)."""
    with session.wire() as transport:
        transport.send(session.command(ext.TIME_SPAN, ext.time_span_tail(channel, record_type=record_type)))
        header = transport.read(16)
        size, _family, status, returned = int.from_bytes(header[:4], 'big'), header[4:8], int.from_bytes(header[8:12], 'big'), int.from_bytes(header[12:16], 'big')
        if status != 1 or returned != 0 or size != 16 + ext.TIME_SPAN_REPLY_BYTES:
            raise wire.UnmeasuredReply('Time-span reply not recognized.')
        return ext.parse_time_span(transport.read(size - 16))


def play_back_by_time_v50(session, channel, start, end, on_data=None, *, condition=None, **options):
    """PlayBackByTime_V50 handle (opened, not started): OPEN 0x30102 with the V50 fields."""
    tail = ext.vod_v50_tail(channel, start, end, **(condition or {}))
    return Transfer(session, wire.OPEN_BY_TIME, tail, on_data=on_data, **options).open()


def play_back_by_name_v50(session, name, on_data=None, **options):
    """PlayBackByName_V50: the SDK sent exactly the PlayBackByName OPEN."""
    return play_back_by_name(session, name, on_data, **options)


def play_back_reverse_by_name(session, name, on_data=None, **options):
    """PlayBackReverseByName/_V50 handle: OPEN 0x30123; START and media as forward playback."""
    return Transfer(session, ext.REVERSE_BY_NAME, ext.reverse_by_name_tail(name), on_data=on_data, **options).open()


def play_back_reverse_by_time(session, channel, start, end, on_data=None, *, stream_type=0, **options):
    """PlayBackReverseByTime_V40 handle: OPEN 0x30124 with the PLAYCOND form."""
    tail = ext.reverse_by_time_tail(channel, start, end, stream_type=stream_type)
    return Transfer(session, ext.REVERSE_BY_TIME, tail, on_data=on_data, **options).open()
