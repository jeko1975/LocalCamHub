# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Client-side processing of a received Hikvision stream, without PlayCtrl or the SDK.

* ``PsDemuxer``: bounded incremental MPEG-2 Program Stream (ISO/IEC 13818-1)
  demultiplexer producing PES-level elementary-stream packets. Used by
  ``camera_native_preview.RealPlay.set_es_callback`` (SetESRealPlayCallBack analog).
  Packets are PES granularity with PTS/DTS and the stream type from the program
  stream map when one was seen; unlike the SDK's NET_DVR_PACKET_INFO_EX there is no
  frame aggregation, width/height or frame-type field.
* ``capture_frame``: decode one frame of a received stream with the server's local
  FFmpeg (the same ffmpeg.exe used by camera_feeds/stream_recordings) and return a
  JPEG or BMP in memory: the analog of CapturePicture / CapturePicture_V50 /
  CapturePictureBlock(_New) (live) and CapturePlaybackPictureBlock(_New) (playback
  stream bytes). The SDK snapshots the frame PlayCtrl is displaying; here the last
  (default) or first decodable frame of the supplied bytes is taken.

No device, network or file is touched. Inputs, outputs and FFmpeg time are bounded.
"""
from dataclasses import dataclass
from io import BytesIO
from pathlib import Path
import struct
import subprocess

MAX_BUFFER = 4 * 1024 ** 2
MAX_STREAM_BYTES = 64 * 1024 ** 2
MAX_FRAME_BYTES = 64 * 1024 ** 2
MAX_FRAMES = 100000
IMKH_SIZE = 40
# Program stream map stream_type values (ISO/IEC 13818-1 table 2-34 and common private use).
STREAM_TYPE_NAMES = {0x1B: 'h264', 0x24: 'hevc', 0x0F: 'aac', 0x90: 'g711a', 0x91: 'g711u', 0x92: 'g722', 0x93: 'g726',
                     0x02: 'mpeg2', 0x10: 'mpeg4', 0x03: 'mp1a', 0x04: 'mp2a'}


class PsError(ValueError):
    """The bytes do not match the bounded MPEG-PS subset: fail closed."""


class FrameError(ValueError):
    """No frame could be produced from the supplied stream."""


@dataclass(frozen=True)
class EsPacket:
    stream_id: int
    kind: str            # 'video', 'audio' or 'private'
    stream_type: object  # PSM stream_type number, or None when no map was seen
    pts: object          # 90 kHz ticks or None
    dts: object
    payload: bytes


def _timestamp(data, offset):
    b = data[offset:offset + 5]
    if len(b) < 5 or not b[0] & 1 or not b[2] & 1 or not b[4] & 1:
        raise PsError('PES timestamp marker bits invalid.')
    return ((b[0] >> 1) & 7) << 30 | b[1] << 22 | (b[2] >> 1) << 15 | b[3] << 7 | b[4] >> 1


def _kind(stream_id):
    if 0xE0 <= stream_id <= 0xEF:
        return 'video'
    if 0xC0 <= stream_id <= 0xDF:
        return 'audio'
    return 'private'


class PsDemuxer:
    """Feed arbitrary chunks; get complete PES packets. Starts at the first pack header."""

    def __init__(self, max_buffer=MAX_BUFFER):
        self.buffer = bytearray(); self.synced = False; self.max_buffer = max_buffer; self.stream_types = {}

    def _psm(self, packet):
        if len(packet) < 16:
            raise PsError('Program stream map too short.')
        info_length = struct.unpack_from('!H', packet, 8)[0]
        offset = 10 + info_length
        if offset + 2 > len(packet):
            raise PsError('Program stream map truncated.')
        es_length = struct.unpack_from('!H', packet, offset)[0]; offset += 2
        end = offset + es_length
        if end + 4 > len(packet):
            raise PsError('Program stream map truncated.')
        types = {}
        while offset < end:
            if offset + 4 > end:
                raise PsError('Program stream map entry truncated.')
            kind, es_id, length = packet[offset], packet[offset + 1], struct.unpack_from('!H', packet, offset + 2)[0]
            types[es_id] = kind; offset += 4 + length
        if offset != end:
            raise PsError('Program stream map entry overruns.')
        self.stream_types = types

    def feed(self, data):
        self.buffer += data
        if not self.synced:
            start = self.buffer.find(b'\0\0\1\xba')
            if start < 0:
                del self.buffer[:max(0, len(self.buffer) - 3)]
                return []
            del self.buffer[:start]; self.synced = True
        out = []; buf = self.buffer; pos = 0
        while len(buf) - pos >= 4:
            if buf[pos:pos + 3] != b'\0\0\1':
                raise PsError('Program stream lost start-code alignment.')
            code = buf[pos + 3]
            if code == 0xBA:
                if len(buf) - pos < 14:
                    break
                if buf[pos + 4] & 0xC0 != 0x40:
                    raise PsError('Only MPEG-2 pack headers are accepted.')
                total = 14 + (buf[pos + 13] & 7)
            elif code == 0xB9:
                total = 4
            elif code >= 0xBB:
                if len(buf) - pos < 6:
                    break
                total = 6 + struct.unpack_from('!H', buf, pos + 4)[0]
                if total == 6 and code >= 0xC0:
                    raise PsError('Unbounded PES packet in a program stream.')
            else:
                raise PsError('Unexpected start code in a program stream.')
            if len(buf) - pos < total:
                break
            packet = bytes(buf[pos:pos + total]); pos += total
            if code == 0xBC:
                self._psm(packet)
            elif code == 0xBD or 0xC0 <= code <= 0xEF:
                out.append(self._pes(code, packet))
        del buf[:pos]
        if len(buf) > self.max_buffer:
            raise PsError('Program stream packet over the buffer limit.')
        return out

    def _pes(self, code, packet):
        if len(packet) < 9 or packet[6] & 0xC0 != 0x80:
            raise PsError('Only MPEG-2 PES headers are accepted.')
        flags = packet[7] >> 6; header_length = packet[8]; start = 9 + header_length
        if start > len(packet) or flags == 1:
            raise PsError('PES header invalid.')
        pts = _timestamp(packet, 9) if flags & 2 else None
        dts = _timestamp(packet, 14) if flags == 3 else None
        if (flags == 2 and header_length < 5) or (flags == 3 and header_length < 10):
            raise PsError('PES header too short for its timestamps.')
        return EsPacket(code, _kind(code), self.stream_types.get(code), pts, dts, packet[start:])


def strip_imkh(stream):
    """Drop the 40-byte IMKH header that precedes Hikvision streams and saved files."""
    return stream[IMKH_SIZE:] if stream[:4] == b'IMKH' else stream


def _executable(ffmpeg):
    path = Path(ffmpeg) if ffmpeg else None
    if path is None or not path.is_absolute() or not path.is_file():
        raise FrameError('A local absolute FFmpeg executable is required.')
    return path


def _ffmpeg(run, executable, arguments, stream, timeout):
    command = [str(executable), '-nostdin', '-hide_banner', '-loglevel', 'error', '-f', 'mpeg', '-i', 'pipe:0',
               '-map', '0:v:0', '-an', '-sn', '-dn', '-fps_mode', 'passthrough', *arguments]
    try:
        result = run(command, input=stream, capture_output=True, timeout=timeout,
                     creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
    except (OSError, subprocess.SubprocessError):
        raise FrameError('FFmpeg did not decode the stream.') from None
    if result.returncode or len(result.stdout) > MAX_FRAME_BYTES:
        raise FrameError('FFmpeg did not decode the stream.')
    return result.stdout


def _image(data, fmt):
    from PIL import Image, UnidentifiedImageError
    if fmt == 'jpeg':
        from localcamhub_app.cameras import camera_snapshot
        from localcamhub_app.cameras.sd_recordings import RecordingError
        try:
            return camera_snapshot.jpeg(data)
        except RecordingError:
            raise FrameError('FFmpeg produced no valid JPEG.') from None
    if len(data) < 26 or data[:2] != b'BM' or struct.unpack_from('<I', data, 2)[0] != len(data):
        raise FrameError('FFmpeg produced no valid BMP.')
    try:
        with Image.open(BytesIO(data)) as image:
            if image.format != 'BMP':
                raise ValueError()
            image.load()
    except (OSError, ValueError, UnidentifiedImageError):
        raise FrameError('FFmpeg produced no valid BMP.') from None
    return data


def capture_frame(ffmpeg, stream, *, fmt='jpeg', position='last', timeout_seconds=20, _run=subprocess.run):
    """One decoded frame of an MPEG-PS stream (IMKH header optional) as JPEG or BMP bytes."""
    if fmt not in ('jpeg', 'bmp') or position not in ('first', 'last'):
        raise FrameError('Unsupported frame format or position.')
    if type(stream) not in (bytes, bytearray) or not stream or len(stream) > MAX_STREAM_BYTES:
        raise FrameError('Stream bytes missing or over the limit.')
    if type(timeout_seconds) not in (int, float) or not 1 <= timeout_seconds <= 120:
        raise FrameError('Invalid FFmpeg time limit.')
    executable = _executable(ffmpeg); data = strip_imkh(bytes(stream))
    select = []
    if position == 'last':
        rows = _ffmpeg(_run, executable, ['-f', 'framecrc', 'pipe:1'], data, timeout_seconds)
        try:
            frames = sum(1 for line in rows.decode('ascii').splitlines() if line and not line.startswith('#'))
        except UnicodeError:
            raise FrameError('Unexpected FFmpeg frame listing.') from None
        if not 1 <= frames <= MAX_FRAMES:
            raise FrameError('No decodable frame in the stream.')
        select = ['-vf', 'select=eq(n\\,%d)' % (frames - 1)]
    codec = ['-c:v', 'mjpeg', '-q:v', '2'] if fmt == 'jpeg' else ['-c:v', 'bmp']
    output = _ffmpeg(_run, executable, [*select, '-frames:v', '1', *codec, '-f', 'image2pipe', 'pipe:1'], data, timeout_seconds)
    return _image(output, fmt)


def capture_preview_frame(handle, ffmpeg, *, fmt='jpeg', timeout_seconds=20, _run=subprocess.run):
    """CapturePicture analog on a live camera_native_preview.RealPlay: last frame of the retained bytes."""
    return capture_frame(ffmpeg, handle.retained(), fmt=fmt, position='last', timeout_seconds=timeout_seconds, _run=_run)
