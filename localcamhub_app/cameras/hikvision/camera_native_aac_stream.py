# Copyright (c) 2026 LocalCamHub contributors
# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Streaming low-latency AAC-LC 16 kHz mono encoder/decoder around a local FFmpeg.

One persistent FFmpeg process per direction, fed and drained through pipes:

* ``AACStreamEncoder``: PCM16LE 16 kHz mono in, complete ADTS frames out (LC, 16 kHz,
  mono, no CRC, one raw block: exactly the form ``camera_native_aac`` accepts and the
  original SDK sent during StartVoiceCom_V30 on the bench, see
  test_voicecom_sdk_fixtures.json). Each frame is ready for ``aac.send_packet``.
* ``AACStreamDecoder``: validated ADTS frames in (e.g. from ``aac.ReceiveFrames``),
  PCM16LE 16 kHz mono out.

Bounds: input writes, pending PCM/frames and every read are bounded; a full output
queue stops the stream with an error instead of growing (no silent drop, no
unbounded buffering). Latency is that of the FFmpeg AAC codec (1024-sample priming
plus one frame of look-ahead, about 128 ms at 16 kHz) plus pipe scheduling; FFmpeg
is started with probing and output buffering disabled. ``close()`` ends stdin,
waits briefly for the tail frames, then kills the process. No audio device, file,
URL, camera or SDK is touched; stderr is discarded and never echoed.
"""
from __future__ import annotations
from collections import deque
from pathlib import Path
import queue
import subprocess
import threading

from localcamhub_app.cameras.hikvision import camera_native_aac as aac

SAMPLE_RATE = 16000
PCM_FRAME_BYTES = aac.SAMPLES_PER_FRAME * 2
MAX_WRITE_BYTES = 65536
MAX_PENDING_ITEMS = 64
DEFAULT_TIMEOUT = 2.0
CLOSE_TIMEOUT = 3.0
COMMON = ['-nostdin', '-hide_banner', '-loglevel', 'error', '-xerror', '-max_alloc', '16777216',
          '-protocol_whitelist', 'pipe', '-fflags', '+nobuffer', '-flags', '+low_delay',
          '-probesize', '32', '-analyzeduration', '0']


def encoder_arguments(bitrate=32000):
    if type(bitrate) is not int or not 16000 <= bitrate <= 64000:
        raise aac.AACError('AAC bitrate outside 16..64 kbit/s.')
    return COMMON + ['-f', 's16le', '-ar', str(SAMPLE_RATE), '-ac', '1', '-i', 'pipe:0',
                     '-map', '0:a:0', '-c:a', 'aac', '-profile:a', 'aac_low', '-b:a', str(bitrate),
                     '-ar', str(SAMPLE_RATE), '-ac', '1', '-threads', '1', '-flush_packets', '1',
                     '-f', 'adts', 'pipe:1']


def decoder_arguments():
    return COMMON + ['-f', 'aac', '-i', 'pipe:0', '-map', '0:a:0', '-c:a', 'pcm_s16le',
                     '-ar', str(SAMPLE_RATE), '-ac', '1', '-threads', '1', '-flush_packets', '1',
                     '-f', 's16le', 'pipe:1']


def _popen(command):
    return subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                            bufsize=0, creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))


class _Stream:
    """Persistent FFmpeg pipe with a writer thread, a reader thread and bounded queues."""
    def __init__(self, executable, arguments, *, popen=None, max_pending=MAX_PENDING_ITEMS):
        path = Path(executable)
        if not path.is_absolute() or not path.is_file():
            raise aac.AACError('A local absolute FFmpeg executable is required.')
        if type(max_pending) is not int or not 1 <= max_pending <= 1024:
            raise aac.AACError('Pending queue bound outside 1..1024.')
        self._out = queue.Queue(max_pending)
        self._in = queue.Queue(max_pending)
        self._error = None
        self._closed = False
        self._ended = threading.Event()
        self.bytes_in = self.bytes_out = 0
        try:
            self._process = (popen or _popen)([str(path)] + arguments)
        except OSError:
            raise aac.AACError('Local AAC codec could not be started.') from None
        self._writer = threading.Thread(target=self._write_loop, daemon=True)
        self._reader = threading.Thread(target=self._read_loop, daemon=True)
        self._writer.start(); self._reader.start()

    # -- threads -----------------------------------------------------------
    def _fail(self, message):
        if self._error is None:
            self._error = message

    def _write_loop(self):
        stdin = self._process.stdin
        try:
            while True:
                item = self._in.get()
                if item is None:
                    break
                stdin.write(item); stdin.flush()
        except (OSError, ValueError):
            if not self._closed:
                self._fail('Local AAC codec input pipe closed.')
        finally:
            try:
                stdin.close()
            except (OSError, ValueError):
                pass

    def _read_loop(self):
        stdout = self._process.stdout
        try:
            while True:
                chunk = stdout.read(4096) if not hasattr(stdout, 'read1') else stdout.read1(4096)
                if not chunk:
                    break
                for item in self._parse(chunk):
                    try:
                        self._out.put_nowait(item)
                    except queue.Full:
                        self._fail('AAC stream output queue overflow: consumer too slow.')
                        self._kill(); return
                    self.bytes_out += len(item)
        except aac.AACError as error:
            self._fail(str(error)); self._kill()
        except (OSError, ValueError):
            if not self._closed:
                self._fail('Local AAC codec output pipe failed.')
        finally:
            self._ended.set()

    def _parse(self, chunk):
        raise NotImplementedError

    # -- public ------------------------------------------------------------
    def _check(self):
        if self._error is not None:
            raise aac.AACError(self._error)
        if self._closed:
            raise aac.AACError('AAC stream is closed.')

    def _write(self, data):
        self._check()
        try:
            self._in.put(bytes(data), timeout=DEFAULT_TIMEOUT)
        except queue.Full:
            self._fail('AAC stream input queue overflow: codec too slow.')
            self._kill()
            raise aac.AACError(self._error) from None
        self.bytes_in += len(data)

    def read(self, timeout=DEFAULT_TIMEOUT):
        """Next output item (ADTS frame or PCM chunk), or None after ``timeout`` seconds."""
        if type(timeout) not in (int, float) or not 0 <= timeout <= 30:
            raise aac.AACError('Read timeout outside 0..30 s.')
        try:
            return self._out.get(timeout=timeout) if timeout else self._out.get_nowait()
        except queue.Empty:
            if self._error is not None:
                raise aac.AACError(self._error) from None
            return None

    def drain(self):
        """Every output item available now (non-blocking)."""
        items = []
        while True:
            try:
                items.append(self._out.get_nowait())
            except queue.Empty:
                break
        if not items and self._error is not None:
            raise aac.AACError(self._error)
        return items

    @property
    def pending_output(self):
        return self._out.qsize()

    def _kill(self):
        try:
            if self._process.poll() is None:
                self._process.kill()
        except OSError:
            pass

    def close(self, timeout=CLOSE_TIMEOUT):
        """End input, collect the tail output for up to ``timeout`` s, then stop FFmpeg.
        Returns the output items produced after the last read (tail frames)."""
        if self._closed:
            return []
        self._closed = True
        try:
            self._in.put(None, timeout=1)
        except queue.Full:
            self._kill()
        self._ended.wait(timeout)
        self._kill()
        try:
            self._process.wait(timeout=1)
        except (subprocess.TimeoutExpired, OSError):
            pass
        for handle in (self._process.stdout,):
            try:
                handle.close()
            except (OSError, ValueError):
                pass
        tail = []
        while True:
            try:
                tail.append(self._out.get_nowait())
            except queue.Empty:
                break
        return tail

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()


class AACStreamEncoder(_Stream):
    """PCM16LE 16 kHz mono -> ADTS AAC-LC frames, persistent process."""
    def __init__(self, executable, *, bitrate=32000, popen=None, max_pending=MAX_PENDING_ITEMS):
        self._buffer = bytearray()
        self.frames_out = 0
        super().__init__(executable, encoder_arguments(bitrate), popen=popen, max_pending=max_pending)

    def write_pcm(self, pcm):
        if not isinstance(pcm, (bytes, bytearray, memoryview)):
            raise aac.AACError('PCM input must be bytes.')
        data = bytes(pcm)
        if not data or len(data) > MAX_WRITE_BYTES or len(data) % 2:
            raise aac.AACError('PCM write must be 2..65536 bytes of complete samples.')
        self._write(data)

    def _parse(self, chunk):
        self._buffer.extend(chunk)
        if len(self._buffer) > 4 * aac.MAX_FRAME_BYTES:
            raise aac.AACError('AAC encoder output is not a valid ADTS stream.')
        frames = []
        while len(self._buffer) >= 7:
            size = aac._header_size(bytes(self._buffer[:7]))
            if len(self._buffer) < size:
                break
            frame = bytes(self._buffer[:size])
            aac.frame_info(frame)
            del self._buffer[:size]
            frames.append(frame)
            self.frames_out += 1
        return frames

    def read_frame(self, timeout=DEFAULT_TIMEOUT):
        return self.read(timeout)

    def packets(self, timeout=0):
        """Available frames already serialized as VoiceComSendData AAC packets."""
        frames = self.drain() if not timeout else [item for item in [self.read(timeout)] if item]
        return [aac.send_packet(frame) for frame in frames]


class AACStreamDecoder(_Stream):
    """ADTS AAC-LC 16 kHz mono frames -> PCM16LE chunks, persistent process."""
    def __init__(self, executable, *, popen=None, max_pending=MAX_PENDING_ITEMS):
        self._odd = b''
        super().__init__(executable, decoder_arguments(), popen=popen, max_pending=max_pending)

    def write_frame(self, frame):
        aac.frame_info(frame)
        self._write(bytes(frame))

    def _parse(self, chunk):
        data = self._odd + chunk
        cut = len(data) - len(data) % 2
        self._odd = data[cut:]
        return [data[:cut]] if cut else []

    def read_pcm(self, timeout=DEFAULT_TIMEOUT):
        return self.read(timeout)


class PacedPCM:
    """Bounded jitter buffer for decoded PCM: keeps at most ``max_ms`` of audio and
    hands out fixed-size frames; overflow drops the OLDEST audio and counts it (live
    playback prefers fresh audio over growing latency)."""
    def __init__(self, frame_bytes=640, max_ms=500, sample_rate=SAMPLE_RATE):
        if type(frame_bytes) is not int or frame_bytes <= 0 or frame_bytes % 2:
            raise aac.AACError('Frame size must be a positive even byte count.')
        self.frame_bytes = frame_bytes
        self.max_bytes = max(frame_bytes, sample_rate * 2 * max_ms // 1000)
        self._data = deque()
        self._size = 0
        self.dropped_bytes = 0

    def push(self, pcm):
        self._data.append(bytes(pcm)); self._size += len(pcm)
        while self._size > self.max_bytes:
            old = self._data.popleft(); self._size -= len(old); self.dropped_bytes += len(old)

    def pop(self):
        if self._size < self.frame_bytes:
            return None
        out = bytearray()
        while len(out) < self.frame_bytes:
            item = self._data.popleft(); need = self.frame_bytes - len(out)
            out += item[:need]
            if len(item) > need:
                self._data.appendleft(item[need:])
        self._size -= self.frame_bytes
        return bytes(out)

