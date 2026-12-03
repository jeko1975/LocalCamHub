# Copyright (c) 2026 LocalCamHub contributors
# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Private AAC-LC/ADTS framing candidate; no socket, device or audio I/O.

Only MPEG-4 ADTS with LC header, 16 kHz, mono, no CRC and one raw block is
supported. Payload SBR/PS extensions are not inspected or certified by framing.
Sending uses length+ADTS; receiving uses total-length+kind+ADTS. The different
directions were compared against HCNetSDK using a wholly synthetic device.
This module does not enable AAC on any production controller or voice session.
"""
import struct

MAX_FRAME_BYTES = 8191
MAX_CHUNK_BYTES = 65536
SAMPLES_PER_FRAME = 1024


class AACError(ValueError):
    """Invalid or unsupported AAC input; never includes raw audio bytes."""


def _bytes(value, limit=MAX_CHUNK_BYTES):
    if not isinstance(value, (bytes, bytearray, memoryview)):
        raise AACError('AAC input must be bytes.')
    try:
        if isinstance(value, memoryview):
            if not value.c_contiguous or value.ndim != 1 or value.itemsize != 1:
                raise AACError('AAC input requires a contiguous byte buffer.')
            size = value.nbytes
        else:
            size = len(value)
    except ValueError:
        raise AACError('AAC input buffer is unavailable.') from None
    if size > limit:
        raise AACError('AAC input exceeds the supported bound.')
    return bytes(value)


def _header_size(header):
    if len(header) < 7:
        raise AACError('Incomplete ADTS header.')
    # Sync, MPEG-4, layer zero, protection_absent. Other variants need their
    # own validation; do not quietly skip CRC bytes or change sampling rates.
    if header[0] != 255 or header[1] != 0xF1:
        raise AACError('Unsupported ADTS sync/version/layer/CRC format.')
    object_type = (header[2] >> 6) + 1
    sample_index = (header[2] >> 2) & 15
    channels = ((header[2] & 1) << 2) | (header[3] >> 6)
    if object_type != 2 or sample_index != 8 or channels != 1:
        raise AACError('AAC candidate requires an LC ADTS header, 16 kHz, mono.')
    if header[6] & 3:
        raise AACError('Multiple ADTS raw blocks are not supported.')
    size = ((header[3] & 3) << 11) | (header[4] << 3) | (header[5] >> 5)
    if not 8 <= size <= MAX_FRAME_BYTES:
        raise AACError('Invalid ADTS frame size.')
    return size


def frame_info(frame):
    """Validate one complete supported ADTS frame and return scalar metadata."""
    raw = _bytes(frame, MAX_FRAME_BYTES)
    size = _header_size(raw)
    if size != len(raw):
        raise AACError('ADTS frame size does not match its header.')
    return {'codec': 'aac', 'adts_object_type': 2, 'payload_profile_verified': False,
            'sample_rate_hz': 16000, 'channels': 1,
            'samples': SAMPLES_PER_FRAME, 'encoded_bytes': size,
            'crc_present': False, 'raw_blocks': 1}


def split_adts(data):
    """Split a bounded complete ADTS sequence; reject tags, junk and truncation."""
    raw = _bytes(data)
    if not raw:
        raise AACError('AAC clip is empty.')
    frames = []
    offset = 0
    while offset < len(raw):
        size = _header_size(raw[offset:offset + 7])
        if offset + size > len(raw):
            raise AACError('Incomplete final ADTS frame.')
        frame = raw[offset:offset + size]
        frame_info(frame)
        frames.append(frame)
        offset += size
    return tuple(frames)


def send_packet(frame):
    """SDK send direction: uint32 network-order ADTS length, then ADTS bytes."""
    raw = _bytes(frame, MAX_FRAME_BYTES)
    frame_info(raw)
    return struct.pack('!I', len(raw)) + raw


class ReceiveFrames:
    """Incremental SDK receive-block parser, independent of TCP segmentation.

    Accepted block: total bytes including eight-byte header, kind one, one ADTS
    frame. Unknown kinds or corrupt blocks close the parser; no silent resync or
    padding. Caller owns cancellation, transport, deadlines and callback dispatch.
    """
    def __init__(self):
        self._buffer = bytearray()
        self._closed = False

    @property
    def pending_bytes(self):
        return len(self._buffer)

    @property
    def closed(self):
        return self._closed

    def feed(self, data):
        if self._closed:
            raise AACError('AAC receive parser is closed.')
        chunk = _bytes(data)
        combined = bytes(self._buffer) + chunk
        offset = 0
        frames = []
        try:
            while len(combined) - offset >= 8:
                size, kind = struct.unpack_from('!2I', combined, offset)
                if kind != 1 or not 16 <= size <= MAX_FRAME_BYTES + 8:
                    raise AACError('Unsupported AAC receive block header.')
                if len(combined) - offset < size:
                    break
                frame = combined[offset + 8:offset + size]
                frame_info(frame)
                frames.append(frame)
                offset += size
        except AACError:
            self.close()
            raise
        self._buffer[:] = combined[offset:]
        return frames

    def finish(self):
        if self._closed:
            raise AACError('AAC receive parser is closed.')
        pending = bool(self._buffer)
        self.close()
        if pending:
            raise AACError('Incomplete final AAC receive block.')

    def close(self):
        self._buffer.clear()
        self._closed = True
