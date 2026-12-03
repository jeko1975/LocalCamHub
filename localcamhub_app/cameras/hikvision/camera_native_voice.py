# Copyright (c) 2026 LocalCamHub contributors
# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Private audio GET and send-only forwarding candidate, disabled by default.

GET was observed on the first owner camera. Start/data/close were compared with
the SDK against a completely synthetic loopback device, not actual speakers.
Receive/callback, AAC and physical voice operation remain unimplemented/unverified.
No production controller, browser or worker selects this module.
"""
import math
import struct
import time
from localcamhub_app.cameras.hikvision.camera_native_audio import encode_frame

GET_COMPRESSION = 0x110044
START_FORWARDING = 0x111030
VOICE_DATA_BYTES = 160
CODECS = {0: 'g7221', 1: 'mulaw', 2: 'alaw', 5: 'mp2l2', 6: 'g726',
          7: 'aac', 8: 'pcm', 9: 'g7221c', 10: 'g723', 11: 'g729',
          12: 'aac_lc', 13: 'aac_ld', 14: 'opus', 15: 'mp3', 16: 'adpcm'}
SAMPLE_RATES = {1: 16000, 2: 32000, 3: 48000, 4: 44100, 5: 8000}


class VoiceError(RuntimeError):
    """Unavailable/unverified voice operation; messages contain no raw replies."""


def _channel(channel):
    if type(channel) is not int or not 1 <= channel <= 64:
        raise VoiceError('Voice channel outside the candidate range.')
    return channel - 1


def compression_request(channel=1):
    return struct.pack('!I', _channel(channel)) + b'\1' + b'\0' * 31


def parse_compression(raw):
    if not isinstance(raw, (bytes, bytearray)) or len(raw) != 8:
        raise VoiceError('Unverified audio compression response.')
    codec, rate, bitrate = raw[:3]
    return {'codec_code': codec, 'codec': CODECS.get(codec, 'unknown'),
            'sample_rate_code': rate, 'sample_rate_hz': SAMPLE_RATES.get(rate),
            'bitrate_code': bitrate, 'support_flags': raw[7],
            'candidate_send_supported': codec in (1, 2) and rate == 5}


def current_compression(device, channel=1):
    """Read explicitly; never return a fabricated default on failed GET."""
    tail = compression_request(channel)
    with device.wire() as wire:
        wire.send(device.command(GET_COMPRESSION, tail))
        _, status, returned, raw = wire.frame()
    if status != 1 or returned != 0:
        raise VoiceError('Camera audio compression read was not confirmed.')
    return parse_compression(raw)


class Forwarder:
    """Single-owner send-only candidate with explicit private actuation gate.

    Requires verified G.711 8 kHz. The owner must separately authorize a future
    physical speaker test; the production controller never passes this gate.
    Deadlines are enforced on operations, not by an automatic timer: the caller
    must close the context even when idle. No resend or fallback after uncertainty.
    Input pacing and audio reception are outside this candidate. Close releases the socket;
    SDK stop produced resets in the loopback test, not a certified EOF contract.
    """
    def __init__(self, device, channel=1, *, _allow_transmit=False, max_seconds=30):
        _channel(channel)
        if type(_allow_transmit) is not bool:
            raise VoiceError('Voice actuation gate must be boolean.')
        if type(max_seconds) not in (int, float) or not math.isfinite(max_seconds) or not 0 < max_seconds <= 60:
            raise VoiceError('Voice session duration must be bounded to 60 seconds.')
        self.device = device
        self.channel = channel
        self._allow_transmit = _allow_transmit
        self._max_seconds = max_seconds
        self._context = None
        self._wire = None
        self._deadline = None
        self._state = 'new'
        self._law = None

    @property
    def state(self):
        return self._state

    def start(self):
        if not self._allow_transmit:
            raise VoiceError('Experimental voice transmission is disabled.')
        if self._state != 'new':
            raise VoiceError('Voice session cannot be started again.')
        try:
            configuration = current_compression(self.device, self.channel)
            if not configuration['candidate_send_supported']:
                raise VoiceError('Current audio codec/rate is not supported by the voice candidate.')
            self._law = configuration['codec']
            self._deadline = time.monotonic() + self._max_seconds
            # Wire.last advances on reads, not successful sends. Its default
            # eight-second idle limit would kill a healthy send-only stream.
            # The absolute operation deadline remains the stricter limit.
            self._context = self.device.wire(idle=self._max_seconds)
            self._wire = self._context.__enter__()
            self._wire.deadline = min(self._wire.deadline, self._deadline)
            self._wire.send(self.device.command(START_FORWARDING, struct.pack('!I', _channel(self.channel))))
            checksum, status, returned, raw = self._wire.frame()
            if checksum != 1 or status != 1 or returned != 0 or raw:
                raise VoiceError('Voice start was not confirmed with the verified acknowledgement shape.')
            self._state = 'active'
            return self
        except Exception:
            self._abort()
            raise

    def _abort(self):
        try:
            self.close()
        except Exception:
            pass

    def send_encoded(self, data):
        if self._state != 'active':
            raise VoiceError('Voice session is not active.')
        if not isinstance(data, (bytes, bytearray)) or len(data) != VOICE_DATA_BYTES:
            raise VoiceError('A G.711 voice packet requires 160 bytes.')
        if time.monotonic() >= self._deadline:
            self._abort()
            raise VoiceError('Voice session deadline exceeded.')
        try:
            self._wire.send(struct.pack('!I', 1) + bytes(data))
        except Exception:
            self._abort()
            raise

    def send_pcm_frame(self, pcm):
        """Split a 320-sample x64 codec frame into two 160-byte voice packets."""
        if self._state != 'active':
            raise VoiceError('Voice session is not active.')
        encoded = encode_frame(pcm, self._law)
        self.send_encoded(encoded[:VOICE_DATA_BYTES])
        self.send_encoded(encoded[VOICE_DATA_BYTES:])

    def close(self):
        context, self._context = self._context, None
        self._wire = None
        self._state = 'closed'
        if context is not None:
            context.__exit__(None, None, None)

    def __enter__(self):
        return self.start()

    def __exit__(self, exc_type, exc, traceback):
        if exc_type is None:
            self.close()
        else:
            self._abort()
