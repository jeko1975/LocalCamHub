# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Native equivalent of the SDK sound-card voice functions, with pluggable audio I/O.

NET_DVR_StartVoiceCom / StartVoiceCom_V30 capture the PC microphone, send it to the
camera and play the camera audio on the PC; NET_DVR_ClientAudioStart(_V30) /
ClientAudioStop only capture locally. Here the sound card is replaced by an
``AudioDevice`` supplied by the caller (the server, a browser bridge, a test), so the
runtime has no sound-card dependency. ``MemoryAudioDevice`` and ``WaveFileAudioDevice``
are the bundled implementations (memory buffers, WAV files via the stdlib).

Measured on the loopback bench (tools/voicecom_sdk_capture.py,
test_voicecom_sdk_fixtures.json; PC microphone data measured and discarded, device
audio synthetic):

* wire: StartVoiceCom_V30 sends exactly what StartVoiceCom_MR_V30 sends (GET 0x110044,
  tail BE32 channel-1 + 01 + 31 zeros; then 0x111030 with tail BE32 channel-1 on a new
  connection); StartVoiceCom (V1) sends GET with channel 1 and 0x30500 with a zero tail.
  This module therefore reuses ``camera_native_voicetalk.VoiceTalk`` for the session.
* G.711 mu/A-law: packets BE32 1 + 160 codes (20 ms at 8 kHz), 8.2 kB/s; the SDK
  sent them in bursts of about six packets every 120-140 ms. Native pacing is one
  frame (two packets, 40 ms) at a time: lower latency, same bytes per second.
* AAC (GET codec 7, rate 1): BE32 length + ADTS frame (LC, 16 kHz, mono, no CRC, one
  raw block), about 15.6 frames/s and 32 kbit/s; the SDK encodes it itself. Natively
  the caller provides a streaming encoder/decoder (camera_native_aac_stream).
* G.726 (GET codec 6): StartVoiceCom_V30 FAILS in the SDK (returns -1, error 610)
  after sending GET and 0x111030; ``start`` refuses the same way (``sdk_error`` 610).
* SDK-"G.722" (GET codec 0, rate 1): sent in another framing (about 4 kB/s, first
  word 1); no native codec here (see camera_native_g7221 work): refused.
* data callback (fVoiceDataCallBack, byAudioFlag 0 = local, 1 = device):
  bNeedCBNoEncData 0 -> flag 0 gets each sent 160-byte G.711 payload (AAC: each ADTS
  frame), flag 1 each received block payload unchanged; bNeedCBNoEncData 1 -> flag 0
  gets captured PCM (the SDK passed sound-card buffers of 1188..1920 bytes; here the
  PCM read from the AudioDevice), flag 1 gets 640 bytes of PCM per two received
  160-byte blocks, byte-identical to ``camera_native_audio.decode_frame``.
* SetVoiceDataCallBack(handle, bNeedCBNoEncData, cb, user): TRUE; later data goes to
  the new callback in the new mode. On a callback-mode (MR) handle the mode did not
  change the data (still encoded). Unknown handle: FALSE, error 12.
* SetVoiceComClientVolume on a sound-card handle: TRUE (on MR handles FALSE, error 0);
  it acts on the PC output, so here it is forwarded to ``AudioDevice.set_volume``.
* ClientAudioStart_V30(cb, user): TRUE, also when already started; ClientAudioStop
  before any start: FALSE, error 12. The SDK callback received variable-size buffers
  (13..576 bytes, about 200 per second) whose format was not identified (not plain
  PCM, despite the documentation); the native callback receives PCM frames.

Everything that can emit audio on a camera needs ``_allow_audio_output=True``
(checked first). No retry after an uncertain send: the session closes.
"""
from __future__ import annotations
import io
import math
import select
import threading
import time
import wave

from localcamhub_app.cameras.hikvision import camera_native_audio as g711
from localcamhub_app.cameras.hikvision import camera_native_voicetalk as talk

PCM_RATE = {'mulaw': 8000, 'alaw': 8000, 'aac': 16000}
SDK_G726_REFUSED = 610
SDK_ORDER_ERROR = 12
G711_FRAME_PCM = g711.PCM_FRAME_BYTES      # 640 PCM bytes = 40 ms = two 160-byte packets
AAC_FRAME_PCM = 2048                        # 1024 samples at 16 kHz
MAX_OUTPUT_BYTES = 16 * 1024 * 1024


class VoiceComError(talk.VoiceTalkError):
    """Refused or failed voice operation (``sdk_error`` set where the SDK fails alike)."""
    def __init__(self, message, *, sdk_error=None):
        super().__init__(message); self.sdk_error = sdk_error


# --------------------------------------------------------------------- audio I/O
class AudioDevice:
    """Interface of the local audio endpoint (what the PC sound card was for the SDK).

    ``open(sample_rate)`` is called once with the negotiated rate (8000 or 16000 Hz,
    mono PCM16LE). ``read_pcm(n)`` returns up to ``n`` bytes to send (b'' = nothing
    available yet, None = input ended). ``write_pcm(pcm)`` receives decoded device
    audio. ``set_volume(volume)`` (0..0xFFFF) is optional. ``close()`` is idempotent.
    """
    def open(self, sample_rate):
        raise NotImplementedError

    def read_pcm(self, size):
        raise NotImplementedError

    def write_pcm(self, pcm):
        raise NotImplementedError

    def set_volume(self, volume):
        return None

    def close(self):
        return None


class MemoryAudioDevice(AudioDevice):
    """Input from a bytes buffer, output collected in memory (bounded)."""
    def __init__(self, input_pcm=b'', *, max_output_bytes=MAX_OUTPUT_BYTES):
        if not isinstance(input_pcm, (bytes, bytearray)) or len(input_pcm) % 2:
            raise VoiceComError('Input PCM must be complete 16-bit samples.')
        self._input, self._offset = bytes(input_pcm), 0
        self.output, self.max_output_bytes = bytearray(), max_output_bytes
        self.sample_rate = self.volume = None
        self.closed = False

    def open(self, sample_rate):
        self.sample_rate = sample_rate

    def read_pcm(self, size):
        if self._offset >= len(self._input):
            return None
        data = self._input[self._offset:self._offset + size]; self._offset += len(data)
        return data

    def write_pcm(self, pcm):
        if len(self.output) + len(pcm) > self.max_output_bytes:
            raise VoiceComError('Audio output buffer bound exceeded.')
        self.output.extend(pcm)

    def set_volume(self, volume):
        self.volume = volume

    def close(self):
        self.closed = True


class WaveFileAudioDevice(AudioDevice):
    """Input from a mono 16-bit WAV file at the negotiated rate; output to a WAV file."""
    def __init__(self, input_path=None, output_path=None):
        self.input_path, self.output_path = input_path, output_path
        self._reader = self._writer = None
        self.sample_rate = self.volume = None

    def open(self, sample_rate):
        self.sample_rate = sample_rate
        if self.input_path is not None:
            self._reader = wave.open(str(self.input_path), 'rb')
            if (self._reader.getnchannels(), self._reader.getsampwidth(), self._reader.getframerate()) != (1, 2, sample_rate):
                self.close()
                raise VoiceComError('Input WAV must be mono PCM16 at %d Hz.' % sample_rate)
        if self.output_path is not None:
            self._writer = wave.open(str(self.output_path), 'wb')
            self._writer.setnchannels(1); self._writer.setsampwidth(2); self._writer.setframerate(sample_rate)

    def read_pcm(self, size):
        if self._reader is None:
            return None
        data = self._reader.readframes(size // 2)
        return data or None

    def write_pcm(self, pcm):
        if self._writer is not None:
            self._writer.writeframes(pcm)

    def set_volume(self, volume):
        self.volume = volume

    def close(self):
        for name in ('_reader', '_writer'):
            handle = getattr(self, name)
            setattr(self, name, None)
            if handle is not None:
                handle.close()


def wave_bytes(pcm, sample_rate):
    """Helper for tests and callers: mono PCM16LE -> WAV bytes."""
    buffer = io.BytesIO()
    with wave.open(buffer, 'wb') as handle:
        handle.setnchannels(1); handle.setsampwidth(2); handle.setframerate(sample_rate); handle.writeframes(pcm)
    return buffer.getvalue()


# --------------------------------------------------------------------- voice talk
class VoiceCom:
    """StartVoiceCom_V30 (``legacy=False``) / StartVoiceCom (``legacy=True``) equivalent.

    ``callback(flag, data)``: flag 0 = local audio, 1 = device audio, in the measured
    shapes (see module doc); ``need_pcm_callback`` is bNeedCBNoEncData. For AAC the
    caller passes ``aac_encoder``/``aac_decoder`` (camera_native_aac_stream objects).
    ``run(seconds)`` pumps both directions until the input ends, ``stop()`` is called,
    the time is over or an error closes the session.
    """
    def __init__(self, device, channel=1, *, audio, callback=None, need_pcm_callback=False, legacy=False,
                 aac_encoder=None, aac_decoder=None, _allow_audio_output=False, max_seconds=30):
        if _allow_audio_output is not True:
            raise VoiceComError('Voice talk is disabled: it can emit audio on the camera.')
        if not isinstance(audio, AudioDevice):
            raise VoiceComError('An AudioDevice is required.')
        if callback is not None and not callable(callback):
            raise VoiceComError('Voice callback must be callable.')
        if type(need_pcm_callback) is not bool:
            raise VoiceComError('need_pcm_callback must be boolean.')
        self._talk = talk.VoiceTalk(device, channel, legacy=legacy, _allow_audio_output=True, max_seconds=max_seconds)
        self.audio, self.callback, self.need_pcm = audio, callback, need_pcm_callback
        self.aac_encoder, self.aac_decoder = aac_encoder, aac_decoder
        self.codec = None
        self.volume = None
        self._stop = threading.Event()
        self._errors = []
        self._pending_codes = b''
        self._lock = threading.Lock()

    @property
    def state(self):
        return self._talk.state

    def start(self):
        self._talk.start()
        codec = self._talk.codec
        try:
            if codec == 'g726':
                raise VoiceComError('The SDK refuses sound-card talk with G.726 (error 610).', sdk_error=SDK_G726_REFUSED)
            if codec == 'g722':
                raise VoiceComError('No native SDK-G.722 codec for sound-card talk.')
            if codec == 'aac' and (self.aac_encoder is None or self.aac_decoder is None):
                raise VoiceComError('AAC talk needs a streaming AAC encoder and decoder.')
            if codec == 'aac' and self._talk.legacy:
                raise VoiceComError('Legacy talk receive is not implemented; AAC legacy talk refused.')
            self.audio.open(PCM_RATE[codec])
        except Exception:
            self._talk.close()
            raise
        self.codec = codec
        return self

    # -- callback -------------------------------------------------------------
    def set_data_callback(self, callback, need_pcm_callback):
        """NET_DVR_SetVoiceDataCallBack: replace the callback and its data mode."""
        if self._talk.state != 'active':
            raise VoiceComError('Voice session is not active.', sdk_error=SDK_ORDER_ERROR)
        if callback is not None and not callable(callback):
            raise VoiceComError('Voice callback must be callable.')
        if type(need_pcm_callback) is not bool:
            raise VoiceComError('need_pcm_callback must be boolean.')
        with self._lock:
            self.callback, self.need_pcm = callback, need_pcm_callback
        return True

    def set_client_volume(self, volume):
        """NET_DVR_SetVoiceComClientVolume on a sound-card session: local output volume."""
        if type(volume) is not int or not 0 <= volume <= 0xFFFF:
            raise VoiceComError('Client volume must be a 16-bit value.')
        if self._talk.state != 'active':
            raise VoiceComError('Voice session is not active.', sdk_error=SDK_ORDER_ERROR)
        self.volume = volume
        self.audio.set_volume(volume)
        return True

    def _emit(self, flag, encoded, pcm):
        with self._lock:
            callback, need_pcm = self.callback, self.need_pcm
        if callback is not None:
            callback(flag, pcm if need_pcm else encoded)

    # -- directions -------------------------------------------------------------
    def send_frame(self):
        """Read one frame of local PCM, encode, send. Returns False when input ended."""
        size = AAC_FRAME_PCM if self.codec == 'aac' else G711_FRAME_PCM
        pcm = self.audio.read_pcm(size)
        if pcm is None:
            return False
        if len(pcm) < size:
            pcm = bytes(pcm) + bytes(size - len(pcm))  # last partial frame padded with silence
        if self.codec == 'aac':
            self.aac_encoder.write_pcm(pcm)
            encoded = self.aac_encoder.drain()
        else:
            encoded = talk.encode_pcm_packets(self.codec, pcm)
        for payload in encoded:
            self._talk.send(payload)
        self._emit_local(encoded, pcm)
        return True

    def _emit_local(self, encoded, pcm):
        """flag 0: each sent payload (encoded mode) or the captured PCM frame (PCM mode)."""
        with self._lock:
            callback, need_pcm = self.callback, self.need_pcm
        if callback is None:
            return
        if need_pcm:
            callback(0, pcm)
        else:
            for payload in encoded:
                callback(0, payload)

    def receive_block(self):
        """Read one device block, decode it to the AudioDevice and the callback."""
        (flag, payload), = self._talk.receive(1)
        if self.codec == 'aac':
            self.aac_decoder.write_frame(payload)
            pcm = b''.join(self.aac_decoder.drain())
            if pcm:
                self.audio.write_pcm(pcm)
            with self._lock:
                need_pcm = self.need_pcm
            if not need_pcm:
                self._emit(flag, payload, payload)
            elif pcm:
                self._emit(flag, pcm, pcm)
            return payload
        if self._talk.legacy:
            raise VoiceComError('Legacy talk receive is not implemented.')
        codes = self._pending_codes + payload
        if len(codes) >= 2 * talk.PACKET_BYTES[self.codec]:
            pcm = g711.decode_frame(codes[:320], self.codec)
            self._pending_codes = codes[320:]
            self.audio.write_pcm(pcm)
            with self._lock:
                need_pcm = self.need_pcm
            if need_pcm:
                self._emit(flag, pcm, pcm)
        else:
            self._pending_codes = codes
        with self._lock:
            need_pcm = self.need_pcm
        if not need_pcm:
            self._emit(flag, payload, payload)
        return payload

    def _sender(self):
        frame_seconds = (AAC_FRAME_PCM / 2 / 16000) if self.codec == 'aac' else (G711_FRAME_PCM / 2 / 8000)
        next_at = time.monotonic()
        try:
            while not self._stop.is_set():
                if not self.send_frame():
                    self.input_ended = True
                    break
                self.sent_frames += 1
                next_at += frame_seconds
                delay = next_at - time.monotonic()
                if delay > 0:
                    self._stop.wait(delay)
        except Exception as error:
            if not self._stop.is_set():
                self._errors.append(error); self._stop.set()

    def run(self, seconds, *, receive=True):
        """Talk for ``seconds`` (bounded), then end the session (StopVoiceCom).

        Sends local audio in real time until the input ends, receives device audio
        until the time is over or ``stop()`` is called. Any error closes the session
        and is raised; nothing is retried. Returns a summary without audio."""
        if self._talk.state != 'active' or self.codec is None:
            raise VoiceComError('Voice session is not active.', sdk_error=SDK_ORDER_ERROR)
        if type(seconds) not in (int, float) or not math.isfinite(seconds) or not 0 < seconds <= talk.MAX_SECONDS:
            raise VoiceComError('Talk duration must be bounded.')
        self.sent_frames, self.input_ended, received = 0, False, 0
        timer = threading.Timer(seconds, self._interrupt); timer.daemon = True; timer.start()
        # camera_native.Wire checks this event while waiting: stop() ends a blocked read.
        self._talk._wire.stop = self._stop
        sender = threading.Thread(target=self._sender, daemon=True)
        sender.start()
        try:
            if receive and not self._talk.legacy:
                sock = self._talk._wire.sock
                while not self._stop.is_set():
                    # Poll readability so that stop() never waits on a blocked recv.
                    if select.select([sock], [], [], .1)[0] and not self._stop.is_set():
                        self.receive_block(); received += 1
            else:
                while not self._stop.is_set() and sender.is_alive():
                    self._stop.wait(.05)
        except Exception as error:
            if not self._stop.is_set():
                self._errors.append(error)
        finally:
            self._stop.set(); timer.cancel()
            sender.join(5)
            self.stop()
        if self._errors:
            error = self._errors[0]
            if isinstance(error, VoiceComError):
                raise error
            raise VoiceComError('Voice session ended with an error: %s' % type(error).__name__) from error
        return {'codec': self.codec, 'sent_frames': self.sent_frames, 'received_blocks': received,
                'input_ended': self.input_ended}

    def _interrupt(self):
        self._stop.set()

    def stop(self):
        """NET_DVR_StopVoiceCom: release the connection (no packet), close local audio."""
        self._interrupt()
        self._talk.close()
        for codec in (self.aac_encoder, self.aac_decoder):
            if codec is not None:
                try:
                    codec.close()
                except Exception:
                    pass
        self.audio.close()
        return True

    close = stop

    def __enter__(self):
        return self.start()

    def __exit__(self, *exc):
        self.stop()


# --------------------------------------------------------------------- local capture
class ClientAudio:
    """NET_DVR_ClientAudioStart(_V30) / ClientAudioStop: local capture only.

    Reads PCM frames from ``audio`` in a thread and hands them to ``callback(pcm)``.
    Measured SDK semantics kept: a second start while running succeeds without
    restarting; stop without a start fails with error 12. No network I/O."""
    def __init__(self):
        self._thread = None
        self._stop = threading.Event()
        self.last_error = 0
        self.audio = None

    @property
    def active(self):
        return self._thread is not None

    def start(self, audio, callback=None, *, sample_rate=8000, frame_bytes=G711_FRAME_PCM):
        if self._thread is not None:
            return True
        if not isinstance(audio, AudioDevice):
            raise VoiceComError('An AudioDevice is required.')
        if callback is not None and not callable(callback):
            raise VoiceComError('Callback must be callable.')
        if sample_rate not in (8000, 16000) or type(frame_bytes) is not int or not 2 <= frame_bytes <= 65536 or frame_bytes % 2:
            raise VoiceComError('Unsupported local capture format.')
        audio.open(sample_rate)
        self.audio = audio
        self._stop.clear()

        def loop():
            frame_seconds = frame_bytes / 2 / sample_rate
            next_at = time.monotonic()
            while not self._stop.is_set():
                pcm = audio.read_pcm(frame_bytes)
                if pcm is None:
                    break
                if pcm and callback is not None:
                    callback(pcm)
                next_at += frame_seconds
                self._stop.wait(max(0, next_at - time.monotonic()))
        self._thread = threading.Thread(target=loop, daemon=True)
        self._thread.start()
        return True

    def stop(self):
        if self._thread is None:
            self.last_error = SDK_ORDER_ERROR
            return False
        self._stop.set()
        self._thread.join(5)
        self._thread = None
        self.audio.close()
        return True


def set_voice_data_callback(session, need_pcm_callback, callback):
    """NET_DVR_SetVoiceDataCallBack(handle, bNeedCBNoEncData, cb, user) for both session kinds.

    ``VoiceCom`` (sound-card equivalent): callback and data mode are replaced.
    ``camera_native_voicetalk.VoiceTalk`` (callback mode, StartVoiceCom_MR_V30): only the
    callback is replaced; the SDK kept delivering encoded payloads there whatever the
    mode (measured). Inactive or unknown sessions fail with SDK error 12."""
    if type(need_pcm_callback) is not bool:
        raise VoiceComError('need_pcm_callback must be boolean.')
    if callback is not None and not callable(callback):
        raise VoiceComError('Voice callback must be callable.')
    if isinstance(session, VoiceCom):
        return session.set_data_callback(callback, need_pcm_callback)
    if isinstance(session, talk.VoiceTalk) and session.state == 'active':
        session.callback = callback
        return True
    raise VoiceComError('No active voice session for this handle.', sdk_error=SDK_ORDER_ERROR)


# --------------------------------------------------------------------- VoiceRequest
# NET_DVR_VoiceRequest(lUserID, lpRequest): prototype found black-box on 2026-11-27
# (tools/rest_functions_sdk_capture.py, test_rest_functions_sdk_fixtures.json; loopback
# fake device, synthetic data). The SDK reads only byte 0 and the little-endian WORD at
# offset 148 of the request structure (index patterns, a 0..255 sweep of byte 0 and
# random inputs) and sends, on a short connection, 0x111030 (the voice-talk data
# command) with a 32-byte tail: byte 0, 27 zero bytes, that WORD big endian, 2 zero bytes.
# The function returns TRUE (not a handle) on the empty positive ACK; a body -> 43,
# status 0 / 2 / 13 / closed -> 9 / 2 / 23 / 9. NULL -> 17. The SDK closes the
# connection: no audio flows on it. NET_DVR_SetVoiceResponseCallBack returned TRUE for
# any arguments and was never called back on the bench.
VOICE_REQUEST = 0x111030
VOICE_REQUEST_READ = 150  # bytes of the structure the SDK reads
VOICE_REQUEST_ERRORS = {0: 9, 2: 2, 13: 23}


def voice_request_tail(request):
    if not isinstance(request, (bytes, bytearray)) or len(request) < VOICE_REQUEST_READ:
        raise VoiceComError('Voice request structure shorter than the 150 bytes the SDK reads.', sdk_error=17)
    return bytes((request[0],)) + bytes(27) + bytes((request[149], request[148])) + bytes(2)


def voice_request(session, request, *, _allow_audio_output=False):
    """NET_DVR_VoiceRequest: one request on a short connection, never retried."""
    if _allow_audio_output is not True:
        raise VoiceComError('Voice request disabled: pass _allow_audio_output=True explicitly.')
    packet = session.command(VOICE_REQUEST, voice_request_tail(request))
    stage = 'connect'
    try:
        with session.wire() as wire:
            stage = 'send'; wire.send(packet)
            stage = 'reply'; _family, status, _returned, body = wire.frame()
    except Exception:  # camera_native.NativeError and socket errors
        if stage == 'connect':
            raise VoiceComError('Connection unavailable: nothing sent.') from None
        raise VoiceComError('No reply: check the device before resending.', sdk_error=9) from None
    if status != 1:
        raise VoiceComError('The device refused the voice request (status %d).' % status, sdk_error=VOICE_REQUEST_ERRORS.get(status))
    if body:
        raise VoiceComError('Reply body not accepted by the SDK.', sdk_error=43)
    return True
