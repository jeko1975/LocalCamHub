# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""SDK-shaped facade for the 29 HCNetSDK PTZ functions; private, never selected by production.

Wire forms were captured from the original HCNetSDK V6.1.9.4 on a loopback fake device
with synthetic inputs (tools/ptz_sdk_capture.py, test_native_ptz_sdk_contract.py). The
camera side was NOT observed for any function added here: replies of another shape are
refused and no SDK error code is imitated. See docs/integration/ptz.md.

* ``*_Other(channel, ...)`` and the other user/channel functions: native requests equal
  to the SDK ones (tail, size, command word, family, channel at 30:32).
* handle variants (no suffix) and ``*_EX(lRealHandle, ...)``: ``open_preview_handle``
  opens a native preview (camera_native_preview, the RealPlay_V40 analog) and returns
  its lRealHandle. Measured with a live preview on the fake device
  (tools/ptz_sdk_capture_extended.py): the plain variant sends the _Other request for
  the preview's channel on a new connection; the _EX variant sends the same request on
  the preview socket, returns at once and reads no reply. A stopped preview is an
  invalid handle (the SDK: error 12, no traffic).

Safety rules kept from camera_native_ptz: every motion, lens action, transparent PTZ
code, 3D zoom and PTZ-control acquisition needs ``_allow_motion=True``; writes need
``_allow_write=True``; stop commands (dwStop=1, STOP_SEQ 38, STOP_CRUISE 44,
STO_MEM_CRUISE 35) stay available without it and use the bounded emergency socket;
a start never leaves motion running: dwStop=0 becomes a bounded pulse followed by stop,
RUN_SEQ/RUN_CRUISE a bounded run (deliberate deviation: the SDK keeps moving until
stopped). Arguments the SDK forwards unchecked (unknown commands, speed 0/8, preset
0/301, 3D rectangle outside 0..255) are refused locally. Nothing is ever retried after
an uncertain send except the stop.
"""
import hashlib
import itertools
import struct
import threading
import time
from localcamhub_app.cameras.hikvision import camera_native as native
from localcamhub_app.cameras.hikvision import camera_native_preview as preview
from localcamhub_app.cameras.hikvision import camera_native_ptz as ptz
from localcamhub_app.cameras.hikvision import camera_native_ptz_config as config
from localcamhub_app.cameras.hikvision import camera_native_ptz_struct as layouts
from localcamhub_app.cameras.hikvision.camera_native_ptz_config import WireNotMeasured, PtzWriteBlocked, PtzWriteOutcome  # noqa: F401 (re-export)
from localcamhub_app.cameras.sd_recordings import RecordingError

TRANS_PTZ_MAX = 256
TRANS_PTZ = 0x30601
TRANS_PTZ_WORD = 2  # constant first tail word in every SDK capture (meaning not documented)
SEL_ZOOM_IN = 0x30290
GET_PTZ_CTRL = 0x30201
FOCUS_ONE_PUSH = 0x113003
RESET_LENS = 0x113004
GET_PTZ_CRUISE = 0x30210
GET_PTZ_PROTOCOL = 0x111080
GET_PTZ_PROTOCOL_EX = 0x4055D
PROTOCOL_WIRE = 4008
GET_PTZ_POSITION = 0x100091
SET_PTZ_POSITION = 0x100090


class HandleError(RecordingError):
    """Unknown, closed or invalid preview handle: nothing was sent."""


def _stop_flag(value):
    if type(value) is not int or value not in (0, 1):
        raise ValueError('dwStop deve valere 0 o 1.')
    return value


def _structure(check, values):
    try:
        return check(values)
    except layouts.StructError as error:
        raise ValueError(str(error)) from None


# Built-in PTZ decoder protocol table that the original SDK returns from plain
# NET_DVR_GetPTZProtocol when the camera answers the request with wire status 13 and
# no payload (measured on the loopback bench 2026-11-27, after C6N/H8c/C90 physical
# reads all answered that way). Entry i has dwType i; the SDK writes dwSize, these
# entries and dwPtzNum, and leaves the remaining entries and byRes as the caller had
# them (zero here). The _Ex variant fails with SDK error 23 on the same reply.
SDK_DEFAULT_PROTOCOL_NAMES = (
    'YOULI', 'LILIN_1016', 'LILIN_820', 'PELCO_P', 'DM_DynaColor', 'HD600', 'JC4116', 'PELCO_DWX',
    'PELCO_D', 'VCOM_VC_2000', 'NETSTREAMER', 'SAE_YAAN', 'SAMSUNG', 'Kalatel_312', 'CELOTEX',
    'TLPELCO_P', 'TL_HHX2000', 'BBV', 'RM110', 'KC3360S', 'ACES', 'ALSON', 'INV3609HD', 'HOWELL',
    'TC_PELCO_P', 'TC_PELCO_D', 'AUTO_M', 'AUTO_H', 'ANTEN', 'CHANGLIN', 'DELTADOME', 'XYM_12',
    'ADR8060', 'EVI_D30', 'Demo_Speed', 'DM_PELCO_D', 'ST_832', 'LC_D2104', 'HUNTER', 'A01',
    'TECHWIN', 'WEIHAN', 'LG', 'D_MAX', 'PANASONIC', 'KTD_348', 'INFINOVA', 'PIH_7625', 'LCU',
    'DENNARD_DOME', 'PHLIPS', 'SAMPLE', 'PLD', 'PARCO', 'HY', 'NAIJIE', 'CAT_KING', 'YH_06',
    'SP9096X', 'M_PANEL', 'M_MV2050', 'SAE_QUICK', 'PEARMAIN', 'NKO8G', 'DH_CC440',
    'TX_CONTROL_232', 'VCL_SPEED_DOME', 'ST_2C160', 'TDWY', 'TWHC', 'USNT', 'KLT_NVD2200PS',
    'VIDO_B01', 'LG_MULTIX', 'ENKEL', 'YT_PELCOD', 'HIKVISION', 'PE60', 'LiAo', 'NK16', 'DaLi',
    'HN_4304', 'VIDEOTEC', 'HNDCB', 'Lion_2007', 'LG_LVC_C372', 'Gold_Video', 'NVD1600PS',
    'TC615P', 'NANWANG', 'NANWANG_1602', 'SieMens', 'WVCS850', 'PHLIPS_2', 'PHLIPS_3', 'AD',
    'TYCO_AD', 'VICON', 'TKC676', 'YAAN_NEW', 'DL_NVS_1Z', 'I3_Z1200', 'I3_Z2200',
)
STATUS_NOT_SUPPORTED = 13


def default_protocol_abi():
    """NET_DVR_PTZCFG as the SDK fills it from its built-in table (see above)."""
    out = bytearray(layouts.PTZCFG.size)
    struct.pack_into('<I', out, 0, layouts.PTZCFG.size)
    for index, name in enumerate(SDK_DEFAULT_PROTOCOL_NAMES):
        offset = 4 + index * 20
        struct.pack_into('<I', out, offset, index); out[offset + 4:offset + 20] = name.encode('ascii').ljust(16, b'\0')
    struct.pack_into('<I', out, 4 + layouts.PTZ_PROTOCOL_NUM * 20, len(SDK_DEFAULT_PROTOCOL_NAMES))
    return bytes(out)


def protocol_abi(data, *, extended):
    """GetPTZProtocol(_Ex) reply -> NET_DVR_PTZCFG ABI bytes, as measured on the SDK.

    Both replies are 4008 bytes with a BE32 size word. Plain: 200 entries then
    dwPtzNum. _Ex: dwPtzNum first, then the entries. byRes stays zero (the SDK leaves
    the caller's bytes there for the plain variant and zeroes them for _Ex).
    """
    if len(data) != PROTOCOL_WIRE or struct.unpack_from('!I', data)[0] != PROTOCOL_WIRE:
        raise layouts.StructError('Unmeasured PTZ protocol reply.')
    if extended:
        # _Ex copies only dwPtzNum entries and zeroes the rest; with dwPtzNum > 200 the
        # SDK output is not a coherent structure, so that reply is refused.
        count = struct.unpack_from('!I', data, 4)[0]
        if count > layouts.PTZ_PROTOCOL_NUM:
            raise layouts.StructError('Unmeasured PTZ protocol count.')
        entries = data[8:8 + count * layouts.PTZ_PROTOCOL.size].ljust(layouts.PTZ_PROTOCOL_NUM * layouts.PTZ_PROTOCOL.size, bytes(1))
        body = entries + data[4:8]
    else:
        body = data[4:]
    return layouts.PTZCFG.from_wire(struct.pack('!I', layouts.PTZCFG.size) + body + bytes(8))


def position_tail(channel, position_id):
    # The SDK sends the position id as one byte followed by three zero bytes and rejects
    # 258 locally (error 17); 1..255 is what the captures cover.
    return struct.pack('!I', ptz.channel_number(channel)) + bytes((ptz.integer(position_id, 1, 255), 0, 0, 0))


class PtzApi:
    def __init__(self, device, *, _allow_motion=False, _allow_write=False):
        self.device = device; self.allow_motion = _allow_motion is True; self.allow_write = _allow_write is True
        self.ptz = ptz.PTZ(device, _allow_motion=self.allow_motion)
        self._handles = {}; self._lock = threading.Lock(); self._next = itertools.count(0)

    # Preview handles (lRealHandle): a live native preview, as NET_DVR_RealPlay_V40 returns.
    def open_preview_handle(self, channel, stream='main', **options):
        """NET_DVR_RealPlay_V40 analog: opens a native TCP preview (camera_native_preview)
        and returns its lRealHandle. ``options`` go to camera_native_preview.real_play."""
        ptz.channel_number(channel)
        play = preview.real_play(self.device, channel, stream, **options)
        return self._register(play, True)

    def attach_preview_handle(self, play):
        """Register a caller-owned camera_native_preview.RealPlay; the caller keeps stopping it."""
        if not isinstance(play, preview.RealPlay) or play.device is not self.device:
            raise HandleError('Anteprima non valida per questa sessione.')
        return self._register(play, False)

    def _register(self, play, owned):
        with self._lock:
            handle = next(self._next); self._handles[handle] = (play, owned)
        return handle

    def close_preview_handle(self, handle):
        """NET_DVR_StopRealPlay analog for handles opened here (attached previews stay open)."""
        with self._lock:
            found = self._handles.pop(handle, None) if type(handle) is int else None
        if found is None:
            raise HandleError('Handle di anteprima sconosciuto.')
        play, owned = found
        if owned:
            play.stop()

    def preview_of(self, handle):
        """The live preview behind ``handle``; a stopped preview is an invalid handle (the SDK:
        error 12 without traffic, measured after StopRealPlay)."""
        if type(handle) is not int:
            raise HandleError('Handle di anteprima non valido.')
        with self._lock:
            found = self._handles.get(handle)
        if found is None or found[0].state != 'playing':
            raise HandleError('Handle di anteprima sconosciuto o chiuso.')
        return found[0]

    def channel_of(self, handle):
        return self.preview_of(handle).info.channel

    def _require_motion(self):
        if not self.allow_motion:
            raise RecordingError('Comandi PTZ candidati disabilitati: manca una verifica fisica completa.')

    def _actuate(self, number, body, channel=None):
        """One send, never retried; an ACK is status 1, size 16, no data and fourth word 0
        or 5 (the original SDK accepts 5 for PTZ, bench 2026-11-27). Reset if unanswered."""
        state = config._send_once(self.device, config.request(self.device, number, body, channel),
                                  fourth_words=native.ACK_FOURTH_WORDS, reset=True)
        if state == 'not_sent':
            raise RecordingError('Collegamento non disponibile: nessun comando inviato.')
        if state != 'accepted':
            raise RecordingError('Comando PTZ inviato senza conferma: verificarne lo stato prima di riprovare.')
        return {'acknowledged': True, 'physical_completion_verified': False}

    def _read_status(self, number, body, channel=None):
        with self.device.wire() as wire:
            wire.send(config.request(self.device, number, body, channel)); _, status, returned, data = wire.frame()
        if returned != 0:
            raise RecordingError('Risposta PTZ non riconosciuta: nessun valore letto.')
        return status, data

    def _read(self, number, body, size, channel=None):
        with self.device.wire() as wire:
            wire.send(config.request(self.device, number, body, channel)); _, status, returned, data = wire.frame()
        config.check_reply(status, returned, data, size)
        return data

    # Movement (wire 0x30200/0x30203, camera_native_ptz).
    def ptz_control_other(self, channel, command, stop, *, duration=.2):
        return self._control(channel, command, stop, None, duration)

    def ptz_control_with_speed_other(self, channel, command, stop, speed, *, duration=.2):
        ptz.integer(speed, 1, 7)
        return self._control(channel, command, stop, speed, duration)

    def _control(self, channel, command, stop, speed, duration):
        ptz.move_payload(channel, command, False, speed)
        if _stop_flag(stop):
            return self.ptz.stop(channel, command, speed)
        return self.ptz.pulse(channel, command, speed, duration)

    def ptz_preset_other(self, channel, command, index):
        return self.ptz.preset(channel, command, index)

    def ptz_cruise_other(self, channel, command, route, point, value, *, duration=.2):
        if command == 37:
            ptz.cruise_payload(channel, 37, route, point, value)
            return self.ptz.cruise(channel, route, duration)
        return self.ptz.configure_cruise(channel, command, route, point, value)

    def ptz_track_other(self, channel, command, *, duration=.2):
        if command == 36:
            ptz.track_payload(channel, 36)
            return self.ptz.track(channel, duration)
        return self.ptz.configure_track(channel, command)

    # Handle variants, measured with a live preview on the bench:
    # * NET_DVR_X(lRealHandle, ...): the preview's channel, the same request as
    #   NET_DVR_X_Other on a NEW connection, reply read as for _Other;
    # * NET_DVR_X_EX(lRealHandle, ...): the same request on the PREVIEW socket; the SDK
    #   returns TRUE at once and never reads a reply (reply bytes reach the data callback).
    def ptz_control(self, handle, command, stop, *, duration=.2):
        return self.ptz_control_other(self.channel_of(handle), command, stop, duration=duration)

    def ptz_control_with_speed(self, handle, command, stop, speed, *, duration=.2):
        return self.ptz_control_with_speed_other(self.channel_of(handle), command, stop, speed, duration=duration)

    def ptz_preset(self, handle, command, index):
        return self.ptz_preset_other(self.channel_of(handle), command, index)

    def ptz_cruise(self, handle, command, route, point, value, *, duration=.2):
        return self.ptz_cruise_other(self.channel_of(handle), command, route, point, value, duration=duration)

    def ptz_track(self, handle, command, *, duration=.2):
        return self.ptz_track_other(self.channel_of(handle), command, duration=duration)

    def _stream_send(self, play, payload):
        """One request on the preview socket (SDK _EX form); no reply is read, never retried."""
        number, body = payload
        try:
            play.send_control(self.device.command(number, body))
        except preview.PreviewNotSent:
            raise HandleError('Anteprima non attiva: nessun comando inviato.') from None
        except preview.PreviewUncertain:
            raise RecordingError('Comando PTZ inviato senza conferma: verificarne lo stato prima di riprovare.') from None
        return {'sent_on_preview_socket': True, 'acknowledged': False, 'physical_completion_verified': False}

    def _stream_bounded(self, play, channel, start, stop, halt, duration):
        """A start on the preview socket never keeps moving: after ``duration`` the stop goes
        on the preview socket (SDK form) and is then confirmed on the independent emergency
        socket with the _Other stop (``halt``), because a preview-socket send has no reply."""
        ptz.duration_seconds(duration); self._require_motion()
        if self.device.deadline - time.monotonic() < 4:
            raise RecordingError('Ricollegare la telecamera prima di muovere.')
        try:
            self._stream_send(play, start); time.sleep(duration)
        finally:
            try:
                self._stream_send(play, stop)
            except (RecordingError, native.NativeError):
                pass
            halt()
        return {'sent_on_preview_socket': True, 'acknowledged': False, 'stop_acknowledged': True,
                'physical_completion_verified': False}

    def ptz_control_ex(self, handle, command, stop, *, duration=.2):
        return self._control_ex(handle, command, stop, None, duration)

    def ptz_control_with_speed_ex(self, handle, command, stop, speed, *, duration=.2):
        ptz.integer(speed, 1, 7)
        return self._control_ex(handle, command, stop, speed, duration)

    def _control_ex(self, handle, command, stop, speed, duration):
        if stop != 1:
            self._require_motion()
        play = self.preview_of(handle); channel = play.info.channel
        ptz.move_payload(channel, command, False, speed)
        if _stop_flag(stop):
            return self._stream_send(play, ptz.move_payload(channel, command, True, speed))
        return self._stream_bounded(play, channel, ptz.move_payload(channel, command, False, speed),
                                    ptz.move_payload(channel, command, True, speed),
                                    lambda: self.ptz.stop(channel, command, speed), duration)

    def ptz_preset_ex(self, handle, command, index):
        self._require_motion()
        play = self.preview_of(handle); payload = ptz.preset_payload(play.info.channel, command, index)
        return self._stream_send(play, payload)

    def ptz_cruise_ex(self, handle, command, route, point, value, *, duration=.2):
        if command != 38:
            self._require_motion()
        play = self.preview_of(handle); channel = play.info.channel
        payload = ptz.cruise_payload(channel, command, route, point, value)
        if command == 37:
            stop = ptz.cruise_payload(channel, 38, route, 0, 0)
            return self._stream_bounded(play, channel, payload, stop, lambda: self.ptz._halt(stop), duration)
        return self._stream_send(play, payload)

    def ptz_track_ex(self, handle, command, *, duration=.2):
        if command not in (35, 44):
            self._require_motion()
        play = self.preview_of(handle); channel = play.info.channel
        payload = ptz.track_payload(channel, command)
        if command == 36:
            stop = ptz.track_payload(channel, 44)
            return self._stream_bounded(play, channel, payload, stop, lambda: self.ptz._halt(stop), duration)
        return self._stream_send(play, payload)

    # 3D positioning, transparent PTZ, control acquisition, lens (SDK-captured requests).
    @staticmethod
    def sel_zoom_in_body(channel, frame):
        ptz.channel_number(channel); _structure(layouts.check_point_frame, frame)
        return struct.pack('!I', channel) + layouts.POINT_FRAME.to_wire(layouts.POINT_FRAME.encode(frame))

    def ptz_sel_zoom_in_ex(self, channel, frame):
        self._require_motion(); body = self.sel_zoom_in_body(channel, frame)
        return self._actuate(SEL_ZOOM_IN, body)

    def ptz_sel_zoom_in(self, handle, frame):
        return self.ptz_sel_zoom_in_ex(self.channel_of(handle), frame)

    @staticmethod
    def trans_ptz_body(channel, code):
        ptz.channel_number(channel)
        if type(code) is not bytes or not 1 <= len(code) <= TRANS_PTZ_MAX:
            raise ValueError('Codice PTZ trasparente: 1..%d byte.' % TRANS_PTZ_MAX)
        return struct.pack('!II', TRANS_PTZ_WORD, channel) + code

    def trans_ptz_other(self, channel, code):
        self._require_motion(); body = self.trans_ptz_body(channel, code)
        return self._actuate(TRANS_PTZ, body)

    def trans_ptz(self, handle, code):
        return self.trans_ptz_other(self.channel_of(handle), code)

    def trans_ptz_ex(self, handle, code):
        self._require_motion(); play = self.preview_of(handle)
        return self._stream_send(play, (TRANS_PTZ, self.trans_ptz_body(play.info.channel, code)))

    def get_ptz_ctrl_other(self, channel):
        self._require_motion(); body = struct.pack('!I', ptz.channel_number(channel))
        return self._actuate(GET_PTZ_CTRL, body)

    def get_ptz_ctrl(self, handle):
        return self.get_ptz_ctrl_other(self.channel_of(handle))

    def focus_one_push(self, channel):
        self._require_motion(); body = struct.pack('!I', ptz.channel_number(channel))
        return self._actuate(FOCUS_ONE_PUSH, body, channel)

    def reset_lens(self, channel):
        self._require_motion(); body = struct.pack('!I', ptz.channel_number(channel))
        return self._actuate(RESET_LENS, body)

    # Reads.
    def get_ptz_cruise(self, channel, route):
        body = struct.pack('!II', ptz.channel_number(channel), ptz.integer(route, 1, 32))
        data = self._read(GET_PTZ_CRUISE, body, layouts.CRUISE_RET.size, channel)
        return {'values': layouts.CRUISE_RET.decode(data), 'abi': data}

    def get_ptz_protocol(self):
        return self._protocol(GET_PTZ_PROTOCOL, b'', False)

    def get_ptz_protocol_ex(self, channel):
        return self._protocol(GET_PTZ_PROTOCOL_EX, struct.pack('!I', ptz.channel_number(channel)), True)

    def _protocol(self, number, body, extended):
        if not extended:
            status, data = self._read_status(number, body)
            if status == STATUS_NOT_SUPPORTED and not data:
                abi = default_protocol_abi()
                return {'values': layouts.PTZCFG.decode(abi), 'abi': abi, 'source': 'sdk_builtin_table'}
            if status != 1 or len(data) != PROTOCOL_WIRE:
                raise RecordingError('Risposta PTZ non riconosciuta: nessun valore letto.')
        else:
            data = self._read(number, body, PROTOCOL_WIRE)
        try:
            abi = protocol_abi(data, extended=extended); values = layouts.PTZCFG.decode(abi)
        except layouts.StructError:
            raise RecordingError('Struttura PTZ non verificata: nessun valore letto.') from None
        if not 0 <= values['dwPtzNum'] <= layouts.PTZ_PROTOCOL_NUM:
            raise RecordingError('Struttura PTZ non verificata: nessun valore letto.')
        return {'values': values, 'abi': abi}

    def get_ptz_position(self, channel, position_id):
        data = self._read(GET_PTZ_POSITION, position_tail(channel, position_id), layouts.PTZ_POSITION.size)
        try:
            abi = layouts.PTZ_POSITION.from_wire(data)
        except layouts.StructError:
            raise RecordingError('Struttura PTZ non verificata: nessun valore letto.') from None
        return {'values': layouts.PTZ_POSITION.decode(abi), 'abi': abi, '_wire': data, 'revision': hashlib.sha256(data).hexdigest()}

    @staticmethod
    def set_ptz_position_body(channel, position_id, values):
        tail = position_tail(channel, position_id); _structure(layouts.check_ptz_position, values)
        return tail + layouts.PTZ_POSITION.to_wire(layouts.PTZ_POSITION.encode(values))

    def set_ptz_position(self, channel, position_id, revision, values):
        """Guarded write: fresh GET equal to ``revision``, one SET, re-read on the ABI."""
        if not self.allow_write:
            raise PtzWriteBlocked('Scrittura PTZ nativa non abilitata.')
        body = self.set_ptz_position_body(channel, position_id, values)
        if type(revision) is not str:
            raise ValueError('Revisione non valida.')
        target = layouts.PTZ_POSITION.encode(values)
        try:
            current = self.get_ptz_position(channel, position_id)
        except (RecordingError, native.NativeError, OSError):
            raise RecordingError('Rilettura prima del salvataggio non riuscita: nessuna modifica inviata.') from None
        if current['revision'] != revision:
            raise RecordingError('Posizione PTZ cambiata: rileggere prima di salvare.')
        outcome = {'sent': False, 'ack': None, 'verified': False, 'revision_before': revision, 'revision_after': None}
        if current['abi'] == target:
            outcome.update(verified=True, revision_after=revision)
            return outcome
        state = config._send_once(self.device, config.request(self.device, SET_PTZ_POSITION, body))
        outcome['ack'] = state; outcome['sent'] = state != 'not_sent'
        if state == 'not_sent':
            raise RecordingError('Collegamento non disponibile: nessuna modifica inviata.')
        if state != 'accepted':
            raise PtzWriteOutcome('Esito del salvataggio PTZ non confermato: rileggere prima di riprovare.', outcome)
        try:
            after = self.get_ptz_position(channel, position_id)
        except (RecordingError, native.NativeError, OSError):
            raise PtzWriteOutcome('Salvataggio confermato ma rilettura non riuscita: rileggere prima di riprovare.', outcome) from None
        outcome['revision_after'] = after['revision']
        if after['abi'] != target:
            raise PtzWriteOutcome('La telecamera non ha applicato i valori PTZ richiesti: rileggere prima di riprovare.', outcome)
        outcome['verified'] = True
        return outcome


# SDK function name -> facade method name (documentation and coverage tooling).
FUNCTIONS = {
    'NET_DVR_PTZControl': 'ptz_control', 'NET_DVR_PTZControl_EX': 'ptz_control_ex', 'NET_DVR_PTZControl_Other': 'ptz_control_other',
    'NET_DVR_PTZControlWithSpeed': 'ptz_control_with_speed', 'NET_DVR_PTZControlWithSpeed_EX': 'ptz_control_with_speed_ex',
    'NET_DVR_PTZControlWithSpeed_Other': 'ptz_control_with_speed_other',
    'NET_DVR_PTZPreset': 'ptz_preset', 'NET_DVR_PTZPreset_EX': 'ptz_preset_ex', 'NET_DVR_PTZPreset_Other': 'ptz_preset_other',
    'NET_DVR_PTZCruise': 'ptz_cruise', 'NET_DVR_PTZCruise_EX': 'ptz_cruise_ex', 'NET_DVR_PTZCruise_Other': 'ptz_cruise_other',
    'NET_DVR_PTZTrack': 'ptz_track', 'NET_DVR_PTZTrack_EX': 'ptz_track_ex', 'NET_DVR_PTZTrack_Other': 'ptz_track_other',
    'NET_DVR_PTZSelZoomIn': 'ptz_sel_zoom_in', 'NET_DVR_PTZSelZoomIn_EX': 'ptz_sel_zoom_in_ex',
    'NET_DVR_TransPTZ': 'trans_ptz', 'NET_DVR_TransPTZ_EX': 'trans_ptz_ex', 'NET_DVR_TransPTZ_Other': 'trans_ptz_other',
    'NET_DVR_GetPTZCtrl': 'get_ptz_ctrl', 'NET_DVR_GetPTZCtrl_Other': 'get_ptz_ctrl_other',
    'NET_DVR_GetPTZCruise': 'get_ptz_cruise', 'NET_DVR_GetPTZProtocol': 'get_ptz_protocol',
    'NET_DVR_GetPTZProtocol_Ex': 'get_ptz_protocol_ex', 'NET_DVR_GetPtzPosition': 'get_ptz_position',
    'NET_DVR_SetPtzPosition': 'set_ptz_position', 'NET_DVR_FocusOnePush': 'focus_one_push', 'NET_DVR_ResetLens': 'reset_lens',
}
