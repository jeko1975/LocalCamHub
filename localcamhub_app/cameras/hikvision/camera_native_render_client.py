# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Client-side Python equivalents of the HCNetSDK PlayCtrl/sound functions (no SDK, no device).

These SDK functions act only inside the PC that runs the SDK (decoder, window, sound
card): none of them sends anything to the camera. The application itself plays live
video and audio in the browser; this module offers the same *decisions* in Python for
native preview/playback handles, without a window or a sound card:

* sound (NET_DVR_OpenSound / CloseSound / OpenSoundShare / CloseSoundShare / Volume /
  SetAudioMode): ``SoundMixer`` decodes the G.711 audio PES of each handle's MPEG-PS to
  PCM16 (camera_native_audio) and mixes it according to the mode: exclusive (mode 1, only
  the handle opened with ``open_sound`` is audible) or shared (mode 2, every handle opened
  with ``open_sound_share``). Volume is the SDK's WORD 0..0xFFFF, applied linearly.
  The PCM goes wherever the caller wants (for example a browser over WebSocket).
* picture adjustment (NET_DVR_ClientSetVideoEffect / ClientGetVideoEffect: brightness,
  contrast, saturation, hue 1..10, default 6): stored per handle and turned into an FFmpeg
  ``eq``/``hue`` filter for frame extraction; the visual mapping is ours, not PlayCtrl's.
* draw callbacks (NET_DVR_RigisterDrawFun / RigisterPlayBackDrawFun): ``draw_frame`` calls
  ``callback(handle, ImageDraw, user)`` on a decoded frame (JPEG in, JPEG out) instead of a
  GDI device context on a window.
* decode settings (NET_DVR_SetPlayerBufNumber, NET_DVR_ThrowBFrame): ``DecodeSettings``
  keeps the buffer count and turns B-frame dropping into FFmpeg ``-skip_frame``.
* elementary stream of playback (NET_DVR_SetPlayBackESCallBack) and playback snapshot
  (NET_DVR_PlayBackCaptureFile): ``es_adapter`` wraps a playback ``on_data`` callback with
  the MPEG-PS demuxer; ``capture_playback_file`` writes one decoded frame to a NEW file.
* ``OsdClock`` maps PTS to wall-clock time from an anchor. It is an approximation, NOT
  NET_DVR_GetRealPlayOsdTime/GetPlayBackOsdTime: the Hikvision private time data that
  PlayCtrl reads is not decoded (format not measured).

* windowless calls (GetRealPlayerIndex, GetPlayBackPlayerIndex, GetRealPlayOsdTime,
  GetPlayBackOsdTime, RefreshPlay, RealPlaySurfaceChanged, PlayBackSurfaceChanged,
  RenderPrivateData(Ex)): ``windowless`` returns what the SDK answered on the bench for a
  handle opened without a play window, the only mode the native side has (see WINDOWLESS).
  ``private_data`` extracts the private-stream (0xBD) PES without drawing (not an SDK call).
"""
from __future__ import annotations
from datetime import datetime, timedelta
from io import BytesIO
from pathlib import Path
import array
import subprocess
import threading

from localcamhub_app.cameras.hikvision import camera_native_audio as g711
from localcamhub_app.cameras.hikvision import camera_native_preview_client as client

AUDIO_MODE_EXCLUSIVE, AUDIO_MODE_SHARE = 1, 2
MAX_VOLUME = 0xFFFF
EFFECT_RANGE = (1, 10)
EFFECT_DEFAULT = 6
G711_LAWS = {0x90: 'alaw', 0x91: 'mulaw'}  # PSM stream_type (camera_native_preview_client)
SDK_ERROR_ORDER = 12
SDK_ERROR_PARAMETER = 17


class RenderError(ValueError):
    def __init__(self, message, sdk_error=None):
        super().__init__(message); self.sdk_error = sdk_error


# --- sound ------------------------------------------------------------------------------

class SoundMixer:
    """Exclusive/shared sound selection and volume over decoded PCM16 (8 kHz mono G.711)."""
    def __init__(self):
        self.lock = threading.Lock(); self.mode = AUDIO_MODE_EXCLUSIVE; self.exclusive = None; self.shared = set()
        self.volumes = {}; self.demuxers = {}; self.pending = {}

    def set_audio_mode(self, mode):
        """NET_DVR_SetAudioMode: 1 exclusive, 2 shared. Switching clears the other mode's set."""
        if mode not in (AUDIO_MODE_EXCLUSIVE, AUDIO_MODE_SHARE):
            raise RenderError('Invalid audio mode.', SDK_ERROR_PARAMETER)
        with self.lock:
            self.mode = mode
            if mode == AUDIO_MODE_EXCLUSIVE:
                self.shared.clear()
            else:
                self.exclusive = None
        return True

    def open_sound(self, handle):
        """NET_DVR_OpenSound: this handle becomes the only audible one (exclusive mode)."""
        with self.lock:
            if self.mode != AUDIO_MODE_EXCLUSIVE:
                raise RenderError('Exclusive sound needs audio mode 1.', SDK_ERROR_ORDER)
            self.exclusive = handle
        return True

    def close_sound(self):
        with self.lock:
            if self.exclusive is None:
                raise RenderError('No exclusive sound open.', SDK_ERROR_ORDER)
            self.exclusive = None
        return True

    def open_sound_share(self, handle):
        with self.lock:
            if self.mode != AUDIO_MODE_SHARE:
                raise RenderError('Shared sound needs audio mode 2.', SDK_ERROR_ORDER)
            self.shared.add(handle)
        return True

    def close_sound_share(self, handle):
        with self.lock:
            if handle not in self.shared:
                raise RenderError('Handle not in shared sound.', SDK_ERROR_ORDER)
            self.shared.discard(handle)
        return True

    def volume(self, handle, value):
        """NET_DVR_Volume: WORD 0..0xFFFF per handle (linear gain value/0xFFFF)."""
        if type(value) is not int or not 0 <= value <= MAX_VOLUME:
            raise RenderError('Invalid volume.', SDK_ERROR_PARAMETER)
        with self.lock:
            self.volumes[handle] = value
        return True

    def audible(self):
        with self.lock:
            if self.mode == AUDIO_MODE_EXCLUSIVE:
                return [self.exclusive] if self.exclusive is not None else []
            return sorted(self.shared, key=id)

    def feed(self, handle, ps_bytes):
        """Feed received MPEG-PS bytes of a handle; returns the PCM16 decoded for it (all
        handles are decoded, only audible ones are mixed)."""
        data = bytes(ps_bytes)
        with self.lock:
            first = handle not in self.demuxers
            demuxer = self.demuxers.setdefault(handle, client.PsDemuxer())
        pcm = bytearray()
        for packet in demuxer.feed(client.strip_imkh(data) if first else data):
            law = G711_LAWS.get(packet.stream_type)
            if packet.kind == 'audio' and law:
                pcm += g711.decode_pcm16(packet.payload, law)
        with self.lock:
            self.pending[handle] = self.pending.get(handle, b'') + bytes(pcm)
        return bytes(pcm)

    def mix(self, samples=None):
        """Mix and drain the pending PCM of audible handles (clipped int16 sum)."""
        with self.lock:
            handles = [self.exclusive] if self.mode == AUDIO_MODE_EXCLUSIVE and self.exclusive is not None else \
                list(self.shared) if self.mode == AUDIO_MODE_SHARE else []
            chunks = {h: self.pending.get(h, b'') for h in handles}
            for h in list(self.pending):
                self.pending[h] = b''
            volumes = {h: self.volumes.get(h, MAX_VOLUME) for h in handles}
        length = max((len(c) for c in chunks.values()), default=0) // 2
        if samples is not None:
            length = min(length, samples)
        total = [0] * length
        for handle, chunk in chunks.items():
            values = array.array('h'); values.frombytes(chunk[:2 * min(length, len(chunk) // 2)])
            gain = volumes[handle] / MAX_VOLUME
            for i, value in enumerate(values):
                total[i] += int(value * gain)
        out = array.array('h', (max(-32768, min(32767, value)) for value in total))
        return out.tobytes()


# --- picture adjustment -------------------------------------------------------------------

class VideoEffects:
    """ClientSetVideoEffect/ClientGetVideoEffect per handle (brightness, contrast, saturation, hue 1..10)."""
    def __init__(self):
        self.values = {}

    def set(self, handle, brightness, contrast, saturation, hue):
        for value in (brightness, contrast, saturation, hue):
            if type(value) is not int or not EFFECT_RANGE[0] <= value <= EFFECT_RANGE[1]:
                raise RenderError('Video effect values are 1..10.', SDK_ERROR_PARAMETER)
        self.values[handle] = (brightness, contrast, saturation, hue)
        return True

    def get(self, handle):
        return self.values.get(handle, (EFFECT_DEFAULT,) * 4)

    def ffmpeg_filter(self, handle):
        """FFmpeg filter for the stored values (6 = neutral). Our mapping, not PlayCtrl's."""
        brightness, contrast, saturation, hue = self.get(handle)
        return 'eq=brightness=%.2f:contrast=%.2f:saturation=%.2f,hue=h=%d' % (
            (brightness - 6) * 0.1, 1 + (contrast - 6) * 0.15, 1 + (saturation - 6) * 0.2, (hue - 6) * 18)


# --- draw callback ------------------------------------------------------------------------

def draw_frame(jpeg, callback, *, handle=None, user=None):
    """RigisterDrawFun/RigisterPlayBackDrawFun equivalent on one decoded frame.
    ``callback(handle, ImageDraw.Draw, user)`` draws; the result is a new JPEG."""
    from PIL import Image, ImageDraw
    if not callable(callback):
        raise RenderError('Draw callback must be callable.', SDK_ERROR_PARAMETER)
    with Image.open(BytesIO(jpeg)) as source:
        image = source.convert('RGB')
    callback(handle, ImageDraw.Draw(image), user)
    out = BytesIO(); image.save(out, format='JPEG', quality=92)
    return out.getvalue()


# --- decode settings ------------------------------------------------------------------------

class DecodeSettings:
    """SetPlayerBufNumber (frames kept before decode, 1..50) and ThrowBFrame (0 keep all,
    any other value drops B frames: FFmpeg's skip_frame works per frame class)."""
    def __init__(self):
        self.buffers = 15; self.throw_b = 0

    def set_buffer_number(self, number):
        if type(number) is not int or not 1 <= number <= 50:
            raise RenderError('Invalid buffer number.', SDK_ERROR_PARAMETER)
        self.buffers = number
        return True

    def throw_b_frame(self, number):
        if type(number) is not int or not 0 <= number <= 2:
            raise RenderError('Invalid B-frame count.', SDK_ERROR_PARAMETER)
        self.throw_b = number
        return True

    def ffmpeg_arguments(self):
        return ['-skip_frame', 'bidir'] if self.throw_b else []


# --- playback ES and capture -------------------------------------------------------------

def es_adapter(callback, user=None, *, handle=None):
    """Wrap a playback ``on_data(data_type, payload)`` so that ``callback(handle, EsPacket, user)``
    receives PES packets (SetPlayBackESCallBack equivalent; SYSHEAD/IMKH is skipped)."""
    if not callable(callback):
        raise RenderError('ES callback must be callable.', SDK_ERROR_PARAMETER)
    demuxer = client.PsDemuxer()
    def on_data(data_type, payload):
        if data_type == 1 or payload[:4] == b'IMKH':
            return
        for packet in demuxer.feed(payload):
            callback(handle, packet, user)
    return on_data


def capture_playback_file(ffmpeg, stream, path, *, fmt='bmp', _run=subprocess.run):
    """PlayBackCaptureFile equivalent: last decoded frame of the received playback bytes,
    written to a NEW file (BMP like the SDK's default, or JPEG)."""
    target = Path(path)
    if target.exists():
        raise RenderError('Destination file already exists.', SDK_ERROR_PARAMETER)
    data = client.capture_frame(ffmpeg, stream, fmt=fmt, position='last', _run=_run)
    with target.open('xb') as output:
        output.write(data)
    return target


# --- OSD clock (approximation) ---------------------------------------------------------------

class OsdClock:
    """Wall-clock time of a frame from its PTS and one anchor (time of a reference PTS).

    For playback by time the anchor is the requested start and the first PTS; for live,
    the receive time of a frame. This is NOT the camera's OSD time (private time data not
    decoded): it drifts with any gap or clock difference.
    """
    def __init__(self, anchor_time, anchor_pts):
        if type(anchor_time) is not datetime or type(anchor_pts) is not int:
            raise RenderError('Invalid clock anchor.', SDK_ERROR_PARAMETER)
        self.anchor_time = anchor_time; self.anchor_pts = anchor_pts

    def time_of(self, pts):
        if type(pts) is not int:
            raise RenderError('Invalid PTS.', SDK_ERROR_PARAMETER)
        delta = (pts - self.anchor_pts) % (1 << 33)
        if delta > 1 << 32:
            delta -= 1 << 33
        return self.anchor_time + timedelta(microseconds=delta * 1000000 // 90000)


# --- windowless client-render calls ------------------------------------------------------
# Measured on the bench (tools/rest_functions_sdk_capture.py section
# 'client_render_windowless', test_rest_functions_sdk_fixtures.json, 2026-11-27): a TCP
# preview handle and a playback handle opened WITHOUT a play window (hPlayWnd NULL, the only
# mode the native side has), plus an unknown handle. Without a window none of these calls
# reaches PlayCtrl: the SDK answers with the values below and writes no output (the OSD time
# structure stays untouched). With a play window the SDK answers through PlayCtrl instead
# (player index 0, OSD time error 502 for the synthetic stream, RenderPrivateData TRUE):
# that path is not reproduced here.
WINDOWLESS = {  # call -> {handle kind: (SDK return value, SDK error)}
    'NET_DVR_GetRealPlayerIndex': {'preview': (-1, 12), 'playback': (-1, 12), None: (-1, 12)},
    'NET_DVR_GetPlayBackPlayerIndex': {'preview': (-1, 12), 'playback': (-1, 12), None: (-1, 12)},
    'NET_DVR_GetRealPlayOsdTime': {'preview': (0, 12), 'playback': (0, 12), None: (0, 12)},
    'NET_DVR_GetPlayBackOsdTime': {'preview': (0, 12), 'playback': (0, 12), None: (0, 12)},
    'NET_DVR_RefreshPlay': {'preview': (0, 12), 'playback': (0, 12), None: (0, 12)},
    'NET_DVR_RealPlaySurfaceChanged': {'preview': (-1, 12), 'playback': (-1, 12), None: (-1, 12)},
    'NET_DVR_PlayBackSurfaceChanged': {'preview': (-1, 12), 'playback': (0, 0), None: (-1, 12)},
    'NET_DVR_RenderPrivateData': {'preview': (0, 12), 'playback': (0, 12), None: (0, 12)},
    'NET_DVR_RenderPrivateDataEx': {'preview': (0, 12), 'playback': (0, 12), None: (0, 12)},
}
HANDLE_KINDS = ('preview', 'playback', None)


def windowless(name, handle_kind):
    """(return value, SDK error) of a client-render call on a native handle: ``handle_kind``
    is 'preview' (native live handle), 'playback' (native playback handle) or None (no such
    handle). No window exists natively, so this is the SDK's measured windowless answer."""
    table = WINDOWLESS.get(name)
    if table is None:
        raise RenderError('Funzione di rendering non misurata.', SDK_ERROR_PARAMETER)
    if handle_kind not in HANDLE_KINDS:
        raise RenderError('Tipo di handle non valido.', SDK_ERROR_PARAMETER)
    return table[handle_kind]


def get_real_player_index(handle_kind):
    return windowless('NET_DVR_GetRealPlayerIndex', handle_kind)


def get_playback_player_index(handle_kind):
    return windowless('NET_DVR_GetPlayBackPlayerIndex', handle_kind)


def get_real_play_osd_time(handle_kind):
    """No output is written (the SDK left the NET_DVR_TIME untouched). For a frame time use
    ``OsdClock`` (PTS-anchored approximation)."""
    return windowless('NET_DVR_GetRealPlayOsdTime', handle_kind)


def get_playback_osd_time(handle_kind):
    return windowless('NET_DVR_GetPlayBackOsdTime', handle_kind)


def refresh_play(handle_kind):
    return windowless('NET_DVR_RefreshPlay', handle_kind)


def real_play_surface_changed(handle_kind, window=None):
    return windowless('NET_DVR_RealPlaySurfaceChanged', handle_kind)  # same answer with or without a window handle


def playback_surface_changed(handle_kind, window=None):
    return windowless('NET_DVR_PlayBackSurfaceChanged', handle_kind)


def render_private_data(handle_kind, intel_type=None, enable=None):
    return windowless('NET_DVR_RenderPrivateData', handle_kind)


def render_private_data_ex(handle_kind, intel_type=None, sub_type=None, enable=None):
    return windowless('NET_DVR_RenderPrivateDataEx', handle_kind)


def private_data(chunks):
    """NOT an SDK function: the private-stream-1 (0xBD) PES packets of an MPEG-PS stream,
    as (PTS or None, payload bytes), extracted without drawing anything. This is where the
    intelligent/private data that RenderPrivateData would overlay travels; its content
    format is not decoded."""
    from localcamhub_app.cameras.hikvision import camera_native_stream_remux as remux
    parser = remux.PsParser(); out = []
    for chunk in chunks:
        out.extend((pes.pts, pes.payload) for pes in parser.feed(chunk) if pes.stream_id == remux.PRIVATE_1)
    return out
