# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Private two-way voice talk lifecycle (callback mode), disabled by default.

Wire forms measured from HCNetSDK V6.1.9.4 x64 against a loopback fake device
(test_audio_codec_sdk_fixtures.json, section "voice"); no camera was used:

* NET_DVR_StartVoiceCom_MR_V30(channel): GET 0x110044 (tail: BE32 channel-1,
  byte 1, 31 zero bytes), then on a NEW connection command 0x111030 with tail
  BE32 channel-1; the device answers a 16-byte positive acknowledgement.
* NET_DVR_StartVoiceCom_MR (legacy, no channel): same GET, then 0x30500 with a
  four-byte zero tail.
* NET_DVR_VoiceComSendData: G.711 mu/A-law and G.726 travel as BE32 1 + 160 bytes,
  G.722 (SDK naming, 16 kHz) as BE32 1 + 80 bytes, AAC as BE32 length + frame.
  Other sizes were mangled or dropped by the SDK; they are refused here.
* Receive: blocks BE32 total size (header included) + BE32 kind 1 + payload; the
  MR_V30 callback gets the payload with byAudioFlag 1. G.711 payloads other than
  160 bytes produced no callback and are refused; a kind other than 1 is refused
  (the SDK passed one through, its meaning is unmeasured).
* NET_DVR_SetVoiceComClientVolume on a callback-mode handle returned FALSE with
  error 0; it only affects audio the SDK itself plays on the PC.
* NET_DVR_StopVoiceCom closes the voice connection without an application packet.

Starting a talk session makes the camera speaker path available: start, send and
receive all require the private ``_allow_audio_output=True`` gate, checked before
any argument or transport is touched. No retry after an uncertain send; the
session closes instead. No production controller, HTTP route or worker uses this.
"""
import math
import struct
import time
from localcamhub_app.cameras.hikvision import camera_native_aac as aac
from localcamhub_app.cameras.hikvision import camera_native_audio as g711
from localcamhub_app.cameras.hikvision import camera_native_g726 as g726
from localcamhub_app.cameras.hikvision import camera_native_g7221_external as g7221_external

GET_COMPRESSION = 0x110044
START_V30 = 0x111030
START_LEGACY = 0x30500
MAX_SECONDS = 60
# GET 0x110044 codec/rate codes -> (codec, required sample-rate code). Only the
# measured combinations are accepted.
CODECS = {(1, 5): 'mulaw', (2, 5): 'alaw', (6, 5): 'g726', (0, 1): 'g722', (7, 1): 'aac'}
PACKET_BYTES = {'mulaw': 160, 'alaw': 160, 'g726': 160, 'g722': 80}
RECEIVE_BYTES = {'mulaw': (160,), 'alaw': (160,), 'g726': (80, 160), 'g722': (80,)}
DATA_PREFIX = struct.pack('!I', 1)
RECEIVE_FLAG_DEVICE = 1


class VoiceTalkError(RuntimeError):
    """Refused or unconfirmed voice operation; never contains raw audio or replies."""


def _channel(channel):
    if type(channel) is not int or not 1 <= channel <= 64:
        raise VoiceTalkError('Voice channel outside the supported range.')
    return channel - 1


def compression_request(channel=1):
    return struct.pack('!I', _channel(channel)) + b'\1' + b'\0' * 31


def start_request(channel=1):
    """Tail of 0x111030 (StartVoiceCom_MR_V30 / _V30)."""
    return struct.pack('!I', _channel(channel))


def legacy_start_request():
    """Tail of 0x30500 (StartVoiceCom_MR, no channel argument)."""
    return b'\0' * 4


def parse_compression(raw):
    """GET 0x110044 reply: 8 bytes (codec, rate, bitrate, 4 reserved, support)."""
    if not isinstance(raw, (bytes, bytearray)) or len(raw) != 8:
        raise VoiceTalkError('Unmeasured audio compression reply.')
    return {'codec_code': raw[0], 'sample_rate_code': raw[1], 'bitrate_code': raw[2],
            'support_flags': raw[7], 'codec': CODECS.get((raw[0], raw[1]))}


def compression_v50_view(raw):
    """What GetCurrentAudioCompress_V50 copies to the caller: bytes 0-2 and 7.
    The SDK leaves the caller's bytes 3-6 untouched (measured); here they are None."""
    parsed = parse_compression(raw)
    return {'byAudioEncType': parsed['codec_code'], 'byAudioSamplingRate': parsed['sample_rate_code'],
            'byAudioBitRate': parsed['bitrate_code'], 'reserved': None, 'bySupport': parsed['support_flags']}


def data_packet(codec, payload):
    """Serialize one VoiceComSendData packet in the measured SDK form."""
    if codec == 'aac':
        return aac.send_packet(payload)
    if codec not in PACKET_BYTES:
        raise VoiceTalkError('Unsupported voice codec.')
    if not isinstance(payload, (bytes, bytearray)) or len(payload) != PACKET_BYTES[codec]:
        raise VoiceTalkError('Voice packet size differs from the measured SDK packet.')
    return DATA_PREFIX + bytes(payload)


def encode_pcm_packets(codec, pcm, encoder=None):
    """PCM16 -> measured voice packets. G.711: 640 bytes -> two 160-byte packets.
    G.726: 1280 bytes (two 80-byte codec frames) -> one 160-byte packet, with the
    caller-owned stateful ``encoder``. G.722 (SDK naming): 1280 bytes -> one
    80-byte packet, only with an explicitly configured caller-owned
    ``camera_native_g7221_external.G7221ExternalEncoder`` (optional external
    program, not part of LocalCamHub); otherwise refused. AAC has no real-time
    native encoder here."""
    if codec in ('mulaw', 'alaw'):
        encoded = g711.encode_frame(pcm, codec)
        return [encoded[:160], encoded[160:]]
    if codec == 'g726':
        if not isinstance(encoder, g726.G726Encoder):
            raise VoiceTalkError('G.726 packets need a caller-owned stateful encoder.')
        data = g711._data(pcm)
        if len(data) != 2 * g726.PCM_FRAME_BYTES:
            raise VoiceTalkError('A G.726 voice packet requires 1280 PCM bytes.')
        return [encoder.encode_frame(data[:640]) + encoder.encode_frame(data[640:])]
    if codec == 'g722' and isinstance(encoder, g7221_external.G7221ExternalEncoder):
        try:
            return [encoder.encode_call(pcm)]
        except g7221_external.G7221ExternalError:
            raise VoiceTalkError('External G.722.1 encoder failed or refused the PCM block.') from None
    raise VoiceTalkError('No native real-time encoder for this voice codec.')


class ReceiveBlocks:
    """Incremental parser of device->client voice blocks, TCP-segmentation safe.
    Returns (byAudioFlag, payload) tuples like the MR_V30 callback. Any unmeasured
    block closes the parser; no resynchronisation."""
    def __init__(self, codec):
        if codec not in RECEIVE_BYTES and codec != 'aac':
            raise VoiceTalkError('Unsupported voice codec.')
        self.codec = codec
        self._buffer = bytearray()
        self._closed = False

    @property
    def closed(self):
        return self._closed

    @property
    def pending_bytes(self):
        return len(self._buffer)

    def _check(self, size, kind):
        if kind != 1:
            return False
        if self.codec == 'aac':
            return 16 <= size <= aac.MAX_FRAME_BYTES + 8
        return size - 8 in RECEIVE_BYTES[self.codec]

    def feed(self, data):
        if self._closed:
            raise VoiceTalkError('Voice receive parser is closed.')
        if not isinstance(data, (bytes, bytearray)) or len(data) > 65536:
            self.close()
            raise VoiceTalkError('Voice receive input must be bounded bytes.')
        combined = bytes(self._buffer) + bytes(data)
        offset, out = 0, []
        try:
            while len(combined) - offset >= 8:
                size, kind = struct.unpack_from('!2I', combined, offset)
                if not self._check(size, kind):
                    raise VoiceTalkError('Unmeasured voice receive block.')
                if len(combined) - offset < size:
                    break
                payload = combined[offset + 8:offset + size]
                if self.codec == 'aac':
                    try:
                        aac.frame_info(payload)
                    except aac.AACError:
                        raise VoiceTalkError('Unmeasured AAC receive payload.') from None
                out.append((RECEIVE_FLAG_DEVICE, payload))
                offset += size
        except VoiceTalkError:
            self.close()
            raise
        self._buffer[:] = combined[offset:]
        return out

    def close(self):
        self._buffer.clear()
        self._closed = True


class VoiceTalk:
    """Single-owner callback-mode talk session (StartVoiceCom_MR_V30 equivalent).

    ``device`` provides ``command(number, tail)`` and a ``wire(idle)`` context
    manager (camera_native.Session shape). The legacy flag selects the measured
    StartVoiceCom_MR form (command 0x30500); its receive path is not implemented
    because the measured legacy callback payload was truncated and unexplained.
    """
    def __init__(self, device, channel=1, *, legacy=False, callback=None,
                 _allow_audio_output=False, max_seconds=30):
        if _allow_audio_output is not True:
            raise VoiceTalkError('Voice talk is disabled: it can emit audio on the camera.')
        if type(legacy) is not bool:
            raise VoiceTalkError('Legacy mode flag must be boolean.')
        _channel(channel)
        if callback is not None and not callable(callback):
            raise VoiceTalkError('Voice callback must be callable.')
        if type(max_seconds) not in (int, float) or not math.isfinite(max_seconds) or not 0 < max_seconds <= MAX_SECONDS:
            raise VoiceTalkError('Voice session duration must be bounded to 60 seconds.')
        self.device, self.channel, self.legacy, self.callback = device, channel, legacy, callback
        self._max_seconds = max_seconds
        self._context = self._wire = self._deadline = self._parser = None
        self.codec = None
        self.compression = None
        self._state = 'new'

    @property
    def state(self):
        return self._state

    def _read_compression(self):
        with self.device.wire() as wire:
            wire.send(self.device.command(GET_COMPRESSION, compression_request(1 if self.legacy else self.channel)))
            _, status, returned, raw = wire.frame()
        if status != 1 or returned != 0:
            raise VoiceTalkError('Camera audio compression read was not confirmed.')
        parsed = parse_compression(raw)
        if parsed['codec'] is None:
            raise VoiceTalkError('Camera audio codec/rate is not a measured voice talk combination.')
        return parsed

    def start(self):
        if self._state != 'new':
            raise VoiceTalkError('Voice session cannot be started again.')
        try:
            self.compression = self._read_compression()
            self.codec = self.compression['codec']
            self._deadline = time.monotonic() + self._max_seconds
            self._context = self.device.wire(idle=self._max_seconds)
            self._wire = self._context.__enter__()
            self._wire.deadline = min(self._wire.deadline, self._deadline)
            if self.legacy:
                self._wire.send(self.device.command(START_LEGACY, legacy_start_request()))
            else:
                self._wire.send(self.device.command(START_V30, start_request(self.channel)))
            checksum, status, returned, raw = self._wire.frame()
            if checksum != 1 or status != 1 or returned != 0 or raw:
                raise VoiceTalkError('Voice start was not confirmed with the measured acknowledgement.')
            self._parser = None if self.legacy else ReceiveBlocks(self.codec)
            self._state = 'active'
            return self
        except Exception:
            self._abort()
            raise

    def _active(self):
        if self._state != 'active':
            raise VoiceTalkError('Voice session is not active.')
        if time.monotonic() >= self._deadline:
            self._abort()
            raise VoiceTalkError('Voice session deadline exceeded.')

    def send(self, payload):
        """One encoded packet (see PACKET_BYTES / AAC ADTS frame). No retry."""
        self._active()
        packet = data_packet(self.codec, payload)
        try:
            self._wire.send(packet)
        except Exception:
            self._abort()
            raise

    def send_pcm(self, pcm, encoder=None):
        self._active()
        for packet in encode_pcm_packets(self.codec, pcm, encoder):
            self.send(packet)

    def receive(self, max_blocks=1):
        """Read up to ``max_blocks`` device blocks (blocking within the session
        deadline), dispatch them to the callback and return them."""
        self._active()
        if self.legacy:
            raise VoiceTalkError('Legacy voice receive is not implemented.')
        if type(max_blocks) is not int or not 1 <= max_blocks <= 64:
            raise VoiceTalkError('Receive block count must be bounded.')
        received = []
        try:
            while len(received) < max_blocks:
                header = self._wire.read(8)
                items = self._parser.feed(header)
                size = struct.unpack_from('!I', header)[0]
                items = self._parser.feed(self._wire.read(size - 8))
                for flag, payload in items:
                    received.append((flag, payload))
                    if self.callback is not None:
                        self.callback(flag, payload)
        except Exception:
            self._abort()
            raise
        return received

    def set_client_volume(self, volume):
        """Measured: callback-mode handles refuse client volume (FALSE, error 0)."""
        if type(volume) is not int or not 0 <= volume <= 0xFFFF:
            raise VoiceTalkError('Client volume must be a 16-bit value.')
        raise VoiceTalkError('Client volume applies only to audio played by the SDK on the PC.')

    def _abort(self):
        try:
            self.close()
        except Exception:
            pass

    def close(self):
        """StopVoiceCom equivalent: release the voice connection, no extra packet."""
        context, self._context = self._context, None
        self._wire = None
        if self._parser is not None:
            self._parser.close()
        self._state = 'closed'
        if context is not None:
            context.__exit__(None, None, None)

    stop = close

    def __enter__(self):
        return self.start()

    def __exit__(self, exc_type, exc, traceback):
        if exc_type is None:
            self.close()
        else:
            self._abort()
