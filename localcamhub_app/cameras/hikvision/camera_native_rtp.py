# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Bounded pure-Python RTP depacketization for the RTSP data plane (no SDK, no device).

NOT used by the application: the live view keeps the cameras' RTSP through MediaMTX.
Nothing here opens a socket or a file; callers feed bytes and get records. Every
buffer is bounded; unknown shapes fail closed (``RtpError``), loss is reported, never
concealed.

* ``parse_rtp``: RFC 3550 header (version 2, CSRC list, header extension, padding).
* ``InterleavedReader``: RFC 2326 section 10.12 interleaved framing (``$``, channel,
  BE16 length) on an RTSP connection, with RTSP responses passed through as text.
* ``SequenceTracker``: 16-bit sequence continuity (gap, duplicate, late) with wrap.
* ``H264Depacketizer`` (RFC 6184: single NAL, STAP-A, FU-A; STAP-B/MTAP/FU-B refused),
  ``H265Depacketizer`` (RFC 7798: single NAL, AP, FU; PACI and DONL refused): access
  units closed by the marker bit or a timestamp change; a sequence gap drops the
  fragment in progress and marks the unit incomplete.
* ``Rfc3640AacDepacketizer``: mpeg4-generic AAC-hbr (sizeLength 13, indexLength 3)
  complete access units, optional ADTS wrapping. pyEzvizApi PR #309 (merge
  e8dd87ca) keeps "descriptor-backed, correctly framed" RFC 3640 AAC and never infers
  AAC from an unknown payload; the same rule is applied here (re-implemented).
* ``PsOverRtp``: Hikvision-style MPEG-PS carried in RTP payloads (PT 96 + MP2P), payloads
  concatenated in sequence order into camera_native_stream_remux.PsParser; a gap resets
  the parser to the next pack header.
* ``idmx_access_units``: length-prefixed IDMX/RTP records (camera_native_stream_header,
  derived from pyEzvizApi) -> Annex-B access units; codec decided from the NAL headers.
* ``RtpToPs``: depacketized access units -> MPEG-PS (camera_native_stream_remux.PsMuxer),
  so that RTSP media reaches the existing PS consumers (frame capture, G.711 mixing).

Bench (tools/stream_sdk_capture.py, test_stream_sdk_fixtures.json): on an RTP-over-RTSP
handle of the original SDK, SetStandardDataCallBack(Ex) returned TRUE but neither it nor
the real-data callback delivered anything for 14 framing/payload combinations, so no
SDK output exists to compare this module against; it implements the public RFCs only.
"""
from dataclasses import dataclass, field
import struct

from localcamhub_app.cameras.hikvision import camera_native_stream_header as stream_header
from localcamhub_app.cameras.hikvision import camera_native_stream_remux as remux

MAX_PACKET = 65535 + 4
MAX_FRAGMENT = 4 * 1024 ** 2
MAX_UNIT = 8 * 1024 ** 2
MAX_PENDING = 256 * 1024
ANNEXB = b'\0\0\0\1'


class RtpError(ValueError):
    """RTP input outside the bounded, standards-based subset: fail closed."""


# --------------------------------------------------------------------------- RTP header

@dataclass(frozen=True)
class RtpPacket:
    payload_type: int
    marker: bool
    sequence: int
    timestamp: int
    ssrc: int
    csrc: tuple
    extension_profile: object   # None without a header extension
    extension: bytes
    payload: bytes


def parse_rtp(data, *, max_size=MAX_PACKET):
    view = bytes(data)
    if not 12 <= len(view) <= max_size:
        raise RtpError('RTP packet size out of range.')
    b0, b1, sequence, timestamp, ssrc = struct.unpack_from('!BBHII', view)
    if b0 >> 6 != 2:
        raise RtpError('RTP version is not 2.')
    pos = 12 + 4 * (b0 & 0x0F)
    if pos > len(view):
        raise RtpError('RTP CSRC list truncated.')
    csrc = struct.unpack_from('!%dI' % (b0 & 0x0F), view, 12)
    profile = None; extension = b''
    if b0 & 0x10:
        if pos + 4 > len(view):
            raise RtpError('RTP extension header truncated.')
        profile, words = struct.unpack_from('!HH', view, pos); pos += 4
        if pos + 4 * words > len(view):
            raise RtpError('RTP extension truncated.')
        extension = view[pos:pos + 4 * words]; pos += 4 * words
    end = len(view)
    if b0 & 0x20:
        padding = view[-1]
        if padding == 0 or pos + padding > end:
            raise RtpError('RTP padding invalid.')
        end -= padding
    return RtpPacket(b1 & 0x7F, bool(b1 & 0x80), sequence, timestamp, ssrc, csrc, profile, extension, view[pos:end])


def build_rtp(payload_type, sequence, timestamp, payload, *, marker=False, ssrc=0x11223344, padding=0):
    """Synthetic RTP packet for fixtures and loopback peers."""
    b0 = 0x80 | (0x20 if padding else 0)
    tail = (bytes(padding - 1) + bytes([padding])) if padding else b''
    return struct.pack('!BBHII', b0, (0x80 if marker else 0) | payload_type, sequence & 0xFFFF,
                       timestamp & 0xFFFFFFFF, ssrc) + bytes(payload) + tail


# --------------------------------------------------------------------------- interleaved framing

def interleave(channel, packet):
    if not 0 <= channel <= 255 or len(packet) > 0xFFFF:
        raise RtpError('Invalid interleaved frame.')
    return b'$' + bytes([channel]) + struct.pack('!H', len(packet)) + bytes(packet)


class InterleavedReader:
    """Bytes of an RTSP connection -> ('rtp', channel, bytes) and ('rtsp', bytes) records."""

    def __init__(self, *, max_pending=MAX_PENDING, max_text=16384):
        self.buffer = bytearray(); self.max_pending = max_pending; self.max_text = max_text

    def feed(self, data):
        if len(self.buffer) + len(data) > self.max_pending:
            raise RtpError('Interleaved buffer limit exceeded.')
        self.buffer += data; out = []
        while self.buffer:
            if self.buffer[0] == 0x24:
                if len(self.buffer) < 4:
                    break
                length, = struct.unpack_from('!H', self.buffer, 2)
                if len(self.buffer) < 4 + length:
                    break
                out.append(('rtp', self.buffer[1], bytes(self.buffer[4:4 + length]))); del self.buffer[:4 + length]
            elif self.buffer[:5] == b'RTSP/'[:len(self.buffer[:5])]:
                end = self.buffer.find(b'\r\n\r\n')
                if end < 0:
                    if len(self.buffer) > self.max_text:
                        raise RtpError('RTSP response header too long.')
                    break
                head = bytes(self.buffer[:end]).decode('latin1'); body = 0
                for line in head.split('\r\n')[1:]:
                    name, _, value = line.partition(':')
                    if name.strip().lower() == 'content-length':
                        if not value.strip().isdigit() or int(value) > self.max_text:
                            raise RtpError('RTSP Content-Length invalid.')
                        body = int(value)
                total = end + 4 + body
                if len(self.buffer) < total:
                    break
                out.append(('rtsp', bytes(self.buffer[:total]))); del self.buffer[:total]
            else:
                raise RtpError('Interleaved stream lost framing.')
        return out


# --------------------------------------------------------------------------- continuity

class SequenceTracker:
    """Classifies each sequence number: 'first', 'next', 'gap', 'duplicate' or 'late'."""

    def __init__(self):
        self.last = None; self.received = 0; self.lost = 0; self.duplicates = 0; self.late = 0

    def update(self, sequence):
        self.received += 1
        if self.last is None:
            self.last = sequence; return 'first'
        delta = (sequence - self.last) & 0xFFFF
        if delta == 1:
            self.last = sequence; return 'next'
        if delta == 0:
            self.duplicates += 1; return 'duplicate'
        if delta < 0x8000:
            self.lost += delta - 1; self.last = sequence; return 'gap'
        self.late += 1; return 'late'


# --------------------------------------------------------------------------- video

@dataclass
class AccessUnit:
    codec: str
    timestamp: int
    nals: list = field(default_factory=list)
    complete: bool = True
    marker: bool = False

    def annexb(self):
        return b''.join(ANNEXB + nal for nal in self.nals)

    def key(self):
        if self.codec == 'h264':
            return any(n and n[0] & 0x1F == 5 for n in self.nals)
        return any(len(n) >= 2 and 16 <= (n[0] >> 1) & 0x3F <= 21 for n in self.nals)


class _VideoDepacketizer:
    codec = None

    def __init__(self, *, max_unit=MAX_UNIT):
        self.max_unit = max_unit; self.tracker = SequenceTracker(); self.unit = None; self.fragment = None
        self.dropped_fragments = 0

    def _drop_fragment(self):
        if self.fragment is not None:
            self.fragment = None; self.dropped_fragments += 1; self.unit.complete = False

    def _add(self, nal):
        if not nal:
            raise RtpError('Empty NAL unit.')
        self.unit.nals.append(bytes(nal))
        if sum(len(n) for n in self.unit.nals) > self.max_unit:
            raise RtpError('Access unit over the size limit.')

    def feed(self, packet):
        """RtpPacket -> list of closed AccessUnit."""
        status = self.tracker.update(packet.sequence)
        if status in ('duplicate', 'late'):
            return []
        out = []
        if self.unit is not None and self.unit.timestamp != packet.timestamp:
            out += self.flush()  # a new timestamp closes the unit (its marker was lost)
        if self.unit is None:
            self.unit = AccessUnit(self.codec, packet.timestamp)
        if status == 'gap':
            self.unit.complete = False; self._drop_fragment()
        self._payload(packet.payload, packet.timestamp)
        if packet.marker:
            self.unit.marker = True
            out += self.flush()
        return out

    def flush(self):
        if self.unit is None:
            return []
        self._drop_fragment()
        unit, self.unit = self.unit, None
        return [unit] if unit.nals else []

    def _fragment(self, start, end, header, data, timestamp):
        if start:
            if self.fragment is not None:
                self.dropped_fragments += 1; self.unit.complete = False
            self.fragment = [bytearray(header + data), timestamp]
        elif self.fragment is None:
            self.unit.complete = False; return  # continuation without its start: lost
        else:
            self.fragment[0] += data
        if len(self.fragment[0]) > MAX_FRAGMENT:
            raise RtpError('Fragmented NAL over the size limit.')
        if end:
            self._add(bytes(self.fragment[0])); self.fragment = None


class H264Depacketizer(_VideoDepacketizer):
    codec = 'h264'

    def _payload(self, payload, timestamp):
        if not payload:
            raise RtpError('Empty H.264 RTP payload.')
        nal_type = payload[0] & 0x1F
        if payload[0] & 0x80:
            raise RtpError('H.264 forbidden bit set.')
        if 1 <= nal_type <= 23:
            self._add(payload)
        elif nal_type == 24:
            pos = 1
            while pos < len(payload):
                if pos + 2 > len(payload):
                    raise RtpError('STAP-A truncated.')
                size, = struct.unpack_from('!H', payload, pos); pos += 2
                if size == 0 or pos + size > len(payload):
                    raise RtpError('STAP-A NAL size invalid.')
                self._add(payload[pos:pos + size]); pos += size
        elif nal_type == 28:
            if len(payload) < 2:
                raise RtpError('FU-A truncated.')
            fu = payload[1]
            if fu & 0x80 and fu & 0x40:
                raise RtpError('FU-A with start and end bits.')
            self._fragment(fu & 0x80, fu & 0x40, bytes([payload[0] & 0xE0 | fu & 0x1F]), payload[2:], timestamp)
        else:
            raise RtpError('H.264 RTP packetization type %d not supported.' % nal_type)


class H265Depacketizer(_VideoDepacketizer):
    codec = 'hevc'

    def _payload(self, payload, timestamp):
        if len(payload) < 2 or payload[0] & 0x80:
            raise RtpError('H.265 RTP payload header invalid.')
        nal_type = (payload[0] >> 1) & 0x3F
        if nal_type <= 47:
            self._add(payload)
        elif nal_type == 48:
            pos = 2
            while pos < len(payload):
                if pos + 2 > len(payload):
                    raise RtpError('H.265 AP truncated.')
                size, = struct.unpack_from('!H', payload, pos); pos += 2
                if size < 2 or pos + size > len(payload):
                    raise RtpError('H.265 AP NAL size invalid.')
                self._add(payload[pos:pos + size]); pos += size
        elif nal_type == 49:
            if len(payload) < 3:
                raise RtpError('H.265 FU truncated.')
            fu = payload[2]
            if fu & 0x80 and fu & 0x40:
                raise RtpError('H.265 FU with start and end bits.')
            header = bytes([payload[0] & 0x81 | (fu & 0x3F) << 1, payload[1]])
            self._fragment(fu & 0x80, fu & 0x40, header, payload[3:], timestamp)
        else:
            raise RtpError('H.265 RTP packetization type %d not supported.' % nal_type)


def depacketizer(codec):
    if codec == 'h264':
        return H264Depacketizer()
    if codec in ('hevc', 'h265'):
        return H265Depacketizer()
    raise RtpError('No depacketizer for this codec.')


# --------------------------------------------------------------------------- audio

ADTS_RATES = (96000, 88200, 64000, 48000, 44100, 32000, 24000, 22050, 16000, 12000, 11025, 8000, 7350)


def adts_header(length, *, sample_rate, channels, profile=2):
    """7-byte ADTS header (no CRC) for one raw AAC access unit of ``length`` bytes."""
    if sample_rate not in ADTS_RATES or not 1 <= channels <= 7 or not 1 <= profile <= 4:
        raise RtpError('ADTS parameters not supported.')
    total = length + 7
    if total > 0x1FFF:
        raise RtpError('AAC access unit too long for ADTS.')
    index = ADTS_RATES.index(sample_rate)
    return bytes((0xFF, 0xF1, (profile - 1) << 6 | index << 2 | channels >> 2, (channels & 3) << 6 | total >> 11,
                  (total >> 3) & 0xFF, (total & 7) << 5 | 0x1F, 0xFC))


class Rfc3640AacDepacketizer:
    """mpeg4-generic mode=AAC-hbr: sizeLength=13, indexLength=3, indexDeltaLength=3.
    Only complete access units; a fragmented AU (size beyond the packet) fails closed."""

    def __init__(self, *, sample_rate, channels, size_length=13, index_length=3):
        if (size_length, index_length) != (13, 3):
            raise RtpError('Only AAC-hbr (13/3) AU headers are supported.')
        if sample_rate not in ADTS_RATES or not 1 <= channels <= 7:
            raise RtpError('AAC parameters not supported.')
        self.sample_rate = sample_rate; self.channels = channels; self.tracker = SequenceTracker()

    def feed(self, packet):
        """RtpPacket -> list of (rtp_timestamp, raw AU); timestamps advance 1024 per AU."""
        if self.tracker.update(packet.sequence) in ('duplicate', 'late'):
            return []
        payload = packet.payload
        if len(payload) < 2:
            raise RtpError('AAC payload truncated.')
        bits, = struct.unpack_from('!H', payload)
        if bits == 0 or bits % 16:
            raise RtpError('AU-headers-length not a multiple of 16 bits.')
        count = bits // 16; pos = 2 + 2 * count
        if pos > len(payload):
            raise RtpError('AU headers truncated.')
        units = []
        for n in range(count):
            word, = struct.unpack_from('!H', payload, 2 + 2 * n)
            size, index = word >> 3, word & 7
            if index != 0:
                raise RtpError('Interleaved AAC (AU index) not supported.')
            if size == 0 or pos + size > len(payload):
                raise RtpError('AAC access unit size invalid or fragmented.')
            units.append(((packet.timestamp + 1024 * n) & 0xFFFFFFFF, payload[pos:pos + size])); pos += size
        if pos != len(payload):
            raise RtpError('Trailing bytes after the AAC access units.')
        return units

    def adts(self, unit):
        return adts_header(len(unit), sample_rate=self.sample_rate, channels=self.channels) + unit


G711_PAYLOAD_TYPES = {0: 'g711u', 8: 'g711a'}


# --------------------------------------------------------------------------- PS over RTP

class PsOverRtp:
    """RTP payloads carrying MPEG-PS bytes (concatenated in sequence order)."""

    def __init__(self, *, max_buffer=remux.MAX_BUFFER):
        self.max_buffer = max_buffer; self.tracker = SequenceTracker(); self.resyncs = 0
        self.parser = remux.PsParser(sync='pack', max_buffer=max_buffer)

    def feed(self, packet):
        status = self.tracker.update(packet.sequence)
        if status in ('duplicate', 'late'):
            return []
        if status == 'gap':
            # Bytes are missing inside the program stream: restart at the next pack header.
            self.parser = remux.PsParser(sync='pack', max_buffer=self.max_buffer); self.resyncs += 1
        return self.parser.feed(packet.payload)


# --------------------------------------------------------------------------- IDMX

def _codec_of_nal(nal):
    """'hevc' for a layer-0/tid-1 VPS/SPS/PPS/IRAP header, 'h264' for an SPS/PPS/IDR/SEI/AUD
    header; anything else is not guessed."""
    if len(nal) >= 2 and nal[0] & 0x81 == 0 and nal[1] == 0x01 and (nal[0] >> 1) & 0x3F in (19, 20, 21, 32, 33, 34):
        return 'hevc'
    if nal and not nal[0] & 0x80 and nal[0] & 0x1F in (5, 6, 7, 8, 9):
        return 'h264'
    raise RtpError('IDMX codec not determinable from the first NAL; pass codec=.')


def idmx_access_units(data, *, codec=None):
    """Length-prefixed IDMX/RTP records -> (codec, [AccessUnit]). The whole input must be
    complete records; the codec is taken from the first NAL unless given."""
    records, consumed = stream_header.iter_idmx_records(data)
    if consumed != len(data):
        raise RtpError('IDMX input ends with a partial record.')
    packets = [parse_rtp(r.rtp) for r in records]
    if not packets:
        return codec, []
    codec = codec or _codec_of_nal(packets[0].payload)
    unpack = depacketizer(codec); units = []
    for packet in packets:
        units += unpack.feed(packet)
    return codec, units + unpack.flush()


# --------------------------------------------------------------------------- RTP -> PS

class RtpToPs:
    """Access units (and G.711 payloads) -> MPEG-PS bytes, PTS = RTP timestamp (90 kHz video,
    audio rescaled to 90 kHz from ``audio_rate``) modulo 2**33."""

    def __init__(self, video_codec='h264', audio_codec=None, *, audio_rate=8000):
        streams = {0xE0: remux.STREAM_TYPE_OF['hevc' if video_codec in ('hevc', 'h265') else 'h264']}
        if audio_codec is not None:
            streams[0xC0] = remux.STREAM_TYPE_OF[audio_codec]
        self.muxer = remux.PsMuxer(streams); self.audio_rate = audio_rate; self.audio = audio_codec is not None
        self._clock = {}

    def _extend(self, key, timestamp):
        """32-bit RTP timestamp -> monotonic extended value (forward wrap only)."""
        last = self._clock.get(key)
        if last is None:
            value = timestamp
        else:
            delta = (timestamp - last) & 0xFFFFFFFF
            value = last + delta if delta < 0x80000000 else last - ((last - timestamp) & 0xFFFFFFFF)
        self._clock[key] = value
        return value

    def video(self, unit):
        pts = self._extend('video', unit.timestamp) % remux.PTS_WRAP
        return self.muxer.frame(0xE0, unit.annexb(), pts=pts, key=unit.key())

    def audio_frame(self, timestamp, payload):
        if not self.audio:
            raise RtpError('No audio stream in this map.')
        pts = (self._extend('audio', timestamp) * remux.PTS_CLOCK // self.audio_rate) % remux.PTS_WRAP
        return self.muxer.frame(0xC0, payload, pts=pts)
