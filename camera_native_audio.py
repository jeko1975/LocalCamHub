# Copyright (c) 2026 LocalCamHub contributors
# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Private G.711 codec candidate. No camera transport or audio device access.

PCM is signed little-endian 16-bit mono. The frame sizes match the measured
HCNetSDK Windows x64 reference, not its different 32-bit interface. Sample rate
must be negotiated separately; these functions neither resample nor play audio.
Two-way audio start/send/receive/stop protocols are not implemented here.
"""
import struct

FRAME_SAMPLES = 320
PCM_FRAME_BYTES = FRAME_SAMPLES * 2
G711_FRAME_BYTES = FRAME_SAMPLES
MAX_CHUNK_BYTES = 65536


class AudioCodecError(ValueError):
    """Invalid, incomplete or unsupported input; no raw audio in the message."""


def _law(law):
    if type(law) is not str or law not in ('mulaw', 'alaw'):
        raise AudioCodecError('Unsupported G.711 law.')
    return law


def _data(data):
    if not isinstance(data, (bytes, bytearray, memoryview)):
        raise AudioCodecError('Audio input must be bytes.')
    if isinstance(data, memoryview):
        if not data.c_contiguous or data.ndim != 1 or data.itemsize != 1:
            raise AudioCodecError('Audio input must be a contiguous byte buffer.')
        size = data.nbytes
    else:
        size = len(data)
    if size > MAX_CHUNK_BYTES:
        raise AudioCodecError('Audio chunk exceeds the supported bound.')
    return bytes(data)


def _encode_mulaw(sample):
    sign = 0x80 if sample < 0 else 0
    # The x64 reference uses one's-complement magnitude for negative samples;
    # abs(sample) would disagree at 127 quantization boundaries.
    magnitude = min(-sample - 1 if sample < 0 else sample, 32635) + 132
    exponent = max(0, magnitude.bit_length() - 8)
    mantissa = (magnitude >> (exponent + 3)) & 15
    return ~(sign | (exponent << 4) | mantissa) & 255


def _encode_alaw(sample):
    magnitude = sample >> 3
    mask = 0xD5
    if magnitude < 0:
        magnitude = -magnitude - 1
        mask = 0x55
    segment = max(0, magnitude.bit_length() - 5)
    if segment >= 8:
        return 0x7F ^ mask
    shift = 1 if segment < 2 else segment
    return ((segment << 4) | ((magnitude >> shift) & 15)) ^ mask


def _decode_mulaw(code):
    value = (~code) & 255
    magnitude = (((value & 15) << 3) + 132) << ((value >> 4) & 7)
    return 132 - magnitude if value & 128 else magnitude - 132


def _decode_alaw(code):
    value = code ^ 0x55
    segment = (value >> 4) & 7
    magnitude = ((value & 15) << 4) + 8
    if segment:
        magnitude += 256
    if segment > 1:
        magnitude <<= segment - 1
    return magnitude if value & 128 else -magnitude


def encode_pcm16(pcm, law='mulaw'):
    """Encode bounded complete samples; reject odd byte counts without padding."""
    _law(law)
    data = _data(pcm)
    if len(data) % 2:
        raise AudioCodecError('Incomplete PCM16 sample.')
    encode = _encode_mulaw if law == 'mulaw' else _encode_alaw
    return bytes(encode(sample[0]) for sample in struct.iter_unpack('<h', data))


def decode_pcm16(encoded, law='mulaw'):
    """Decode bounded G.711 bytes to signed little-endian PCM16 samples."""
    _law(law)
    data = _data(encoded)
    decode = _decode_mulaw if law == 'mulaw' else _decode_alaw
    return b''.join(struct.pack('<h', decode(code)) for code in data)


def encode_frame(pcm, law='mulaw'):
    """Encode exactly the reference x64 640-byte input frame."""
    _law(law)
    data = _data(pcm)
    if len(data) != PCM_FRAME_BYTES:
        raise AudioCodecError('A PCM frame requires 640 bytes.')
    return encode_pcm16(data, law)


def decode_frame(encoded, law='mulaw'):
    """Decode exactly one reference x64 320-byte G.711 frame."""
    _law(law)
    data = _data(encoded)
    if len(data) != G711_FRAME_BYTES:
        raise AudioCodecError('A G.711 frame requires 320 bytes.')
    return decode_pcm16(data, law)


class G711Frames:
    """Bounded incremental codec framing, separate from any camera session.

    Feed fragments of PCM16 (encoding) or G.711 (decoding). No implicit padding,
    resampling, media I/O, retry, background thread or camera command is used.
    Instances belong to one caller/thread. Close discards an explicit abort;
    finish rejects a truncated last frame, clears its buffer and closes.
    """
    def __init__(self, law='mulaw', *, decode=False):
        self.law = _law(law)
        if type(decode) is not bool:
            raise AudioCodecError('Codec direction must be boolean.')
        self.decode = decode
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
            raise AudioCodecError('Audio codec stream is closed.')
        chunk = _data(data)
        size = G711_FRAME_BYTES if self.decode else PCM_FRAME_BYTES
        function = decode_frame if self.decode else encode_frame
        combined = bytes(self._buffer) + chunk
        complete = len(combined) // size * size
        frames = [function(combined[offset:offset + size], self.law)
                  for offset in range(0, complete, size)]
        self._buffer[:] = combined[complete:]
        return frames

    def finish(self):
        if self._closed:
            raise AudioCodecError('Audio codec stream is closed.')
        pending = bool(self._buffer)
        self.close()
        if pending:
            raise AudioCodecError('Incomplete final audio frame.')

    def close(self):
        self._buffer.clear()
        self._closed = True

    def __enter__(self):
        if self._closed:
            raise AudioCodecError('Audio codec stream is closed.')
        return self

    def __exit__(self, exc_type, exc, traceback):
        if exc_type is None:
            self.finish()
        else:
            self.close()
