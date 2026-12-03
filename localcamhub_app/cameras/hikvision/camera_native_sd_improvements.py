# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Candidate microSD improvements from the pyEzvizApi comparison. Not wired into production.

Nothing here is imported by ``camera_native``, ``native_recordings`` or ``sd_recordings``;
the coordinator decides on the proposed diffs in docs/integration/pyezvizapi-sd.md.

Ideas re-implemented here (read as text, no code copied; Apache-2.0 upstream):

* the four words in front of the IMKH header read as advertised size / seconds / frames /
  header size: pyEzvizApi ``pyezvizapi/streaming/local/playback.py`` ``_metadata`` at
  e4af41eccbeee9ceb6a39aa9f804b21a5394de31 (PR #420);
* complete contiguous MPEG-PS framing after the header and a continuous video PTS span:
  ``pyezvizapi/streaming/media/mpegps.py`` (``validate_sd_playback_framing``,
  ``mpeg_ps_video_pts_span_seconds``) at the same revision, including the vendor trailer
  bytes ``$kih 04 03 02 01`` and the program end code;
* logout also after cancellation, with its acknowledgement recorded, and the camera
  identity check after login: ``pyezvizapi/streaming/local/sd_session.py`` at
  57be4a4fd27bbd50237cf7ceeecd2d9c2f34f772 (PR #423, from #420/#422).

Deliberately NOT taken: their "normal completion requires an acknowledged logout" (the
original SDK returns TRUE for every logout reply, even a closed connection:
test_sd_improvements_sdk_fixtures.json), their missing download keepalive (EZVIZ
firmware needs 0x30109, see native_recordings), their single shared deadline for the
logout (ours keeps its own 2 s budget), and any retry.

Measured on the loopback bench (tools/sd_improvements_sdk_capture.py, original SDK
V6.1.9.4, synthetic peers only): the SDK reports download position 100 as soon as the
end block 21 arrives, also with the IMKH header alone (40-byte file) or with nothing;
it reports 200 (error 9) when the connection closes before block 21; it ignores the
advertised words for its progress; it skips unknown blocks and a 16-byte control frame
inside the stream; it writes a repeated header. The historical production rule
"position 100 but fewer than 1024 bytes" (``incomplete_transfer``) therefore means
*the camera ended the stream with (almost) no media*, never a dropped connection.
"""
from contextlib import suppress
from dataclasses import dataclass
from datetime import datetime, timezone
import struct
import time
from localcamhub_app.cameras.hikvision import camera_native as native

HEADER_BLOCK, MEDIA_BLOCK, END_BLOCK = 19, 20, 21
SEARCH_BEGIN, SEARCH_RECORDS, SEARCH_END = 25, 27, 26
SEARCH, OPEN_BY_TIME, START, KEEPALIVE, LOGOUT = 0x111040, 0x30102, 0x30103, 0x30109, 0x10100
KEEPALIVE_SECONDS = 2          # production timing (camera_native.Session.download)
MIN_STREAM_BYTES = 1024        # production end rule: header + media >= 1024 bytes
MAX_STREAM_BYTES = 900 * 1024 ** 2
SYSTEM_HEADER_BYTES = 40       # IMKH header size seen on every measured camera and the SDK bench
RECORD_BYTES = 80
MAX_RECORDS = 10000
AUTH_EXPIRED_STATUSES = frozenset({30, 34, 151})
VENDOR_TRAILER = b'$kih\x04\x03\x02\x01'
PROGRAM_END = b'\x00\x00\x01\xb9'
HEADER_MESSAGE = 'Intestazione video SD non supportata.'
INCOMPLETE_MESSAGE = 'La telecamera non ha completato il filmato SD: riprovare.'

# End causes of a by-time transfer (strings are stable diagnostic values).
END_CAUSES = frozenset({
    'complete',            # header, media >= MIN_STREAM_BYTES, empty end block
    'empty_stream',        # end block after the header alone (SDK: position 100, 40-byte file)
    'short_stream',        # end block with header + media < MIN_STREAM_BYTES (SDK: position 100)
    'end_before_header',   # end block first (SDK: position 100, empty file)
    'end_with_payload',    # end block carrying bytes (SDK accepts it)
    'media_before_header',
    'repeated_header',     # (SDK writes both headers)
    'control_frame',       # a 16-byte control frame inside the media stream (SDK skips it)
    'unknown_block',       # (SDK skips it)
    'invalid_header',      # header block without the measured IMKH shape (SDK writes it)
    'space_limit',
    'connection_lost',     # closed/idle/deadline before the end block (SDK: position 200, error 9)
    'cancelled',
    'refused',
})


@dataclass(frozen=True)
class StreamHeader:
    """Header block 19: 16-byte prefix (four BE words) + the IMKH system header.

    pyEzvizApi reads the words as advertised bytes, seconds and video frames and the
    header size. The SDK's progress does not use the first three (bench): they are a
    camera-side hint, recorded for diagnostics only, never a completion criterion."""
    advertised_bytes: int
    advertised_seconds: int
    advertised_frames: int
    header_size: int

    def diagnostic(self):
        return {'advertised_bytes': self.advertised_bytes, 'advertised_seconds': self.advertised_seconds,
                'advertised_frames': self.advertised_frames, 'header_size': self.header_size}


def parse_stream_header(payload, *, strict_size=False):
    """Production header rule (size word = payload length - 16, IMKH magic); with
    ``strict_size`` also pyEzvizApi's exact 40-byte header. Raises NativeError."""
    if type(payload) is not bytes or len(payload) < 20:
        raise native.NativeError(HEADER_MESSAGE)
    advertised, seconds, frames, size = struct.unpack_from('!4I', payload)
    if size != len(payload) - 16 or payload[16:20] != b'IMKH' or strict_size and size != SYSTEM_HEADER_BYTES:
        raise native.NativeError(HEADER_MESSAGE)
    return StreamHeader(advertised, seconds, frames, size)


@dataclass
class TransferReport:
    """What one by-time transfer saw. Numbers and enums only: no names, times or bytes."""
    end_cause: str = 'connection_lost'
    blocks: int = 0
    media_blocks: int = 0
    empty_media_blocks: int = 0
    bytes_written: int = 0          # header + media, as production writes them
    header: StreamHeader = None
    eof_received: bool = False
    control_frames: int = 0
    control_status: int = None      # status word of the last control frame seen in the stream
    keepalives_sent: int = 0
    keepalive_auth_words: int = 0   # distinct auth words among the keepalives (freshness check)
    unknown_blocks: int = 0

    @property
    def media_bytes(self):
        return max(0, self.bytes_written - (self.header.header_size if self.header else 0))

    def diagnostic(self):
        value = {'end_cause': self.end_cause, 'blocks': self.blocks, 'media_blocks': self.media_blocks,
                 'empty_media_blocks': self.empty_media_blocks, 'bytes_written': self.bytes_written,
                 'media_bytes': self.media_bytes, 'eof_received': self.eof_received,
                 'control_frames': self.control_frames, 'keepalives_sent': self.keepalives_sent,
                 'keepalive_auth_words': self.keepalive_auth_words, 'unknown_blocks': self.unknown_blocks}
        if self.control_status is not None:
            value['control_status'] = self.control_status
            value['control_status_auth_expired'] = self.control_status in AUTH_EXPIRED_STATUSES
        if self.header is not None:
            value.update(self.header.diagnostic())
        return value


class StreamReceiver:
    """Pure state machine of the 19/20/21 media blocks; same accept rule as production.

    ``feed(kind, payload)`` returns the bytes to write (header without its 16-byte prefix,
    or media) or raises NativeError/NativeNetworkError with the production messages;
    ``done`` is True after an accepted end block. ``report.end_cause`` names why a stream
    was refused. ``tolerate_control_frames=True`` reproduces the SDK, which skips a
    16-byte control frame (8 bytes read as a block header with size 16) inside the stream;
    the default keeps production's fail-closed refusal, now with its status recorded."""

    def __init__(self, *, max_bytes=MAX_STREAM_BYTES, strict_header_size=False, tolerate_control_frames=False):
        if type(max_bytes) is not int or not 0 < max_bytes:
            raise ValueError('max_bytes must be a positive integer.')
        self.max_bytes = min(max_bytes, MAX_STREAM_BYTES); self.strict_header_size = strict_header_size
        self.tolerate_control_frames = tolerate_control_frames; self.report = TransferReport(); self.done = False

    def _fail(self, cause, error=None):
        self.report.end_cause = cause
        raise error or native.NativeNetworkError(INCOMPLETE_MESSAGE)

    def feed(self, kind, payload):
        report = self.report
        if self.done:
            raise native.NativeError('Blocco SD dopo la fine del filmato.')
        report.blocks += 1
        if kind == END_BLOCK:
            report.eof_received = not payload   # production flag: an empty end block
            if payload:
                self._fail('end_with_payload')
            if report.header is None:
                self._fail('end_before_header')
            if report.bytes_written < MIN_STREAM_BYTES:
                self._fail('empty_stream' if report.media_bytes == 0 else 'short_stream')
            report.end_cause = 'complete'; self.done = True
            return b''
        if kind == HEADER_BLOCK:
            if report.header is not None:
                self._fail('repeated_header')
            try:
                report.header = parse_stream_header(payload, strict_size=self.strict_header_size)
            except native.NativeError as error:
                self._fail('invalid_header', error)
            data = payload[16:]
        elif kind == MEDIA_BLOCK:
            if report.header is None:
                self._fail('media_before_header')
            report.media_blocks += 1
            if not payload:
                report.empty_media_blocks += 1
            data = payload
        elif len(payload) == 8:
            # 16-byte control frame (size 16, word, status, command): the block reader took
            # the size and the second word; status and command are the 8-byte payload.
            report.control_frames += 1; report.control_status = struct.unpack_from('!I', payload)[0]
            if not self.tolerate_control_frames:
                self._fail('control_frame')
            return b''
        else:
            report.unknown_blocks += 1
            self._fail('unknown_block')
        if report.bytes_written + len(data) > self.max_bytes:
            self._fail('space_limit', native.NativeError('Filmato oltre lo spazio disponibile.'))
        report.bytes_written += len(data)
        return data


def by_time_tail(channel, start, end):
    """The production OPEN tail (64 bytes), identical to pyEzvizApi's lan_playback_body."""
    return struct.pack('!I', channel) + native.packed_time(start) + native.packed_time(end) + b'\0\1\0\0' + b'\0' * 8


def receive_by_time(session, channel, start, end, path, max_bytes, progress=None, *,
                    strict_header_size=False, tolerate_control_frames=False):
    """Candidate of ``camera_native.Session.download`` with a TransferReport.

    Same wire as production (tail, OPEN reply rules, START, keepalive every 2 s signed
    when sent, idle 90 s, the session's deadline and stop, 900 MiB cap, messages and
    ``download_diagnostic`` keys/causes), so ``sd_recordings`` accepts its diagnostic.
    Additions: ``error.sd_transfer_report`` / the returned report carry the end cause,
    the advertised header words, block counts and the keepalive auth-word count. No
    retry, no resend: a refusal after START is reported, never repeated."""
    receiver = StreamReceiver(max_bytes=int(max_bytes), strict_header_size=strict_header_size,
                              tolerate_control_frames=tolerate_control_frames)
    report = receiver.report; words = set()
    diagnostic = {'phase': 'native_open', 'cause': 'transport_error', 'raw_bytes': 0, 'block_count': 0,
                  'header_seen': False, 'eof_received': False}
    try:
        with session.wire(idle=90) as wire:
            wire.send(session.command(OPEN_BY_TIME, by_time_tail(channel, start, end)))
            family, status, _, ack = wire.frame()
            if family == 0x3a000000 and status == 18 and ack == b'\0' * 24 + struct.pack('!I', 40):
                report.end_cause = 'refused'; diagnostic['cause'] = 'temporary_device_refusal'
                raise native.NativeRetryableError('Richiesta SD temporaneamente rifiutata dalla telecamera: riprovare.')
            if family != 0x29000000 or status != 1:
                report.end_cause = 'refused'; diagnostic['cause'] = 'device_refused'
                raise native.NativeError('La telecamera non consente il download SD.')
            wire.send(session.command(START, b'\0' * 4)); diagnostic['phase'] = 'native_receive'
            next_keepalive = time.monotonic() + KEEPALIVE_SECONDS

            def keepalive():
                nonlocal next_keepalive
                if time.monotonic() >= next_keepalive:
                    packet = session.command(KEEPALIVE, b'\0' * 4)   # signed now, not reused
                    wire.send(packet); report.keepalives_sent += 1
                    words.add(packet[8:12]); report.keepalive_auth_words = len(words)
                    next_keepalive = time.monotonic() + KEEPALIVE_SECONDS
            wire.on_tick = keepalive
            with open(path, 'wb') as output:
                while not receiver.done:
                    keepalive()
                    kind, payload = wire.block(); diagnostic['block_count'] += 1
                    data = receiver.feed(kind, payload)
                    diagnostic['header_seen'] = report.header is not None; diagnostic['eof_received'] = report.eof_received
                    if data:
                        output.write(data); diagnostic['raw_bytes'] = report.bytes_written
                        if progress:
                            progress(report.bytes_written)
        return report
    except Exception as error:
        diagnostic['header_seen'] = report.header is not None; diagnostic['eof_received'] = report.eof_received
        if report.end_cause == 'connection_lost' and str(error) == 'Scaricamento interrotto.':
            report.end_cause = 'cancelled'
        if diagnostic['cause'] == 'transport_error':
            diagnostic['cause'] = {
                'invalid_header': 'invalid_header', 'space_limit': 'space_limit', 'cancelled': 'cancelled',
            }.get(report.end_cause, 'invalid_block' if report.end_cause in END_CAUSES - {'connection_lost'} else _wire_cause(error))
        with suppress(Exception):
            error.download_diagnostic = dict(diagnostic)
            error.sd_transfer_report = report.diagnostic()
        raise


def _wire_cause(error):
    return {'La telecamera ha chiuso il trasferimento SD: riprovare.': 'connection_closed',
            'Trasferimento SD in attesa della rete: riprovare.': 'network_timeout',
            'Lettura SD interrotta: riprovare.': 'network_read',
            'Invio del comando SD interrotto: riprovare.': 'network_send',
            'Intestazione SD non valida.': 'invalid_frame',
            'Blocco SD non valido.': 'invalid_block'}.get(str(error), 'transport_error' if isinstance(error, native.NativeError) else 'operation_error')


# -- MPEG-PS framing and video PTS span (client-side; the SDK validates nothing) -------

@dataclass
class ProgramStreamReport:
    complete: bool = False
    reason: str = 'empty'
    framed_bytes: int = 0
    packets: int = 0
    packs: int = 0
    video_packets: int = 0
    audio_packets: int = 0
    other_packets: int = 0
    unbounded_video: int = 0
    end_code: bool = False
    vendor_trailer: bool = False
    truncated_at: int = None        # offset (from the file start) of the incomplete packet
    video_pts: int = 0
    pts_span_s: float = None
    max_pts_gap_s: float = None
    pts_backwards: int = 0

    def diagnostic(self):
        return {key: getattr(self, key) for key in self.__dataclass_fields__}


def _pack_length(head):
    """MPEG-2 pack header length, or None when the marker bits are not MPEG-2."""
    if len(head) < 14 or (head[4] & 0xC4) != 0x44 or not head[6] & 4 or not head[8] & 4 or not head[12] & 1 or (head[13] & 0xF8) != 0xF8:
        return None
    return 14 + (head[13] & 7)


def _video_pts(head):
    """Marker-checked PTS of an MPEG-2 video PES header, or None."""
    if len(head) < 14 or (head[6] & 0xC0) != 0x80 or not head[7] & 0x80 or head[8] < 5:
        return None
    b = head[9:14]
    if (b[0] & 0xF0) not in (0x20, 0x30) or not (b[0] & 1 and b[2] & 1 and b[4] & 1):
        return None
    return ((b[0] >> 1) & 7) << 30 | b[1] << 22 | (b[2] >> 1) << 15 | b[3] << 7 | b[4] >> 1


def inspect_program_stream(path, *, offset=SYSTEM_HEADER_BYTES, check=lambda: None, max_gap_s=1.0, max_bytes=MAX_STREAM_BYTES):
    """Walk the raw SD file from ``offset`` (after the IMKH header) packet by packet.

    Complete means: contiguous MPEG-2 pack/PES packets up to the end, optionally closed
    by the program end code and/or the vendor trailer, nothing truncated or skipped.
    Video PES of declared length 0 run to the next valid pack header (or the end). Reads
    headers only (constant memory); ``check()`` runs every 4096 packets (cancel/access).
    The PTS span is None when it is ambiguous (fewer than 2 PTS, a jump over ``max_gap_s``
    or a backwards step that is not a 33-bit wrap), as in pyEzvizApi."""
    report = ProgramStreamReport(); first = last = previous = None; wraps = 0; gap = 0
    with open(path, 'rb') as source:
        source.seek(0, 2); size = source.tell()
        if size > max_bytes:
            raise ValueError('SD file larger than the inspection bound.')
        position = offset
        while True:
            if report.packets % 4096 == 0:
                check()
            if position == size:
                report.complete = report.packets > 0; report.reason = 'complete' if report.complete else 'empty'; break
            source.seek(position); head = source.read(19)
            rest = size - position
            if head[:3] != b'\0\0\1':
                if rest == len(VENDOR_TRAILER) and head[:8] == VENDOR_TRAILER and report.packets:
                    report.vendor_trailer = True; report.complete = True; report.reason = 'complete'; break
                report.reason = 'no_start_code'; report.truncated_at = position; break
            if len(head) < 4:
                report.reason = 'truncated_packet'; report.truncated_at = position; break
            sid = head[3]
            if sid == 0xB9:
                source.seek(position + 4); tail = source.read(len(VENDOR_TRAILER) + 1)
                report.end_code = True
                if tail in (b'', VENDOR_TRAILER) and report.packets:
                    report.vendor_trailer = tail == VENDOR_TRAILER; report.complete = True; report.reason = 'complete'
                else:
                    report.reason = 'data_after_end_code'; report.truncated_at = position
                break
            if sid == 0xBA:
                length = _pack_length(head)
                if length is None:
                    report.reason = 'truncated_packet' if rest < 14 else 'unsupported_pack'; report.truncated_at = position; break
                report.packs += 1
            elif 0xBB <= sid <= 0xEF:
                if len(head) < 6:
                    report.reason = 'truncated_packet'; report.truncated_at = position; break
                declared = struct.unpack_from('!H', head, 4)[0]
                if declared:
                    length = 6 + declared
                elif 0xE0 <= sid <= 0xEF:
                    length = _unbounded_length(source, position, size); report.unbounded_video += 1
                else:
                    report.reason = 'zero_length_packet'; report.truncated_at = position; break
                if 0xE0 <= sid <= 0xEF:
                    report.video_packets += 1; pts = _video_pts(head) if length >= 14 else None
                    if pts is not None:
                        report.video_pts += 1
                        if first is None:
                            first = pts
                        elif pts >= previous:
                            gap = max(gap, pts - previous)
                        elif previous >= (1 << 33) - 450000 and pts <= 450000:
                            wraps += 1; gap = max(gap, (1 << 33) - previous + pts)
                        else:
                            report.pts_backwards += 1
                        previous = pts; last = pts + wraps * (1 << 33)
                elif 0xC0 <= sid <= 0xDF:
                    report.audio_packets += 1
                else:
                    report.other_packets += 1
            else:
                report.reason = 'unknown_stream_id'; report.truncated_at = position; break
            if position + length > size:
                report.reason = 'truncated_packet'; report.truncated_at = position; break
            report.packets += 1; position += length
        report.framed_bytes = position - offset
    if report.video_pts >= 2:
        report.max_pts_gap_s = gap / 90000
        if not report.pts_backwards and report.max_pts_gap_s <= max_gap_s:
            report.pts_span_s = (last - first) / 90000
    return report


def _unbounded_length(source, position, size):
    """Bytes from ``position`` to the next valid MPEG-2 pack header / end code, or EOF."""
    cursor = position + 6; carry = b''
    while cursor < size:
        source.seek(cursor); chunk = source.read(65536)
        data = carry + chunk; base = cursor - len(carry); index = data.find(b'\0\0\1')
        while index >= 0:
            sid = data[index + 3] if index + 3 < len(data) else None
            if sid == 0xB9:
                return base + index - position
            if sid == 0xBA:
                source.seek(base + index); head = source.read(14)
                if _pack_length(head) is not None:
                    return base + index - position
            index = data.find(b'\0\0\1', index + 1)
        carry = data[-3:]; cursor += len(chunk)
    return size - position


def coverage(report, requested_s):
    """pyEzvizApi's acceptance rule as a diagnostic: span >= requested - min(1 s, 5 %).

    Production keeps its own FFmpeg duration gate (>= requested - 2 s); this only says
    whether the clear PES timestamps also cover the request and by how much they fall
    short. None = not measurable (no unambiguous span)."""
    if report.pts_span_s is None:
        return None
    required = requested_s - min(1.0, requested_s * 0.05)
    return {'pts_span_s': report.pts_span_s, 'required_s': required, 'covered': report.pts_span_s >= required,
            'shortfall_s': max(0.0, required - report.pts_span_s)}


# -- logout and identity --------------------------------------------------------------

@dataclass(frozen=True)
class LogoutOutcome:
    state: str            # 'acknowledged' | 'refused' | 'no_reply' | 'not_logged_in'
    status: int = None


def close_releasing(session):
    """Logout that runs also after cancellation, with its outcome (never raises NativeError).

    ``camera_native.Session.close`` opens the logout connection through ``self.wire``,
    which honours ``self.stop``: once a job is cancelled the logout is refused before it
    is sent and the device session stays open (reproduced on the loopback fake). Here the
    stop event is detached for the one logout, which keeps its own 2 s budget, and the
    reply status is recorded (pyEzvizApi requires status 1; the SDK returns TRUE for any
    reply, so this is a diagnostic, not a failure). Sent once, never resent; afterwards the
    session is in the state ``close()`` leaves (``close()`` sends nothing more)."""
    if not session.session_id:
        return LogoutOutcome('not_logged_in')
    outcome = LogoutOutcome('no_reply'); stop = session.stop
    session.deadline = max(session.deadline, time.monotonic() + 2); session.stop = None
    try:
        with session.wire(idle=1) as wire:
            wire.send(session.command(LOGOUT)); _, status, _, _ = wire.frame()
            outcome = LogoutOutcome('acknowledged' if status == 1 else 'refused', status)
    except native.NativeError:
        pass
    finally:
        session.stop = stop
        keeps_password = hasattr(session, 'auth_base')   # SessionV2 keeps it for re-login
        password = session.password
        session.session_id = None
        session.close()                                   # local state only: nothing is sent
        session.key = None
        session.password = password if keeps_password else b''
    session.logout_outcome = outcome
    return outcome


def login_serial(session):
    """Device serial from the second login reply (bytes 4:48, NUL-terminated), as
    pyEzvizApi checks it; only ``SessionV2`` keeps that reply (``login_frames``)."""
    frames = getattr(session, 'login_frames', None) or []
    if len(frames) < 2 or len(frames[1]) < 4 or len(frames[1][3]) < 48:
        return None
    value = frames[1][3][4:48].split(b'\0', 1)[0]
    return value.decode('ascii') if value and value.isascii() and value.isalnum() else None


def identity_matches(session, expected):
    """True/False when both serials are known (suffix match: the login serial carries the
    model prefix); None when it cannot be checked. Production rows store no serial yet."""
    serial = login_serial(session)
    if serial is None or not expected:
        return None
    return serial.endswith(str(expected))


# -- search ---------------------------------------------------------------------------

class SearchReceiver:
    """Pure 25/27/26 search state machine with production's rules (camera_native.files)."""

    def __init__(self, *, max_records=MAX_RECORDS):
        self.rows = []; self.begun = False; self.done = False; self.max_records = max_records

    def feed(self, kind, payload):
        if self.done:
            raise native.NativeError('Elenco SD non valido.')
        if kind == SEARCH_BEGIN and not payload and not self.begun:
            self.begun = True; return
        if kind == SEARCH_END and not payload and self.begun:
            self.done = True; return
        if kind != SEARCH_RECORDS or not self.begun or len(payload) < 4:
            raise native.NativeError('Elenco SD non valido.')
        count = struct.unpack_from('!I', payload)[0]
        if not 1 <= count <= self.max_records or len(payload) != 4 + count * RECORD_BYTES:
            raise native.NativeError('Elenco SD incompleto.')
        for offset in range(4, len(payload), RECORD_BYTES):
            item = payload[offset:offset + RECORD_BYTES]; begin, finish, size = struct.unpack_from('!3I', item, 32)
            # Local wall-clock values encoded as Unix-like words (as production).
            begin = datetime.fromtimestamp(begin, timezone.utc).replace(tzinfo=None)
            finish = datetime.fromtimestamp(finish, timezone.utc).replace(tzinfo=None)
            name = item[:32].split(b'\0', 1)[0]
            if not name or finish < begin:
                raise native.NativeError('Metadati del filmato SD non validi.')
            self.rows.append({'name': name, 'start': begin, 'end': finish, 'size': size})
        if len(self.rows) > self.max_records:
            raise native.NativeError('Troppi filmati: scegliere un intervallo minore.')


def catalog_anomalies(rows, start, end):
    """Counts of records the SDK passes through unchanged (bench): duplicates, records
    outside the requested range, zero-length and tiny (< 1024 bytes) files."""
    seen = set(); result = {'records': len(rows), 'duplicates': 0, 'outside_range': 0, 'zero_length': 0, 'tiny_size': 0}
    for row in rows:
        key = (row['name'], row['start'], row['end'])
        result['duplicates'] += key in seen; seen.add(key)
        result['outside_range'] += row['end'] <= start or row['start'] >= end
        result['zero_length'] += row['end'] == row['start']
        result['tiny_size'] += row['size'] < 1024
    return result


def edge_chunk_profile(event):
    """Where a native_recordings event lies in its SD file (for incomplete_transfer analysis).

    A chunk shorter than a GOP at a file edge can contain no keyframe: firmware that rounds
    the requested end down to a keyframe (native_recordings comment) then sends the header
    and the end block only, which the SDK reports as position 100 with a 40-byte file."""
    def instant(value):
        return datetime.fromisoformat(value.replace('Z', '+00:00'))
    start, end = instant(event['start']), instant(event['end'])
    file_start, file_end = instant(event['native_start']), instant(event['native_end'])
    return {'duration_s': (end - start).total_seconds(), 'from_file_start_s': (start - file_start).total_seconds(),
            'to_file_end_s': (file_end - end).total_seconds(), 'at_file_start': start == file_start, 'at_file_end': end == file_end}


# -- SDK fixture comparison -----------------------------------------------------------

# Cases where production (and this candidate by default) is deliberately stricter than the
# SDK: the SDK writes/accepts the stream, the native receiver refuses it with this cause.
STRICTER = {'repeated_header': 'repeated_header', 'unknown_block': 'unknown_block',
            'end_with_payload': 'end_with_payload', 'header_size_mismatch': 'invalid_header',
            'header_not_imkh': 'invalid_header', 'interleaved_status151': 'control_frame'}
SEARCH_STRICTER = {'search_count_mismatch', 'search_records_without_begin', 'search_reversed'}


def _replay(steps, receiver):
    """Feed fixture script steps; returns (cause, written, closed, held)."""
    written = 0
    for step in steps:
        if step[0] == 'close':
            return 'connection_lost', written, True, False
        if step[0] == 'hold':
            return 'in_progress', written, False, True
        if step[0] == 'frame':
            raw = bytes.fromhex(step[1]); kind, payload = struct.unpack_from('!I', raw, 4)[0], raw[8:16]
        else:
            kind, length, data = step[1], step[2], step[3]
            payload = bytes.fromhex(data) if data is not None else bytes(length)
        try:
            out = receiver.feed(kind, payload)
        except native.NativeError:
            return receiver.report.end_cause, written, False, False
        written += len(out or b'')
        if receiver.done:
            return 'complete', written, False, False
    return 'in_progress', written, False, False


def compare_sdk_fixture(data):
    """(case, reason) pairs where the candidate disagrees with the recorded SDK outcome."""
    bad = []; scripts = data['scripts']
    for case in data['cases']:
        name = case['name']
        if case['kind'] == 'download':
            sdk_done, sdk_lost = case['final_position'] == 100, case['final_position'] == 200
            cause, written, _, held = _replay(scripts[name], StreamReceiver())
            tolerant, tolerant_written, _, _ = _replay(scripts[name], StreamReceiver(tolerate_control_frames=True))
            if name in STRICTER:
                if cause != STRICTER[name] or not sdk_done:
                    bad.append((name, 'expected deliberate refusal %s, got %s' % (STRICTER[name], cause)))
                if name == 'interleaved_status151' and (tolerant != 'complete' or tolerant_written != case['file_len']):
                    bad.append((name, 'tolerant receiver does not write what the SDK wrote'))
                continue
            if held:
                if case['final_position'] != 0:
                    bad.append((name, 'SDK progressed without an end block: advertised words are used'))
                continue
            if cause == 'control_frame' and tolerant == 'connection_lost' and sdk_lost:
                continue   # refused earlier than the SDK, which skipped the frame and then lost the connection
            if sdk_lost != (cause == 'connection_lost'):
                bad.append((name, 'connection loss classified %s, SDK position %s' % (cause, case['final_position'])))
            if sdk_done:
                small = case['file_len'] < MIN_STREAM_BYTES
                if small and cause not in ('empty_stream', 'short_stream', 'end_before_header'):
                    bad.append((name, 'SDK 100%% with %d bytes classified %s' % (case['file_len'], cause)))
                if not small and (cause != 'complete' or written != case['file_len']):
                    bad.append((name, 'complete stream: %s, %d vs SDK %d bytes' % (cause, written, case['file_len'])))
        elif case['kind'] == 'search':
            steps = scripts[name]; receiver = SearchReceiver(); outcome = 'complete'
            ack = bytes.fromhex(steps[0][1]) if steps and steps[0][0] == 'frame' else b''
            if len(ack) == 16 and struct.unpack_from('!I', ack, 8)[0] != 1:
                outcome = 'refused'
            else:
                try:
                    for step in steps[1:]:
                        if step[0] == 'close':
                            outcome = 'connection_lost'; break
                        receiver.feed(step[1], bytes.fromhex(step[3]) if step[3] is not None else bytes(step[2]))
                    if outcome == 'complete' and not receiver.done:
                        outcome = 'connection_lost'
                except native.NativeError:
                    outcome = 'invalid'
            sdk_ok = case['handle_ok'] and case['states'] and case['states'][-1] in (1001, 1003)
            if name in SEARCH_STRICTER:
                if outcome != 'invalid' or not sdk_ok:
                    bad.append((name, 'expected deliberate refusal, got %s' % outcome))
            elif (outcome == 'complete') != bool(sdk_ok):
                bad.append((name, 'search outcome %s vs SDK states %s' % (outcome, case.get('states'))))
            elif outcome == 'complete' and len(receiver.rows) != len(case['results']):
                bad.append((name, 'record count %d vs SDK %d' % (len(receiver.rows), len(case['results']))))
        elif case['kind'] == 'logout':
            if case.get('result') != 1:
                bad.append((name, 'SDK logout returned FALSE: an unacknowledged logout would be an SDK failure'))
    return bad
