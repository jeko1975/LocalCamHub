# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Private native live preview, key frame and device JPEG over the port-8000 protocol (no SDK).

NOT used by the application. The live view uses the cameras' own RTSP streams
through MediaMTX and the browser (camera_feeds.py, video_engine.py), without any
vendor SDK; nothing here changes that path. No HTTP route or worker input
imports this module. Callers own authorization and the authenticated
camera_native.Session (``command()``, ``host``, ``deadline``, ``stop``).

Python analogs of the HCNetSDK preview family:

* ``real_play`` (NET_DVR_RealPlay_V40) and ``real_play_v30`` (RealPlay/RealPlay_V30,
  legacy NET_DVR_CLIENTINFO link word): one TCP stream for channel + stream type
  (main/sub/third); data callback (SetRealDataCallBack(Ex)), elementary-stream
  callback (SetESRealPlayCallBack, MPEG-PS demux in camera_native_preview_client),
  bounded raw file (SaveRealData), ``RealPlay.stop`` (StopRealPlay).
* ``make_key_frame`` (MakeKeyFrame / MakeKeyFrameSub), behind ``_allow_control=True``.
* ``capture_jpeg`` / ``capture_jpeg_file`` (CaptureJPEGPicture_NEW / CaptureJPEGPicture)
  with NET_DVR_JPEGPARA size/quality: an alternative to the ONVIF/HTTP path of
  camera_snapshot.

Wire forms compared byte for byte (command word, size, tail, bytes 30:32) with
HCNetSDK V6.1.9.4 on a synthetic loopback peer, 2026-11-27
(tools/preview_sdk_capture.py -> test_preview_sdk_capture_fixtures.json):

* OPEN 0x30000 (TCP; the SDK uses 0x30001 for UDP, not implemented here), tail
  channel BE32, stream type BE32, then 00 <passback record> 00 01, then 4 zero bytes;
* while data flows the SDK sends heartbeat 0x30006 with no tail every ~5 s on the
  stream socket; StopRealPlay sends no packet and closes the socket;
* MakeKeyFrame 0x90100 / MakeKeyFrameSub 0x90101, tail channel BE32;
* CaptureJPEGPicture_NEW 0x30009, tail channel BE32, wPicSize BE16, wPicQuality BE16.

What the SDK accepted from the synthetic peer (NOT camera-measured): an OPEN reply
(16, any family word, status 1, 0) followed by raw stream bytes, each recv chunk
handed to the data callback as NET_DVR_STREAMDATA (no system-header callback was
produced for an IMKH prefix, and a late callback got no header replay); key frame
replies with status 1; JPEG replies whose body is returned verbatim. Statuses 0, 2
and 23 and a closed socket made the SDK fail with errors 9, 2, 49 and 9; these
measured values are exposed as ``sdk_error`` on PreviewRefused, nothing else is
mapped. Real camera replies to these commands have not been observed: any other
reply fails closed, nothing is retried after a send.
"""
from dataclasses import dataclass
import math
from pathlib import Path
import socket
import struct
import threading
import time
from localcamhub_app.cameras.hikvision import camera_native as native

STREAM_TYPES = {'main': 0, 'sub': 1, 'third': 2}  # NET_DVR_PREVIEWINFO.dwStreamType
LINK_TCP = 0  # NET_DVR_PREVIEWINFO.dwLinkMode; UDP/multicast/RTP/NPQ are not implemented
LEGACY_SUB_STREAM_BIT = 0x80000000  # NET_DVR_CLIENTINFO.lLinkMode bit 31: sub stream

OPEN_TCP = 0x30000
OPEN_UDP = 0x30001  # observed for dwLinkMode=1; never sent by this module
HEARTBEAT = 0x30006
HEARTBEAT_SECONDS = 5.0
JPEG_COMMAND = 0x30009
KEYFRAME_MAIN = 0x90100
KEYFRAME_SUB = 0x90101

# dwDataType of the SDK real-data callback (fRealDataCallBack_V30). Only STREAMDATA
# was produced by the SDK on the bench; SYSHEAD is listed for reference only.
NET_DVR_SYSHEAD = 1
NET_DVR_STREAMDATA = 2
IMKH_SIZE = 40

# SDK errors measured on the bench for synthetic refusals (status word / closed socket).
MEASURED_SDK_ERRORS = {0: 9, 2: 2, 23: 49, 'closed': 9}
JPEG_UNSUPPORTED_STATUS, JPEG_UNSUPPORTED_ERROR = 13, 23  # 0x30009 only (CaptureJPEGPicture / _NEW)

MAX_PREVIEW_SECONDS = 24 * 3600
DEFAULT_SAVE_BYTES = 512 * 1024 ** 2
MAX_SAVE_BYTES = 4 * 1024 ** 3
MAX_RETAIN_BYTES = 64 * 1024 ** 2
MAX_JPEG_BYTES = 5 * 1024 ** 2
RECV_CHUNK = 64 * 1024


class PreviewError(native.NativeError):
    """Base class of this module's failures."""


class PreviewBlocked(PreviewError):
    """A private gate refused the call before any argument use or I/O."""


class PreviewNotSent(PreviewError):
    """Local validation or connection failure: no request left this process."""


class PreviewUncertain(PreviewError):
    """The request may have left; its outcome is unknown. Never retried."""


class PreviewRefused(PreviewError):
    """A complete reply in a measured refusal form: ``status`` word and the SDK's
    measured ``sdk_error`` for it (None when the SDK was not observed on that status)."""
    def __init__(self, message, status, sdk_error=None):
        super().__init__(message); self.status = status; self.sdk_error = sdk_error


class PreviewStreamError(PreviewError):
    """The stream after a confirmed OPEN failed (network, limits, callback, demux)."""


@dataclass(frozen=True)
class PreviewInfo:
    """The NET_DVR_PREVIEWINFO fields that reach the wire, validated."""
    channel: int
    stream_type: int = 0
    link_mode: int = LINK_TCP
    passback_record: int = 0

    def __post_init__(self):
        _channel(self.channel); object.__setattr__(self, 'stream_type', stream_type(self.stream_type))
        if self.link_mode != LINK_TCP or type(self.link_mode) is not int:
            raise PreviewNotSent('Solo il trasporto TCP e disponibile.')
        if type(self.passback_record) is not int or self.passback_record not in (0, 1):
            raise PreviewNotSent('Valore bPassbackRecord non valido.')


def _channel(channel):
    if type(channel) is not int or not 1 <= channel <= 64:
        raise PreviewNotSent('Canale non valido.')
    return channel


def stream_type(value):
    """'main'/'sub'/'third' or the NET_DVR_PREVIEWINFO number 0/1/2."""
    if type(value) is str and value in STREAM_TYPES:
        return STREAM_TYPES[value]
    if type(value) is int and value in STREAM_TYPES.values():
        return value
    raise PreviewNotSent('Tipo di flusso non valido.')


def _limit(value, low, high, message):
    if type(value) not in (int, float) or not math.isfinite(value) or not low <= value <= high:
        raise PreviewNotSent(message)
    return value


def legacy_link(channel, link_mode):
    """NET_DVR_CLIENTINFO (lChannel, lLinkMode) -> PreviewInfo.

    Bit 31 of lLinkMode selects the sub stream (public SDK convention, not observed
    on the wire); the low bits are the transport, of which only TCP (0) is implemented.
    """
    if type(link_mode) is not int or not 0 <= link_mode <= 0xFFFFFFFF:
        raise PreviewNotSent('Modalita di collegamento non valida.')
    if link_mode & 0x7FFFFFFF != LINK_TCP:
        raise PreviewNotSent('Solo il trasporto TCP e disponibile.')
    return PreviewInfo(channel, 1 if link_mode & LEGACY_SUB_STREAM_BIT else 0)


def open_tail(info):
    """SDK-compared OPEN tail (16 bytes)."""
    return struct.pack('!IIBBBBI', info.channel, info.stream_type, 0, info.passback_record, 0, 1, 0)


def open_packet(device, info):
    return device.command(OPEN_TCP, open_tail(info))


def heartbeat_packet(device):
    return device.command(HEARTBEAT)


def keyframe_tail(channel):
    return struct.pack('!I', _channel(channel))


def jpeg_para(pic_size=0xFF, pic_quality=0):
    """NET_DVR_JPEGPARA: wPicSize (0xFF = camera default) and wPicQuality 0 best, 1 better, 2 average."""
    if type(pic_size) is not int or not 0 <= pic_size <= 0xFFFF or type(pic_quality) is not int or pic_quality not in (0, 1, 2):
        raise PreviewNotSent('Parametri JPEG non validi.')
    return pic_size, pic_quality


def jpeg_tail(channel, pic_size=0xFF, pic_quality=0):
    pic_size, pic_quality = jpeg_para(pic_size, pic_quality)
    return struct.pack('!IHH', _channel(channel), pic_size, pic_quality)


class _Closed(Exception):
    pass


def _read(wire, count):
    """Exact read that tells an orderly close (measured SDK error 9) from a timeout."""
    data = bytearray()
    while len(data) < count:
        try:
            wire.check()
        except native.NativeError:
            raise PreviewUncertain('Risposta non ricevuta in tempo.') from None
        try:
            chunk = wire.sock.recv(min(1024 ** 2, count - len(data)))
        except socket.timeout:
            continue
        except OSError:
            raise PreviewUncertain('Lettura della risposta interrotta.') from None
        if not chunk:
            raise _Closed()
        data += chunk; wire.last = time.monotonic()
    return bytes(data)


def _reply_status(header, body):
    """Shared reading of a (size, family, status, returned) reply after a send."""
    size, family, status, returned = header
    if status == 1:
        return
    if not body and size == 16 and status in MEASURED_SDK_ERRORS:
        raise PreviewRefused('Richiesta rifiutata dalla telecamera.', status, MEASURED_SDK_ERRORS[status])
    raise PreviewUncertain('Risposta della telecamera non riconosciuta.')


class RealPlay:
    """Handle of one native preview (the analog of the SDK's lRealHandle).

    Opened synchronously (like bBlocked=1): the constructor returns only after the
    OPEN reply. A reader thread then delivers the raw stream until ``stop()``,
    end of stream, ``max_seconds`` or an error; ``state`` tells which.
    """

    def __init__(self, device, info, *, callback, user, max_seconds, idle_seconds, retain_bytes):
        if not isinstance(info, PreviewInfo):
            raise PreviewNotSent('Parametri di anteprima non validi.')
        self.device = device; self.info = info
        self.max_seconds = _limit(max_seconds, 1, MAX_PREVIEW_SECONDS, 'Durata di anteprima non valida.')
        self.idle_seconds = _limit(idle_seconds, 1, 120, 'Attesa massima di anteprima non valida.')
        self.retain_bytes = int(_limit(retain_bytes, 0, MAX_RETAIN_BYTES, 'Memoria di anteprima non valida.'))
        if callback is not None and not callable(callback):
            raise PreviewNotSent('Funzione di ritorno non valida.')
        self._lock = threading.RLock(); self._stop = threading.Event(); self._send_lock = threading.Lock()
        self._data = (callback, user) if callback else None; self._es = None; self._demuxer = None
        self._save = None; self._retained = bytearray(); self._prefix = bytearray(); self._header_done = False
        self.header = None; self.state = 'opening'; self.error = None; self.received = 0; self.chunks = 0
        self.heartbeats = 0; self.save_written = 0; self.save_truncated = False; self.save_error = None; self.save_path = None
        self._deadline = time.monotonic() + self.max_seconds
        packet = open_packet(device, info)
        try:
            self._wire = native.Wire(device.host, self._deadline, self._stop, idle=self.idle_seconds)
        except native.NativeError:
            raise PreviewNotSent('Collegamento di anteprima non disponibile.') from None
        try:
            self._open(packet)
        except BaseException:
            self._wire.close(); self.state = 'failed'; raise
        self.state = 'playing'
        self._thread = threading.Thread(target=self._run, name='native-preview', daemon=True); self._thread.start()

    def _open(self, packet):
        try:
            self._wire.send(packet)
        except native.NativeError:
            raise PreviewUncertain('Invio della richiesta di anteprima non confermato.') from None
        try:
            header = struct.unpack('!4I', _read(self._wire, 16))
        except _Closed:
            raise PreviewRefused('La telecamera ha chiuso la richiesta di anteprima.', None, MEASURED_SDK_ERRORS['closed']) from None
        if header[0] != 16:
            # A body after the OPEN reply has not been observed: do not guess where the stream starts.
            raise PreviewUncertain('Risposta di anteprima non riconosciuta.')
        _reply_status(header, b'')

    # -- callbacks and outputs (SetRealDataCallBack(Ex), SetESRealPlayCallBack, SaveRealData) --

    def set_data_callback(self, callback, user=None):
        """callback(handle, data_type, payload, user); None removes it. Later data only,
        as the SDK did on the bench (no header replay)."""
        if callback is not None and not callable(callback):
            raise PreviewNotSent('Funzione di ritorno non valida.')
        with self._lock:
            self._data = (callback, user) if callback else None

    def set_es_callback(self, callback, user=None):
        """callback(handle, EsPacket, user) per PES packet of the received MPEG-PS; None removes it.
        The 40-byte IMKH prefix, when present, is skipped before demuxing."""
        from localcamhub_app.cameras.hikvision.camera_native_preview_client import PsDemuxer
        if callback is not None and not callable(callback):
            raise PreviewNotSent('Funzione di ritorno non valida.')
        with self._lock:
            self._es = (callback, user) if callback else None
            self._demuxer = PsDemuxer() if callback else None

    def save_real_data(self, path, max_bytes=DEFAULT_SAVE_BYTES, *, trans_type=None):
        """Write the raw received stream to a NEW file, bounded (SaveRealData / _V30).

        Only the stream as received is written, from the IMKH header when it was
        received (``trans_type`` must be None: no PS/TS/RTP/MP4 conversion). The file
        must not exist. At the limit saving stops and ``save_truncated`` becomes True.
        On the bench the SDK's own SaveRealData returned FALSE without a play window,
        so this file layout is not SDK-compared.
        """
        if trans_type is not None:
            raise PreviewNotSent('Conversione del formato di salvataggio non disponibile.')
        _limit(max_bytes, 1, MAX_SAVE_BYTES, 'Limite di salvataggio non valido.')
        target = Path(path)
        with self._lock:
            if self._save is not None:
                raise PreviewNotSent('Salvataggio gia attivo.')
            try:
                output = target.open('xb')
            except OSError:
                raise PreviewNotSent('File di salvataggio non disponibile.') from None
            self._save = [output, int(max_bytes)]; self.save_written = 0; self.save_truncated = False
            self.save_error = None; self.save_path = target
            if self.header is not None:
                self._write(self.header)
        return target

    def stop_save_real_data(self):
        with self._lock:
            if self._save is not None:
                output, _ = self._save; self._save = None
                try:
                    output.close()
                except OSError:
                    self.save_error = 'close'
        return self.save_written

    def retained(self):
        """IMKH header (when received) + most recent stream bytes, for client-side frame capture."""
        with self._lock:
            return (self.header or b'') + bytes(self._retained)

    def _write(self, data):
        output, limit = self._save
        if self.save_written + len(data) > limit:
            self.save_truncated = True; self.stop_save_real_data(); return
        try:
            output.write(data); self.save_written += len(data)
        except OSError:
            self.save_error = 'write'; self.stop_save_real_data()

    def _media(self, chunk):
        """Split off the IMKH header: the first 40 bytes, when the stream starts with IMKH."""
        if self._header_done:
            return chunk
        self._prefix += chunk
        if len(self._prefix) < IMKH_SIZE and b'IMKH'.startswith(bytes(self._prefix[:4])):
            return b''  # cannot decide yet
        prefix = bytes(self._prefix); self._prefix = bytearray(); self._header_done = True
        if prefix[:4] == b'IMKH':
            self.header = prefix[:IMKH_SIZE]; return prefix[IMKH_SIZE:]
        return prefix

    def _deliver(self, chunk):
        with self._lock:
            if self._data:
                callback, user = self._data
                callback(self, NET_DVR_STREAMDATA, chunk, user)
            had_header = self.header is not None
            media = self._media(chunk)
            if self._save is not None:
                if not had_header and self.header is not None:
                    self._write(self.header)
                if media:
                    self._write(media)
            if media and self.retain_bytes:
                self._retained += media
                excess = len(self._retained) - self.retain_bytes
                if excess > 0:
                    del self._retained[:excess]
            if media and self._es:
                callback, user = self._es
                for packet in self._demuxer.feed(media):
                    callback(self, packet, user)

    # -- reader thread --

    def _run(self):
        wire = self._wire; next_heartbeat = time.monotonic() + HEARTBEAT_SECONDS; state = 'ended'
        try:
            while True:
                wire.check()
                # Measured: heartbeats every ~5 s while data flows, none before any data.
                if self.received and time.monotonic() >= next_heartbeat:
                    with self._send_lock:
                        wire.send(heartbeat_packet(self.device))
                    self.heartbeats += 1
                    next_heartbeat = time.monotonic() + HEARTBEAT_SECONDS
                try:
                    chunk = wire.sock.recv(RECV_CHUNK)
                except socket.timeout:
                    continue
                except OSError:
                    raise PreviewStreamError('Lettura del flusso di anteprima interrotta.') from None
                if not chunk:
                    break  # end of stream: the camera closed the socket
                wire.last = time.monotonic(); self.chunks += 1; self.received += len(chunk)
                self._deliver(chunk)
        except native.NativeError as error:
            if self._stop.is_set():
                state = 'stopped'
            elif time.monotonic() >= self._deadline:
                state = 'deadline'
            else:
                state = 'failed'; self.error = error if isinstance(error, PreviewError) else PreviewStreamError(str(error))
        except Exception as error:  # a caller callback or the demuxer failed: stop, keep the cause
            state = 'failed'; self.error = error
        finally:
            wire.close(); self.stop_save_real_data()
            self.state = state

    def send_control(self, packet):
        """Send one request on the preview socket, as the SDK's PTZ *_EX(lRealHandle) calls do.

        Measured on the bench (tools/ptz_sdk_capture_extended.py): the SDK sends the
        request on the stream socket and returns TRUE at once, without reading a reply;
        reply bytes, if any, reach the data callback like stream bytes. Nothing is
        retried; a failed send is uncertain (part of the packet may have left).
        """
        if type(packet) is not bytes or not 16 <= len(packet) <= 4096:
            raise PreviewNotSent('Richiesta non valida.')
        with self._send_lock:
            if self.state != 'playing' or self._stop.is_set():
                raise PreviewNotSent('Anteprima non attiva: nessun comando inviato.')
            if self._wire.sock is None:
                raise PreviewNotSent('Anteprima chiusa: nessun comando inviato.')
            try:
                self._wire.send(packet)
            except (native.NativeError, OSError, AttributeError):
                raise PreviewUncertain('Invio sul canale di anteprima non confermato.') from None

    def stop(self, timeout=5):
        """StopRealPlay analog: no packet is sent (as measured), the socket is closed."""
        self._stop.set()
        if threading.current_thread() is not self._thread:
            self._thread.join(timeout)
        self.stop_save_real_data()
        return self.state

    def wait(self, timeout=None):
        self._thread.join(timeout)
        return self.state

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.stop()


def real_play(device, channel, stream='main', *, passback_record=0, callback=None, user=None,
              max_seconds=300, idle_seconds=10, retain_bytes=4 * 1024 ** 2):
    """NET_DVR_RealPlay_V40 analog (TCP only) on a caller-owned authenticated session."""
    return RealPlay(device, PreviewInfo(channel, stream, LINK_TCP, passback_record), callback=callback, user=user,
                    max_seconds=max_seconds, idle_seconds=idle_seconds, retain_bytes=retain_bytes)


def real_play_v30(device, channel, link_mode, *, callback=None, user=None, max_seconds=300, idle_seconds=10,
                  retain_bytes=4 * 1024 ** 2):
    """NET_DVR_RealPlay / RealPlay_V30 analog: legacy NET_DVR_CLIENTINFO link word."""
    return RealPlay(device, legacy_link(channel, link_mode), callback=callback, user=user, max_seconds=max_seconds,
                    idle_seconds=idle_seconds, retain_bytes=retain_bytes)


# -- one-shot exchanges (key frame, JPEG) --

def _exchange(device, packet, timeout_seconds, max_body):
    _limit(timeout_seconds, .1, 30, 'Limite temporale non valido.')
    deadline = time.monotonic() + timeout_seconds
    try:
        wire = native.Wire(device.host, min(device.deadline, deadline), device.stop, idle=timeout_seconds)
    except native.NativeError:
        raise PreviewNotSent('Collegamento alla telecamera non disponibile.') from None
    try:
        try:
            wire.send(packet)
        except native.NativeError:
            raise PreviewUncertain('Invio non confermato.') from None
        try:
            words = struct.unpack('!4I', _read(wire, 16))
        except _Closed:
            raise PreviewRefused('La telecamera ha chiuso la richiesta.', None, MEASURED_SDK_ERRORS['closed']) from None
        if not 16 <= words[0] <= 16 + max_body:
            raise PreviewUncertain('Risposta oltre il limite.')
        try:
            body = _read(wire, words[0] - 16)
        except _Closed:
            raise PreviewUncertain('Risposta troncata dalla telecamera.') from None
        return words, body
    finally:
        wire.close()


def make_key_frame(device, channel, *, sub=False, timeout_seconds=5, _allow_control=False):
    """MakeKeyFrame (sub=False) / MakeKeyFrameSub (sub=True). Sent once, never retried."""
    if _allow_control is not True:
        raise PreviewBlocked('Richiesta di fotogramma chiave bloccata senza _allow_control=True.')
    if type(sub) is not bool:
        raise PreviewNotSent('Flusso del fotogramma chiave non valido.')
    packet = device.command(KEYFRAME_SUB if sub else KEYFRAME_MAIN, keyframe_tail(channel))
    words, body = _exchange(device, packet, timeout_seconds, 0)
    _reply_status(words, body)
    return True


def _decoded_jpeg(data):
    from localcamhub_app.cameras import camera_snapshot
    from localcamhub_app.cameras.sd_recordings import RecordingError
    try:
        return camera_snapshot.jpeg(data)
    except RecordingError:
        # Unlike the SDK, which returns any body verbatim (an empty one too), only a
        # fully decodable JPEG is accepted.
        raise PreviewUncertain('Immagine JPEG non riconosciuta.') from None


def capture_jpeg(device, channel, pic_size=0xFF, pic_quality=0, *, timeout_seconds=8):
    """CaptureJPEGPicture_NEW analog: a fully decoded JPEG in memory, never written to disk."""
    packet = device.command(JPEG_COMMAND, jpeg_tail(channel, pic_size, pic_quality))
    words, body = _exchange(device, packet, timeout_seconds, MAX_JPEG_BYTES)
    if words[2] == JPEG_UNSUPPORTED_STATUS:
        # Measured for CaptureJPEGPicture and _NEW (tools/rest_functions_sdk_capture.py section
        # 'file_outputs'): status 13 -> SDK error 23, with or without a body.
        raise PreviewRefused('Cattura JPEG non supportata dalla telecamera.', JPEG_UNSUPPORTED_STATUS, JPEG_UNSUPPORTED_ERROR)
    _reply_status(words, body)
    return _decoded_jpeg(body)


def capture_jpeg_file(device, channel, path, pic_size=0xFF, pic_quality=0, *, timeout_seconds=8):
    """CaptureJPEGPicture analog: same capture, written to a NEW file (never overwrites)."""
    target = Path(path)
    if target.exists():
        raise PreviewNotSent('Il file di destinazione esiste gia.')
    data = capture_jpeg(device, channel, pic_size, pic_quality, timeout_seconds=timeout_seconds)
    try:
        with target.open('xb') as output:
            output.write(data)
    except OSError:
        raise PreviewNotSent('File JPEG non scrivibile.') from None
    return target
