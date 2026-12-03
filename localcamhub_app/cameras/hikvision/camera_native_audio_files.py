# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Private device audio-prompt requests: AudioCtrl and upload/download start forms.

Measured from HCNetSDK V6.1.9.4 x64 against the loopback fake device only
(test_audio_codec_sdk_fixtures.json, voice.audio_files):

* NET_DVR_AudioCtrl(audio_num, ctrl_param) -> 0x11124b, tail BE32 num + BE32 param;
  the SDK returned TRUE on the 16-byte positive acknowledgement.
* NET_DVR_StartUploadAudio(num, type 0 = WAVE, file) -> 0x111249, 36-byte tail:
  BE32 num, BE16 bytes per sample, BE16 channels, BE32 sample rate, 20 zero bytes,
  BE32 whole file size.
* NET_DVR_StartDownloadAudio(num, file) -> 0x11124a, tail BE32 num.

Data phase, measured on the same bench (test_audio_transfer_sdk_fixtures.json,
tools/audio_transfer_sdk_capture.py; the device side is scripted, so these are the
SDK's reactions, not camera behaviour):

* upload: after the 16-byte ACK the SDK sends nothing until the device sends a block
  (BE32 size incl. 8-byte header, BE32 kind) of kind 3 (8 bytes, or 12 with a 4-byte
  payload). Each kind-3 block makes the SDK send the next chunk of the WHOLE file
  (RIFF header included): BE32 (4 + n), then n <= 1024 file bytes. Any other kind (or
  a 16-byte frame) ends the SDK send thread and the connection; progress stays.
  After the last chunk nothing else is sent; no completion message was identified.
* GetAudioProgress: upload = floor(100 * sent / file size); download = 0 on the bench
  (the SDK logs "remaining = 0 - received": no total-size source was found among
  kinds 0..40, the ACK body or the ACK header words); -1 with error 12 after
  StopAudioOperate or on an unknown handle.
* download: the SDK appends the payload of every kind-20 block to the file in order;
  a block of another kind before the first data block leaves the file empty; a
  kind-21 block after the data changed nothing. No end-of-file message identified.
* StopAudioOperate closes the transfer connection without an application packet;
  TRUE once, then FALSE with error 12.

AudioCtrl plays/stops prompts on the camera, so its transport needs the private
``_allow_audio_output=True`` gate; uploads replace a camera prompt and need
``_allow_write=True``. Both gates are checked before any other argument.
"""
import struct

AUDIO_CTRL = 0x11124B
UPLOAD_AUDIO = 0x111249
DOWNLOAD_AUDIO = 0x11124A
ACK = (1, 1, 0, b'')
UPLOAD_READY = 3
DOWNLOAD_DATA = 20
UPLOAD_CHUNK = 1024
MAX_DOWNLOAD_BYTES = 16 * 1024 * 1024
SDK_ORDER_ERROR = 12


class AudioFileError(RuntimeError):
    """Refused or unconfirmed audio prompt operation (no file bytes inside)."""
    def __init__(self, message, *, sdk_error=None, sent_bytes=None):
        super().__init__(message); self.sdk_error = sdk_error; self.sent_bytes = sent_bytes


def _u32(value, low, high, label):
    if type(value) is not int or not low <= value <= high:
        raise AudioFileError('%s outside the supported range.' % label)
    return value


def audio_ctrl_request(audio_num, ctrl_param):
    return struct.pack('!2I', _u32(audio_num, 1, 10, 'Audio number'), _u32(ctrl_param, 1, 2, 'Control parameter'))


def parse_wave(data):
    """Minimal RIFF/WAVE PCM header reader for the upload request fields."""
    if not isinstance(data, (bytes, bytearray)) or not 44 <= len(data) <= 16 * 1024 * 1024:
        raise AudioFileError('Upload audio must be a bounded WAVE file.')
    if data[:4] != b'RIFF' or data[8:12] != b'WAVE':
        raise AudioFileError('Upload audio must be RIFF/WAVE.')
    offset = 12
    while offset + 8 <= len(data):
        name, size = data[offset:offset + 4], struct.unpack_from('<I', data, offset + 4)[0]
        if name == b'fmt ' and size >= 16 and offset + 8 + size <= len(data):
            tag, channels, rate, _, _, bits = struct.unpack_from('<HHIIHH', data, offset + 8)
            if tag != 1 or channels not in (1, 2) or bits not in (8, 16) or not 1 <= rate <= 192000:
                raise AudioFileError('Only PCM WAVE with measured layouts is supported.')
            return {'channels': channels, 'sample_rate': rate, 'bytes_per_sample': bits // 8, 'file_size': len(data)}
        offset += 8 + size + (size & 1)
    raise AudioFileError('WAVE fmt chunk not found.')


def upload_request(audio_num, wave_bytes, audio_type=0):
    if audio_type != 0 or type(audio_type) is not int:
        raise AudioFileError('Only audio type 0 (WAVE) was measured.')
    info = parse_wave(wave_bytes)
    return (struct.pack('!IHHI', _u32(audio_num, 1, 6, 'Audio number'), info['bytes_per_sample'], info['channels'],
                        info['sample_rate']) + b'\0' * 20 + struct.pack('!I', info['file_size']))


def download_request(audio_num):
    return struct.pack('!I', _u32(audio_num, 1, 6, 'Audio number'))


def audio_ctrl(device, audio_num, ctrl_param, *, _allow_audio_output=False):
    """Send AudioCtrl once; no retry. Only the measured positive ACK is success."""
    if _allow_audio_output is not True:
        raise AudioFileError('Audio prompt control is disabled: it can emit audio on the camera.')
    tail = audio_ctrl_request(audio_num, ctrl_param)
    with device.wire() as wire:
        wire.send(device.command(AUDIO_CTRL, tail))
        reply = wire.frame()
    if tuple(reply) != ACK:
        raise AudioFileError('Audio prompt control was not confirmed with the measured acknowledgement.')
    return True


def upload_chunks(wave_bytes):
    """The chunks the SDK sends for successive kind-3 blocks: BE32 (4 + n) + n bytes."""
    data = bytes(wave_bytes)
    return [struct.pack('!I', 4 + len(data[i:i + UPLOAD_CHUNK])) + data[i:i + UPLOAD_CHUNK]
            for i in range(0, len(data), UPLOAD_CHUNK)]


def progress_percent(sent, total):
    """GetAudioProgress of an upload, as measured: floor(100 * sent / total)."""
    return sent * 100 // total if total else 0


class AudioTransfer:
    """Handle of one native audio-prompt transfer (StartUploadAudio/StartDownloadAudio).

    ``progress()`` mirrors NET_DVR_GetAudioProgress and ``stop()`` NET_DVR_StopAudioOperate.
    ``run()`` drives the measured data phase in the caller's thread until the upload
    is fully sent, the download ends or an unmeasured message arrives; then the
    connection is closed. Nothing is ever retried."""
    def __init__(self, device, kind, tail, *, data=b'', idle=10, max_bytes=MAX_DOWNLOAD_BYTES):
        if type(idle) not in (int, float) or not 0 < idle <= 60:
            raise AudioFileError('Transfer idle timeout outside 0..60 s.')
        self.device, self.kind, self._tail, self._data = device, kind, tail, data
        self._chunks = upload_chunks(data) if kind == 'upload' else []
        self._idle, self._max_bytes = idle, max_bytes
        self.sent_bytes, self.received, self.end = 0, bytearray(), None
        self._context = self._wire = None
        self._stopped = False
        self.last_error = 0

    def start(self):
        self._context = self.device.wire(idle=self._idle)
        self._wire = self._context.__enter__()
        try:
            self._wire.send(self.device.command(UPLOAD_AUDIO if self.kind == 'upload' else DOWNLOAD_AUDIO, self._tail))
            if tuple(self._wire.frame()) != ACK:
                raise AudioFileError('Audio transfer start was not confirmed with the measured acknowledgement.')
        except Exception:
            self._close()
            raise
        return self

    def progress(self):
        """-1 (error 12) once stopped; upload percentage; 0 for downloads (measured)."""
        if self._stopped:
            self.last_error = SDK_ORDER_ERROR
            return -1
        if self.kind == 'upload':
            return progress_percent(self.sent_bytes, len(self._data))
        return 0

    def run(self):
        if self._wire is None:
            raise AudioFileError('Audio transfer is not active.', sdk_error=SDK_ORDER_ERROR)
        try:
            return self._upload() if self.kind == 'upload' else self._download()
        finally:
            self._close()

    def _block(self):
        size, kind = struct.unpack('!2I', self._wire.read(8))
        if not 8 <= size <= 8 + 65536:
            raise AudioFileError('Unmeasured audio transfer block size.', sent_bytes=self.sent_bytes)
        return kind, self._wire.read(size - 8)

    def _upload(self):
        while self._chunks:
            kind, payload = self._block()
            if kind != UPLOAD_READY or len(payload) not in (0, 4):
                raise AudioFileError('Device message outside the measured upload flow: upload stopped.',
                                     sent_bytes=self.sent_bytes)
            chunk = self._chunks.pop(0)
            self._wire.send(chunk)  # no retry: a failure leaves the prompt state unknown
            self.sent_bytes += len(chunk) - 4
        self.end = 'all_chunks_sent'
        return {'sent_bytes': self.sent_bytes, 'progress': self.progress(), 'device_confirmation': None,
                'end': self.end}

    def _download(self):
        from localcamhub_app.cameras.hikvision import camera_native as native
        try:
            while True:
                kind, payload = self._block()
                if kind != DOWNLOAD_DATA:
                    if not self.received:
                        raise AudioFileError('Device message outside the measured download flow.')
                    self.end = 'device_block_kind_%d' % kind
                    break
                if len(self.received) + len(payload) > self._max_bytes:
                    raise AudioFileError('Downloaded audio exceeds the bound.')
                self.received.extend(payload)
        except native.NativeNetworkError:
            if not self.received:
                raise
            self.end = 'connection_ended'
        return {'data': bytes(self.received), 'end': self.end, 'complete_confirmed': False}

    def _close(self):
        context, self._context, self._wire = self._context, None, None
        if context is not None:
            context.__exit__(None, None, None)

    def stop(self):
        """StopAudioOperate: close the connection, no packet. TRUE once, then error 12."""
        if self._stopped:
            self.last_error = SDK_ORDER_ERROR
            return False
        self._stopped = True
        self._close()
        return True


def start_upload(*args, _allow_write=False, **kwargs):
    """start_upload(device, audio_num, wave_bytes, *, _allow_write=True, idle=10) -> AudioTransfer.

    NET_DVR_StartUploadAudio equivalent (type 0 = WAVE). It replaces a camera prompt,
    so ``_allow_write=True`` is required and checked before any other argument."""
    if _allow_write is not True:
        raise AudioFileError('Audio prompt upload is disabled: it replaces a camera prompt.')
    return _start_upload(*args, **kwargs)


def _start_upload(device, audio_num, wave_bytes, audio_type=0, *, idle=10):
    tail = upload_request(audio_num, wave_bytes, audio_type)
    return AudioTransfer(device, 'upload', tail, data=bytes(wave_bytes), idle=idle).start()


def start_download(device, audio_num, *, idle=10, max_bytes=MAX_DOWNLOAD_BYTES):
    """NET_DVR_StartDownloadAudio equivalent (read-class); returns an AudioTransfer."""
    if type(max_bytes) is not int or not 1 <= max_bytes <= MAX_DOWNLOAD_BYTES:
        raise AudioFileError('Download bound outside 1..16 MiB.')
    return AudioTransfer(device, 'download', download_request(audio_num), idle=idle, max_bytes=max_bytes).start()
