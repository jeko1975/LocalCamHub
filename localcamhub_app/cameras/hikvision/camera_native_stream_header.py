# SPDX-License-Identifier: Apache-2.0
# Copyright pyEzvizApi contributors; changes by LocalCamHub contributors, 2026-11-27.
"""40-byte IMKH media header and length-prefixed IDMX/RTP record framing (no SDK, no device).

Derived from pyEzvizApi (https://github.com/RenierM26/pyEzvizApi), Apache License 2.0
(attribution and changes: third_party/pyezvizapi/NOTICE, licence: third_party/pyezvizapi/LICENSE):

* ``parse_imkh``: the IMKH v1.1 field layout and codec-code tables of
  ``pyezvizapi/streaming/media/header.py`` @ 57be4a4fd27bbd50237cf7ceeecd2d9c2f34f772
  (upstream attributes them to the public ST_MEDIA_INFO/PlayM4 layout). Changes: plain
  dataclass, our error type, the raw reserved tail kept for diagnostics, no XML/base64
  helper.
* ``IDMX_SENTINEL`` / ``iter_idmx_records``: the little-endian u32 length prefix, the
  ``55 66 77 88`` SSRC sentinel and the optional ``0x0D`` one-byte shim of
  ``pyezvizapi/streaming/local/packets.py`` and ``payloads.py`` @ the same commit, and of
  the synthetic golden fixture ``tests/fixtures/stream/x80_idmx_hevc.hex`` (PR #287).
  Changes: a strict sequential reader that fails closed (upstream also resynchronizes by
  scanning for the sentinel; that heuristic is NOT ported).

Neither form has been observed on the owner's cameras: the port-8000 preview and the
microSD transfer of C6N/H8c/C90 are handled as IMKH + MPEG-PS by LocalCamHub, and the
SDK bench never produced IDMX. Unknown versions and shapes fail closed.
"""
from dataclasses import dataclass
import struct

IMKH_MAGIC = b'IMKH'
IMKH_SIZE = 40
IMKH_VERSION = 0x101

VIDEO_CODECS = {1: 'h264', 0x100: 'h264', 2: 'mpeg2video', 3: 'mpeg4video', 4: 'mjpeg', 5: 'hevc', 6: 'svac'}
AUDIO_CODECS = {0x2000: 'mp2', 0x2001: 'aac', 0x2002: 'aac-ld', 0x3002: 'opus', 0x7000: 'pcm', 0x7001: 'pcm',
                0x7110: 'pcm_mulaw', 0x7111: 'pcm_alaw', 0x7221: 'g722'}

IDMX_SENTINEL = b'\x55\x66\x77\x88'
IDMX_SHIM = 0x0D
MAX_IDMX_RECORD = 2 * 1024 ** 2


class StreamHeaderError(ValueError):
    """The bytes are not one of the evidenced header/record shapes: fail closed."""


@dataclass(frozen=True)
class MediaHeader:
    version: int
    system_format: int
    video_codec_code: int
    audio_codec_code: int
    video_codec: object        # name or None when the code is not in the table
    audio_codec: object
    audio_channels: object     # None when 0
    audio_bits_per_sample: object
    audio_sample_rate: object
    audio_bitrate: object
    reserved: bytes            # bytes 24:40, not interpreted


def parse_imkh(data):
    """Parse exactly 40 bytes ``IMKH`` + version 0x101 (LE); anything else fails closed."""
    if type(data) not in (bytes, bytearray) or len(data) != IMKH_SIZE or data[:4] != IMKH_MAGIC:
        raise StreamHeaderError('Not a 40-byte IMKH header.')
    version, = struct.unpack_from('<I', data, 4)
    if version != IMKH_VERSION:
        raise StreamHeaderError('IMKH header version not supported.')
    system, video, audio, channels, bits, rate, bitrate = struct.unpack_from('<HHHBBII', data, 8)
    return MediaHeader(version, system, video, audio, VIDEO_CODECS.get(video), AUDIO_CODECS.get(audio),
                       channels or None, bits or None, rate or None, bitrate or None, bytes(data[24:IMKH_SIZE]))


def build_imkh(system_format=2, video=0x100, audio=0x7111, channels=1, bits=16, rate=8000, bitrate=64000):
    """Synthetic IMKH v1.1 header for fixtures (inverse of ``parse_imkh``)."""
    return IMKH_MAGIC + struct.pack('<IHHHBBII', IMKH_VERSION, system_format, video, audio, channels, bits, rate, bitrate) + bytes(16)


@dataclass(frozen=True)
class IdmxRecord:
    offset: int        # of the length prefix in the input
    shimmed: bool      # True when the record starts with the 0x0D shim byte
    rtp: bytes         # the RTP packet (shim removed)


def iter_idmx_records(data, *, max_record=MAX_IDMX_RECORD):
    """Strict reader of ``<u32 LE length><record>`` runs whose record is RTP (V=2) with
    the IDMX SSRC sentinel, optionally after the 0x0D shim. Returns (records, consumed):
    a trailing partial record is left unconsumed; any other shape raises."""
    records = []; pos = 0; view = bytes(data)
    while len(view) - pos >= 4:
        length, = struct.unpack_from('<I', view, pos)
        if not 12 <= length <= max_record:
            raise StreamHeaderError('IDMX record length out of range.')
        if len(view) - pos - 4 < length:
            break
        record = view[pos + 4:pos + 4 + length]
        shimmed = record[0] == IDMX_SHIM
        rtp = record[1:] if shimmed else record
        if len(rtp) < 12 or rtp[0] >> 6 != 2 or rtp[8:12] != IDMX_SENTINEL:
            raise StreamHeaderError('IDMX record is not sentinel-tagged RTP.')
        records.append(IdmxRecord(pos, shimmed, rtp)); pos += 4 + length
    return records, pos
