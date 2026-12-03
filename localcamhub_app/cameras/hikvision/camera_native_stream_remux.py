# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Bounded pure-Python MPEG-2 Program Stream parser, frame assembler and muxer (no SDK).

NOT used by the application: the live view keeps the cameras' RTSP through MediaMTX.
Nothing here touches a device, a socket or a file; inputs are bytes, outputs are bytes
and small records. Every buffer is bounded and unknown shapes fail closed
(``RemuxError``); nothing is guessed past an unrecognised byte.

* ``walk`` / ``complete_prefix_length``: authoritative packet bounds of an MPEG-PS
  (ISO/IEC 13818-1 2.5.3): pack header (MPEG-2 marker bits checked, stuffing),
  system header, program stream map, PES (C0-EF, BD), padding, private stream 2 and
  the end code. The "complete prefix" idea (only fully bounded packets are released,
  a trailing partial one stays buffered) and the marker-validated pack/PTS checks follow
  pyEzvizApi ``pyezvizapi/streaming/media/mpegps.py`` @ 57be4a4f (Apache-2.0, re-implemented,
  no code copied). A zero-length video PES (unbounded, seen in some vendor streams) is
  refused by default; ``allow_unbounded_video=True`` bounds it at the next start code
  that parses as a complete packet, like upstream's walker.
* ``PsParser``: incremental demux to ``Pes`` records (PTS/DTS marker-checked, PSM stream
  types with the CRC-32/MPEG-2 checked and reported, not enforced: camera PSM CRCs
  were never observed).
* ``FrameAssembler``: PES -> access units (``EsFrame``): consecutive video PES without a
  new PTS are one frame, the next PTS or any non-video PES closes it; frame type from the NAL units (H.264
  slice_type, HEVC IRAP). ``sdk_packet_type`` maps it to the public
  NET_DVR_PACKET_INFO_EX dwPacketType numbers (1 I, 2 B, 3 P, 10 audio); the bench
  comparison with the SDK's ES callback is recorded in test_stream_sdk_fixtures.json.
* ``PsMuxer``: ES -> MPEG-PS (pack + optional system header + PSM with CRC + PES with
  PTS/DTS, payload split at the PES length limit). Used to build synthetic fixtures and
  to remux RTP-depacketized access units (camera_native_rtp) into the PS that the
  existing PS consumers accept.
* ``pts_span_seconds``: presentation span with the 33-bit wrap; resets, reorders and
  (optionally) gaps make it ``None`` instead of a guess (idea from pyEzvizApi
  ``mpeg_ps_video_pts_span_seconds``).
* ``validate_complete_ps``: contiguous framing from the first byte to the end, optional
  end code; used to check a finite stream (for instance the media of the microSD blocks
  19/20 after the IMKH header) without trusting a parsed prefix.
"""
from dataclasses import dataclass
import struct

START = b'\0\0\1'
PACK, END_CODE, SYSTEM_HEADER, PSM, PRIVATE_1, PADDING, PRIVATE_2 = 0xBA, 0xB9, 0xBB, 0xBC, 0xBD, 0xBE, 0xBF
PTS_CLOCK = 90000
PTS_WRAP = 1 << 33
MAX_BUFFER = 4 * 1024 ** 2
MAX_FRAME = 8 * 1024 ** 2
MAX_PES_LENGTH = 0xFFFF

# Program stream map stream_type values (ISO/IEC 13818-1 table 2-34 and Hikvision private use,
# the same table as STREAM_TYPE_NAMES of the private preview client module; this module
# deliberately does not import or name the private preview modules).
STREAM_TYPES = {0x1B: 'h264', 0x24: 'hevc', 0x0F: 'aac', 0x90: 'g711a', 0x91: 'g711u', 0x92: 'g722',
                0x93: 'g726', 0x02: 'mpeg2', 0x10: 'mpeg4', 0x03: 'mp1a', 0x04: 'mp2a'}
STREAM_TYPE_OF = {name: code for code, name in STREAM_TYPES.items()}
# Public NET_DVR_PACKET_INFO_EX.dwPacketType numbers.
SDK_PACKET_TYPES = {'I': 1, 'B': 2, 'P': 3, 'audio': 10, 'private': 11}


class RemuxError(ValueError):
    """Input outside the bounded, evidenced subset: fail closed."""


def is_video(stream_id):
    return 0xE0 <= stream_id <= 0xEF


def is_audio(stream_id):
    return 0xC0 <= stream_id <= 0xDF


def kind_of(stream_id):
    return 'video' if is_video(stream_id) else 'audio' if is_audio(stream_id) else 'private'


# --------------------------------------------------------------------------- packet bounds

@dataclass(frozen=True)
class PsPacket:
    start: int
    end: int
    stream_id: int


def _mpeg2_pack(data, pos):
    return (data[pos + 4] & 0xC4 == 0x44 and data[pos + 6] & 0x04 and data[pos + 8] & 0x04
            and data[pos + 12] & 0x03 == 0x03 and data[pos + 13] & 0xF8 == 0xF8)


def _pes_header_ok(data, pos, end):
    if pos + 9 > end or data[pos + 6] & 0xC0 != 0x80:
        return False
    return pos + 9 + data[pos + 8] <= end


def packet_end(data, pos, *, allow_unbounded_video=False):
    """End of the complete packet at ``pos``; None when incomplete. Raises on a byte
    that is not a program-stream start code."""
    if len(data) - pos < 4:
        return None
    if data[pos:pos + 3] != START:
        raise RemuxError('Program stream lost start-code alignment.')
    code = data[pos + 3]
    if code == END_CODE:
        return pos + 4
    if code == PACK:
        if len(data) - pos < 14:
            return None
        if not _mpeg2_pack(data, pos):
            raise RemuxError('Only MPEG-2 pack headers with valid marker bits are accepted.')
        end = pos + 14 + (data[pos + 13] & 7)
        return end if end <= len(data) else None
    if code < SYSTEM_HEADER:
        raise RemuxError('Unexpected start code in a program stream.')
    if len(data) - pos < 6:
        return None
    length, = struct.unpack_from('!H', data, pos + 4)
    if length == 0 and is_video(code):
        if not allow_unbounded_video:
            raise RemuxError('Unbounded video PES refused (allow_unbounded_video=False).')
        if len(data) - pos < 9:
            return None
        if not _pes_header_ok(data, pos, len(data)):
            raise RemuxError('PES header invalid.')
        nxt = _next_complete(data, pos + 9 + data[pos + 8])
        return nxt  # None: still open, wait for more bytes
    if length == 0 and code >= 0xC0:
        raise RemuxError('Empty PES packet.')
    end = pos + 6 + length
    if end > len(data):
        return None
    if (code >= 0xC0 or code == PRIVATE_1) and not _pes_header_ok(data, pos, end):
        raise RemuxError('PES header invalid.')
    return end


def _zero_length_video(data, pos):
    return (len(data) - pos >= 9 and data[pos:pos + 3] == START and is_video(data[pos + 3])
            and data[pos + 4:pos + 6] == b'\0\0' and _pes_header_ok(data, pos, len(data)))


def _next_complete(data, pos):
    """First start code at or after ``pos`` that parses as a complete bounded packet or
    opens another zero-length video PES (Annex-B NAL headers are < 0x80, never a PS code)."""
    i = data.find(START, pos)
    while 0 <= i:
        if _zero_length_video(data, i):
            return i
        try:
            if data[i + 3:i + 4] and data[i + 3] >= END_CODE and packet_end(data, i) is not None:
                return i
        except RemuxError:
            pass
        i = data.find(START, i + 1)
    return None


def walk(data, *, start=0, allow_unbounded_video=False):
    """Complete packets from ``start``; returns (packets, end_of_complete_prefix)."""
    view = bytes(data); packets = []; pos = start
    while True:
        end = packet_end(view, pos, allow_unbounded_video=allow_unbounded_video)
        if end is None:
            return packets, pos
        packets.append(PsPacket(pos, end, view[pos + 3])); pos = end


def complete_prefix_length(data, **options):
    return walk(data, **options)[1]


def validate_complete_ps(data, *, allow_unbounded_video=False, vendor_trailer=None):
    """Raise unless ``data`` is contiguous complete PS framing to its last byte. A
    caller-named ``vendor_trailer`` (pyEzvizApi documents ``$kih\\x04\\x03\\x02\\x01`` on
    EZVIZ cloud SD playback; not observed on our cameras) is removed first."""
    view = bytes(data)
    if vendor_trailer:
        if not view.endswith(vendor_trailer):
            raise RemuxError('Expected vendor trailer missing.')
        view = view[:-len(vendor_trailer)]
    if not view.startswith(START + bytes([PACK])):
        raise RemuxError('Program stream must start with a pack header.')
    packets, end = walk(view, allow_unbounded_video=allow_unbounded_video)
    if end != len(view):
        raise RemuxError('Program stream ends with a partial packet.')
    if any(p.stream_id == END_CODE for p in packets[:-1]):
        raise RemuxError('Data after the program end code.')
    return packets


# --------------------------------------------------------------------------- PES and PSM

@dataclass(frozen=True)
class Pes:
    stream_id: int
    kind: str
    stream_type: object   # PSM stream_type or None
    pts: object
    dts: object
    aligned: bool         # data_alignment_indicator
    payload: bytes


def _timestamp(data, offset, prefix):
    b = data[offset:offset + 5]
    if len(b) < 5 or b[0] >> 4 not in prefix or not (b[0] & b[2] & b[4] & 1):
        raise RemuxError('PES timestamp marker bits invalid.')
    return ((b[0] >> 1) & 7) << 30 | b[1] << 22 | (b[2] >> 1) << 15 | b[3] << 7 | b[4] >> 1


def parse_pes(packet, stream_types=None):
    """One complete PES packet (MPEG-2 header) -> Pes."""
    code = packet[3]
    if not (_pes_header_ok(packet, 0, len(packet))):
        raise RemuxError('Only MPEG-2 PES headers are accepted.')
    flags = packet[7] >> 6; hlen = packet[8]
    if flags == 1:
        raise RemuxError('PES with DTS and no PTS.')
    if (flags == 2 and hlen < 5) or (flags == 3 and hlen < 10):
        raise RemuxError('PES header too short for its timestamps.')
    pts = _timestamp(packet, 9, (2, 3)) if flags & 2 else None
    dts = _timestamp(packet, 14, (1,)) if flags == 3 else None
    return Pes(code, kind_of(code), (stream_types or {}).get(code), pts, dts, bool(packet[6] & 4), bytes(packet[9 + hlen:]))


def crc32_mpeg2(data):
    crc = 0xFFFFFFFF
    for byte in data:
        crc ^= byte << 24
        for _ in range(8):
            crc = ((crc << 1) ^ 0x04C11DB7) & 0xFFFFFFFF if crc & 0x80000000 else (crc << 1) & 0xFFFFFFFF
    return crc


@dataclass(frozen=True)
class ProgramStreamMap:
    stream_types: dict
    crc_ok: bool


def parse_psm(packet):
    if len(packet) < 16:
        raise RemuxError('Program stream map too short.')
    info, = struct.unpack_from('!H', packet, 8); pos = 10 + info
    if pos + 2 > len(packet):
        raise RemuxError('Program stream map truncated.')
    es_len, = struct.unpack_from('!H', packet, pos); pos += 2; end = pos + es_len
    if end + 4 != len(packet):
        raise RemuxError('Program stream map length mismatch.')
    types = {}
    while pos < end:
        if pos + 4 > end:
            raise RemuxError('Program stream map entry truncated.')
        stream_type, es_id, ilen = packet[pos], packet[pos + 1], struct.unpack_from('!H', packet, pos + 2)[0]
        types[es_id] = stream_type; pos += 4 + ilen
    if pos != end:
        raise RemuxError('Program stream map entry overruns.')
    crc, = struct.unpack_from('!I', packet, end)
    return ProgramStreamMap(types, crc32_mpeg2(packet[:end]) == crc)


class PsParser:
    """Feed chunks, get Pes records in order. ``sync='pack'`` skips leading bytes up to the
    first pack header (like the SDK, which starts at any recv boundary); ``sync='strict'``
    requires the stream to start with one."""

    def __init__(self, *, sync='pack', max_buffer=MAX_BUFFER, allow_unbounded_video=False):
        if sync not in ('pack', 'strict'):
            raise RemuxError('Unknown sync mode.')
        self.sync = sync; self.max_buffer = max_buffer; self.allow_unbounded_video = allow_unbounded_video
        self.buffer = bytearray(); self.synced = False; self.psm = None; self.ended = False
        self.packets = 0; self.skipped = 0

    @property
    def stream_types(self):
        return self.psm.stream_types if self.psm else {}

    def feed(self, data):
        if self.ended:
            raise RemuxError('Data after the program end code.')
        if len(self.buffer) + len(data) > self.max_buffer:
            raise RemuxError('Program stream buffer limit exceeded.')
        self.buffer += data
        if not self.synced:
            at = self.buffer.find(START + bytes([PACK]))
            if self.sync == 'strict' and len(self.buffer) >= 4 and at != 0:
                raise RemuxError('Program stream does not start with a pack header.')
            if at < 0:
                drop = max(0, len(self.buffer) - 3) if self.sync == 'pack' else 0
                self.skipped += drop; del self.buffer[:drop]
                return []
            self.skipped += at; del self.buffer[:at]; self.synced = True
        packets, end = walk(self.buffer, allow_unbounded_video=self.allow_unbounded_video)
        view = bytes(self.buffer[:end]); del self.buffer[:end]; out = []
        for packet in packets:
            raw = view[packet.start:packet.end]; self.packets += 1
            if packet.stream_id == PSM:
                self.psm = parse_psm(raw)
            elif packet.stream_id == END_CODE:
                self.ended = True
            elif packet.stream_id == PRIVATE_1 or packet.stream_id >= 0xC0:
                out.append(parse_pes(raw, self.stream_types))
        return out

    def finish(self):
        """For a finite stream: the last zero-length video PES (when allowed) runs to the
        end; any other buffered partial packet raises."""
        if not self.buffer:
            return []
        if self.allow_unbounded_video and _zero_length_video(self.buffer, 0):
            raw = bytes(self.buffer); self.buffer.clear()
            return [parse_pes(raw, self.stream_types)]
        raise RemuxError('Program stream ended with a partial packet.')


# --------------------------------------------------------------------------- Annex B / NAL

def split_annexb(data):
    """NAL units of an Annex-B byte string (3- or 4-byte start codes)."""
    view = bytes(data); starts = []; i = view.find(START)
    while i >= 0:
        starts.append(i + 3); i = view.find(START, i + 3)
    nals = []
    for n, s in enumerate(starts):
        e = starts[n + 1] - 3 if n + 1 < len(starts) else len(view)
        while e > s and view[e - 1] == 0 and n + 1 < len(starts):
            e -= 1
        if e > s:
            nals.append(view[s:e])
    return nals


def _rbsp(nal, limit=32):
    out = bytearray(); zeros = 0
    for byte in nal[:limit]:
        if zeros >= 2 and byte == 3:
            zeros = 0; continue
        out.append(byte); zeros = zeros + 1 if byte == 0 else 0
    return bytes(out)


class _Bits:
    def __init__(self, data):
        self.data = data; self.pos = 0

    def bit(self):
        if self.pos >= 8 * len(self.data):
            raise RemuxError('Slice header truncated.')
        value = self.data[self.pos >> 3] >> (7 - (self.pos & 7)) & 1; self.pos += 1
        return value

    def ue(self):
        zeros = 0
        while self.bit() == 0:
            zeros += 1
            if zeros > 31:
                raise RemuxError('Exp-Golomb code too long.')
        value = 0
        for _ in range(zeros):
            value = value << 1 | self.bit()
        return (1 << zeros) - 1 + value


def h264_frame_type(nals):
    """'I' / 'P' / 'B' from the first VCL NAL of an H.264 access unit, None without one."""
    for nal in nals:
        if not nal:
            continue
        nal_type = nal[0] & 0x1F
        if nal_type == 5:
            return 'I'
        if nal_type == 1:
            bits = _Bits(_rbsp(nal[1:])); bits.ue()
            return {0: 'P', 1: 'B', 2: 'I', 3: 'P', 4: 'I'}[bits.ue() % 5]
    return None


def hevc_frame_type(nals):
    """'I' for an IRAP picture (NAL types 16..21); None otherwise (slice_type needs the PPS)."""
    for nal in nals:
        if len(nal) >= 2 and (nal[0] >> 1) & 0x3F <= 31:
            return 'I' if 16 <= (nal[0] >> 1) & 0x3F <= 21 else None
    return None


# --------------------------------------------------------------------------- frames

@dataclass(frozen=True)
class EsFrame:
    kind: str              # 'video' / 'audio' / 'private'
    stream_id: int
    codec: object          # 'h264', 'hevc', 'g711a', ... or None
    pts: object
    dts: object
    frame_type: object     # 'I' / 'P' / 'B' for video when known
    pes_count: int
    data: bytes

    @property
    def sdk_packet_type(self):
        """Public NET_DVR_PACKET_INFO_EX dwPacketType number, None when not determinable."""
        if self.kind != 'video':
            return SDK_PACKET_TYPES[self.kind]
        return SDK_PACKET_TYPES.get(self.frame_type)


class FrameAssembler:
    """Pes -> EsFrame. ``video_codec`` overrides the PSM (for instance from IMKH)."""

    def __init__(self, *, video_codec=None, max_frame=MAX_FRAME):
        self.video_codec = video_codec; self.max_frame = max_frame; self._open = None

    def _codec(self, pes):
        return STREAM_TYPES.get(pes.stream_type) if pes.stream_type is not None else None

    def _close(self):
        if self._open is None:
            return []
        pes, parts, count = self._open; self._open = None
        data = b''.join(parts); codec = self.video_codec or self._codec(pes)
        nals = split_annexb(data) if codec in ('h264', 'hevc') else []
        frame_type = h264_frame_type(nals) if codec == 'h264' else hevc_frame_type(nals) if codec == 'hevc' else None
        return [EsFrame('video', pes.stream_id, codec, pes.pts, pes.dts, frame_type, count, data)]

    def feed(self, pes):
        if pes.kind != 'video':
            # A non-video PES ends the running video frame (frames stay in stream order).
            return self._close() + [EsFrame(pes.kind, pes.stream_id, self._codec(pes), pes.pts, pes.dts, None, 1, pes.payload)]
        out = []
        if self._open is not None and (pes.pts is not None or pes.stream_id != self._open[0].stream_id):
            out += self._close()
        if self._open is None:
            self._open = (pes, [pes.payload], 1)
        else:
            first, parts, count = self._open; parts.append(pes.payload); self._open = (first, parts, count + 1)
        if sum(len(p) for p in self._open[1]) > self.max_frame:
            raise RemuxError('Video frame over the size limit.')
        return out

    def flush(self):
        return self._close()


def demux_frames(data, *, video_codec=None, allow_unbounded_video=False):
    """Whole finite stream (optional IMKH prefix) -> list of EsFrame; partial tail fails."""
    from localcamhub_app.cameras.hikvision.camera_native_stream_header import IMKH_SIZE, IMKH_MAGIC, parse_imkh, VIDEO_CODECS
    view = bytes(data)
    if view[:4] == IMKH_MAGIC:
        header = parse_imkh(view[:IMKH_SIZE]); view = view[IMKH_SIZE:]
        video_codec = video_codec or VIDEO_CODECS.get(header.video_codec_code)
    parser = PsParser(sync='strict', max_buffer=max(MAX_BUFFER, len(view) + 1), allow_unbounded_video=allow_unbounded_video)
    assembler = FrameAssembler(video_codec=video_codec); frames = []
    for pes in parser.feed(view) + parser.finish():
        frames += assembler.feed(pes)
    return frames + assembler.flush()


def to_elementary(frames):
    """Concatenate frames per kind: {'video': bytes (Annex B), 'audio': bytes, 'video_codec', 'audio_codec'}."""
    video = [f for f in frames if f.kind == 'video']; audio = [f for f in frames if f.kind == 'audio']
    return {'video': b''.join(f.data for f in video), 'audio': b''.join(f.data for f in audio),
            'video_codec': next((f.codec for f in video if f.codec), None), 'audio_codec': next((f.codec for f in audio if f.codec), None)}


# --------------------------------------------------------------------------- timing

def pts_span_seconds(pts_values, *, max_gap_seconds=None, transition_seconds=5):
    """Span of non-decreasing PTS with at most 33-bit wraps; None when ambiguous."""
    values = [p for p in pts_values if p is not None]
    if len(values) < 2:
        return None
    window = transition_seconds * PTS_CLOCK; wraps = 0
    for previous, current in zip(values, values[1:]):
        if current >= previous:
            if max_gap_seconds is not None and current - previous > max_gap_seconds * PTS_CLOCK:
                return None
            continue
        if previous >= PTS_WRAP - window and current <= window and PTS_WRAP - previous + current <= window:
            wraps += 1; continue
        return None
    return (values[-1] + wraps * PTS_WRAP - values[0]) / PTS_CLOCK


# --------------------------------------------------------------------------- muxer

def _ts_bytes(prefix, value):
    value &= PTS_WRAP - 1
    return bytes((prefix << 4 | (value >> 29) & 0x0E | 1, (value >> 22) & 0xFF, (value >> 14) & 0xFE | 1,
                  (value >> 7) & 0xFF, (value << 1) & 0xFE | 1))


def pack_header(scr=0, mux_rate=0x3FFFF, stuffing=0):
    """MPEG-2 pack header, SCR base in 90 kHz ticks (extension 0)."""
    if not 0 <= stuffing <= 7 or not 0 < mux_rate < 1 << 22:
        raise RemuxError('Invalid pack header values.')
    scr &= PTS_WRAP - 1
    b = bytes((0x44 | (scr >> 27) & 0x38 | (scr >> 28) & 0x03, (scr >> 20) & 0xFF,
               (scr >> 12) & 0xF8 | 0x04 | (scr >> 13) & 0x03, (scr >> 5) & 0xFF, (scr << 3) & 0xF8 | 0x04, 0x01,
               (mux_rate >> 14) & 0xFF, (mux_rate >> 6) & 0xFF, (mux_rate << 2) & 0xFC | 0x03, 0xF8 | stuffing))
    return START + bytes([PACK]) + b + b'\xff' * stuffing


def pack_scr(packet):
    """SCR base of a pack header built or accepted by this module."""
    b = packet[4:10]
    return ((b[0] >> 3) & 7) << 30 | (b[0] & 3) << 28 | b[1] << 20 | (b[2] >> 3) << 15 | (b[2] & 3) << 13 | b[3] << 5 | b[4] >> 3


def system_header(streams, rate_bound=0x3FFFF):
    """System header (2.5.3.5): rate bound, audio/video bounds, one P-STD entry per stream."""
    audio = sum(1 for s in streams if is_audio(s)); video = sum(1 for s in streams if is_video(s))
    body = bytearray((0x80 | (rate_bound >> 15) & 0x7F, (rate_bound >> 7) & 0xFF, (rate_bound << 1) & 0xFE | 1,
                      audio << 2, 0xE0 | video, 0x7F))
    for stream_id in streams:
        # '11', P-STD_buffer_bound_scale (1 video: x1024, 0 audio: x128), size bound
        body += bytes((stream_id, 0xE0 | 0x01, 0x00)) if is_video(stream_id) else bytes((stream_id, 0xC0, 0x20))
    return START + bytes([SYSTEM_HEADER]) + struct.pack('!H', len(body)) + bytes(body)


def program_stream_map(streams, version=0):
    """``streams``: {stream_id: stream_type}. CRC-32/MPEG-2 appended."""
    entries = b''.join(bytes((stream_type, stream_id, 0, 0)) for stream_id, stream_type in streams.items())
    body = bytes((0x80 | version & 0x1F, 0x01)) + struct.pack('!H', 0) + struct.pack('!H', len(entries)) + entries
    head = START + bytes([PSM]) + struct.pack('!H', len(body) + 4) + body
    return head + struct.pack('!I', crc32_mpeg2(head))


def pes_packets(stream_id, payload, pts=None, dts=None, *, aligned=True, max_payload=None):
    """One or more PES packets carrying ``payload``; timestamps on the first only."""
    if not (stream_id == PRIVATE_1 or 0xC0 <= stream_id <= 0xEF):
        raise RemuxError('Invalid PES stream id.')
    if dts is not None and pts is None:
        raise RemuxError('DTS needs a PTS.')
    out = []; first = True; pos = 0; data = bytes(payload)
    while first or pos < len(data):
        stamp = b''
        if first and pts is not None:
            stamp = _ts_bytes(3 if dts is not None else 2, pts) + (_ts_bytes(1, dts) if dts is not None else b'')
        flags = (0xC0 if dts is not None else 0x80) if first and pts is not None else 0
        room = MAX_PES_LENGTH - 3 - len(stamp)
        if max_payload is not None:
            room = min(room, max_payload)
        chunk = data[pos:pos + room]; pos += len(chunk)
        header = bytes((0x80 | (0x04 if first and aligned else 0), flags, len(stamp))) + stamp
        out.append(START + bytes([stream_id]) + struct.pack('!H', len(header) + len(chunk)) + header + chunk)
        first = False
    return b''.join(out)


class PsMuxer:
    """ES access units -> MPEG-PS. A pack header (SCR = frame DTS/PTS) precedes each video
    frame; system header + PSM precede each key frame and the first frame."""

    def __init__(self, streams, *, max_payload=None):
        if not streams or any(not (0xC0 <= s <= 0xEF) for s in streams):
            raise RemuxError('Invalid stream map.')
        self.streams = dict(streams); self.max_payload = max_payload; self.started = False

    def frame(self, stream_id, data, pts=None, dts=None, *, key=False):
        if stream_id not in self.streams:
            raise RemuxError('Stream not in the map.')
        out = b''
        if is_video(stream_id) or not self.started:
            scr = dts if dts is not None else pts if pts is not None else 0
            out += pack_header(max(0, scr - 3600) if scr else 0)
            if key or not self.started:
                out += system_header(self.streams) + program_stream_map(self.streams)
            self.started = True
        return out + pes_packets(stream_id, data, pts, dts, max_payload=self.max_payload)

    @staticmethod
    def end():
        return START + bytes([END_CODE])
