# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Private native device functions of the maintenance/config families: work state (legacy),
UPnP NAT state, RTSP port, video effect, custom config, manual record, e-mail and network-flow
tests, device-state polling, SADP list and device activation. Pure serializers/decoders plus
single-attempt senders over an authenticated ``camera_native.Session``-like device.

Never selected by production HTTP or the worker; it does not load the vendor SDK. Every form
was measured black-box on the loopback bench of tools/sdk_oracle.py
(tools/fn_maintenance_sdk_capture.py, fixture test_fn_maintenance_sdk_fixtures.json,
2026-11-27), synthetic data only; no camera was contacted. Layouts of the views are generated
in camera_native_fn_layouts.py (index-pattern maps checked on random bodies).

Requests (control family 0x63000000, no header channel unless stated):

* GetDVRWorkState 0x40000, GetUpnpNatState 0x11610d, GetRtspConfig 0x20c02 (dwCommand is not
  sent), GetDeviceStatus(1618) 0x1119b1, GetSadpInfoList 0x1110e6: no tail;
* SetRtspConfig 0x20c03: the SDK requires dwSize == 60 and a length >= 60 (else 17); tail =
  BE32 60, BE16 port, zeros, BE16 of ABI bytes 46:48, zeros (60 bytes);
* GetVideoEffect 0x30007 (BE32 channel) -> 4-byte reply, each byte mapped to 1..10 by the
  thresholds 0,25,50,75,100,128,160,192,224,255; SetVideoEffect 0x30008: BE32 channel + the
  four values mapped by the inverse table (0/1 -> 0 ... 10 and above -> 255);
* CustomConfig 0x215000: BE32 dwCommand + the input bytes; the reply body is copied to the
  output buffer (43 when it is smaller; status 13 -> 23, 0 -> 9);
* StartManualRecord 0x11601c / StopManualRecord 0x11601d: NET_DVR_STREAM_INFO as BE words
  (dwSize as given, 32-byte stream id, channel) + for start BE32 record type; reserved bytes
  are not sent;
* StartEmailTest 0x111081 (no tail): after the ACK the device sends 8-byte blocks; the progress
  state is the kind of the last complete block (0 before any), 400 after the connection closed;
* StartNetworkFlowTest 0x111145: BE32 20 (whatever dwSize the caller gave), BE32 card index,
  BE32 interval, 8 zero bytes; NULL parameters -> 17. Every block the device sends becomes one
  NET_DVR_FLOW_INFO callback: dwSize = block size, dwSendFlowSize = block kind,
  dwRecvFlowSize = first BE32 of the payload (0 when absent), 20 zero bytes;
* StartGetDevState polls 0x111070 (no tail) every dwTimeout ms (0: no poll) for every login;
* ActivateDevice 0x117100 without a session: header bytes 16:20 = client IPv4 reversed,
  20:24 zero, auth word 0x28282FB1 (constant on the bench); first tail = the client's RSA-1024
  public key (DER, 140 bytes); the device answers the RSA-encrypted 16-byte key (no body: zero
  key); second tail = AES-128-ECB(key, password NUL-padded to 16). NET_DVR_ACTIVATECFG dwSize
  must be 128 (else 17).
"""
import ipaddress
import struct

from localcamhub_app.cameras.hikvision import camera_native_fn_common as segments_config
from localcamhub_app.cameras.hikvision.camera_native_fn_common import FunctionError as MaintenanceError, OptInRequired
from localcamhub_app.cameras.hikvision.camera_native_fn_layouts import VIEWS

FAMILY = 0x63000000
WORK_STATE_GET = 0x40000
UPNP_NAT_GET = 0x11610d
RTSP_GET = 0x20c02
RTSP_SET = 0x20c03
RTSP_SIZE = 60
DEVICE_STATUS_GET = 0x1119b1
DEVICE_STATUS_1618_SIZE = 140
VIDEO_EFFECT_GET = 0x30007
VIDEO_EFFECT_SET = 0x30008
CUSTOM_CONFIG = 0x215000
MANUAL_RECORD_START = 0x11601c
MANUAL_RECORD_STOP = 0x11601d
EMAIL_TEST = 0x111081
FLOW_TEST = 0x111145
DEV_STATE_POLL = 0x111070
WORKSTATE_V40_SIZE = 0x77B18  # dwSize the SDK wrote in its callback structure
SADP_LIST = 0x1110e6
SADP_ENTRY_BYTES = 256
ACTIVATE = 0x117100
ACTIVATE_AUTH_WORD = 0x28282FB1
ACTIVATECFG_SIZE = 128

VIDEO_EFFECT_THRESHOLDS = (0, 25, 50, 75, 100, 128, 160, 192, 224, 255)
EMAIL_CLOSED_STATE = 400
STATUS_ERRORS = {13: 23, 0: 9, 2: 2}
SDK_PARAMETER_ERROR = 17
SDK_BUFFER_SMALL = 43


class DeviceFunctionError(MaintenanceError):
    pass


class UnmeasuredReply(DeviceFunctionError):
    def __init__(self, message):
        super().__init__(message, outcome='uncertain')


def _require(flag, keyword):
    if flag is not True:
        raise OptInRequired('Operazione protetta: serve %s=True esplicito.' % keyword)


def _u32(value, what):
    if type(value) is not int or not 0 <= value <= 0xFFFFFFFF:
        raise DeviceFunctionError('%s non valido.' % what, sdk_error=SDK_PARAMETER_ERROR)
    return value


def read_frame(wire, limit=16 * 1024 * 1024):
    size, family, status, returned = struct.unpack('!4I', wire.read(16))
    if not 16 <= size <= limit:
        raise UnmeasuredReply('Intestazione di risposta non misurata.')
    return family, status, returned, wire.read(size - 16)


def _refusal(status, body):
    if not body and status in STATUS_ERRORS:
        return DeviceFunctionError('Richiesta rifiutata dal dispositivo.', outcome='acknowledged', sdk_error=STATUS_ERRORS[status])
    return UnmeasuredReply('Risposta non misurata.')


def _exchange(device, packet):
    with device.wire() as wire:
        wire.send(packet)
        return read_frame(wire)


# ---------------------------------------------------------------- generated views

def view(name, body, base=None):
    """SDK output structure for a reply body of a generated view (``base``: caller buffer)."""
    layout = VIEWS[name]
    if type(body) not in (bytes, bytearray) or len(body) != layout['body']:
        raise UnmeasuredReply('Lunghezza della risposta non misurata.')
    out = bytearray(segments_config.apply_segments(layout['segments'], bytes(body), layout['out']))
    base = bytes(layout['out']) if base is None else bytes(base)
    if len(base) != layout['out']:
        raise ValueError('Buffer del chiamante di lunghezza errata.')
    for start, length in layout['untouched']:
        out[start:start + length] = base[start:start + length]
    return bytes(out)


def _get_view(device, name, command):
    _family, status, _returned, body = _exchange(device, device.command(command))
    if status != 1:
        raise _refusal(status, body)
    if name == 'rtsp' and (len(body) != RTSP_SIZE or struct.unpack_from('!I', body)[0] != RTSP_SIZE):
        raise UnmeasuredReply('Risposta RTSP non misurata.')
    return view(name, body)


def work_state_legacy(device):
    """NET_DVR_GetDVRWorkState (NET_DVR_WORKSTATE, 796 bytes) for the 796-byte reply only."""
    return _get_view(device, 'work_state', WORK_STATE_GET)


def upnp_nat_state(device):
    """NET_DVR_GetUpnpNatState output (first 4,000 bytes; reserved bytes left zero)."""
    return _get_view(device, 'upnp_nat', UPNP_NAT_GET)


def rtsp_config(device):
    return _get_view(device, 'rtsp', RTSP_GET)


def rtsp_set_tail(abi, length=None):
    """SetRtspConfig serialization of a NET_DVR_RTSPCFG ABI structure (SDK checks first)."""
    length = len(abi) if length is None else length
    if type(abi) not in (bytes, bytearray) or len(abi) < RTSP_SIZE or type(length) is not int or length < RTSP_SIZE:
        raise DeviceFunctionError('Struttura RTSP non valida.', sdk_error=SDK_PARAMETER_ERROR)
    if struct.unpack_from('<I', abi)[0] != RTSP_SIZE:
        raise DeviceFunctionError('dwSize RTSP non valido.', sdk_error=SDK_PARAMETER_ERROR)
    tail = bytearray(RTSP_SIZE)
    struct.pack_into('!IH', tail, 0, RTSP_SIZE, struct.unpack_from('<H', abi, 4)[0])
    struct.pack_into('!H', tail, 46, struct.unpack_from('<H', abi, 46)[0])
    return bytes(tail)


def set_rtsp_config(device, abi, *, _allow_destructive=False):
    """Changes the device RTSP port: destructive-class. One attempt, never retried."""
    _require(_allow_destructive, '_allow_destructive')
    _family, status, returned, body = _exchange(device, device.command(RTSP_SET, rtsp_set_tail(abi)))
    if (status, returned, body) != (1, 0, b''):
        raise _refusal(status, body)
    return {'acknowledged': True, 'device_state_verified': False}


def device_status_request(device, command=1618):
    """GetDeviceStatus: only dwCommand 1618 sent a request on the bench (others: 17)."""
    if command != 1618:
        raise DeviceFunctionError('Comando GetDeviceStatus non misurato.', sdk_error=SDK_PARAMETER_ERROR)
    return device.command(DEVICE_STATUS_GET)


def device_status(device, command=1618):
    """GetDeviceStatus(1618) output buffer (140 bytes): the reply body must be 140 bytes whose
    first BE32 is 140 (measured size scan); bytes 48:52 are the BE32 at 48 as float32 / 1000.
    The lpStatusList words the SDK may also write were not recorded."""
    packet = device_status_request(device, command)
    _family, status, _returned, body = _exchange(device, packet)
    if status != 1:
        raise _refusal(status, body)
    if len(body) != DEVICE_STATUS_1618_SIZE or struct.unpack_from('!I', body)[0] != DEVICE_STATUS_1618_SIZE:
        raise UnmeasuredReply('Risposta GetDeviceStatus non misurata.')
    return view('device_status_1618', body)


# ---------------------------------------------------------------- video effect

def video_effect_value(byte):
    """Wire byte -> SDK 1..10 value (thresholds measured over 0..255)."""
    if type(byte) is not int or not 0 <= byte <= 255:
        raise ValueError('Byte non valido.')
    return sum(1 for threshold in VIDEO_EFFECT_THRESHOLDS if byte >= threshold)


def video_effect_byte(value):
    """SDK DWORD value -> wire byte (measured for 0..299, 0xFFFF and 0xFFFFFFFF)."""
    _u32(value, 'Valore')
    if value <= 1:
        return 0
    if value >= 10:
        return 255
    return VIDEO_EFFECT_THRESHOLDS[value - 1]


def video_effect_get_tail(channel):
    return struct.pack('!I', _u32(channel, 'Canale'))


def video_effect_from_reply(body):
    if type(body) not in (bytes, bytearray) or len(body) != 4:
        raise UnmeasuredReply('Risposta effetto video non misurata.')
    return tuple(video_effect_value(item) for item in body)


def video_effect_set_tail(channel, brightness, contrast, saturation, hue):
    return struct.pack('!I', _u32(channel, 'Canale')) + bytes(video_effect_byte(v) for v in (brightness, contrast, saturation, hue))


def video_effect(device, channel):
    _family, status, _returned, body = _exchange(device, device.command(VIDEO_EFFECT_GET, video_effect_get_tail(channel)))
    if status != 1:
        raise _refusal(status, body)
    return video_effect_from_reply(body)


def set_video_effect(device, channel, brightness, contrast, saturation, hue, *, _allow_write=False):
    _require(_allow_write, '_allow_write')
    tail = video_effect_set_tail(channel, brightness, contrast, saturation, hue)
    _family, status, returned, body = _exchange(device, device.command(VIDEO_EFFECT_SET, tail))
    if (status, returned, body) != (1, 0, b''):
        raise _refusal(status, body)
    return {'acknowledged': True, 'device_state_verified': False}


# ---------------------------------------------------------------- custom config

def custom_config_tail(command, data=b''):
    if type(data) not in (bytes, bytearray):
        raise ValueError('Dati non validi.')
    return struct.pack('!I', _u32(command, 'Comando')) + bytes(data)


def custom_config_output(frame, capacity):
    _family, status, _returned, body = frame
    if status != 1:
        raise _refusal(status, body)
    if len(body) > capacity:
        raise DeviceFunctionError('Buffer di uscita troppo piccolo.', outcome='acknowledged', sdk_error=SDK_BUFFER_SMALL)
    return bytes(body)


def custom_config(device, command, data=b'', capacity=65536, *, _allow_write=False):
    """CustomConfig: the meaning of dwCommand is device-defined, so it is write-class."""
    _require(_allow_write, '_allow_write')
    return custom_config_output(_exchange(device, device.command(CUSTOM_CONFIG, custom_config_tail(command, data))), capacity)


# ---------------------------------------------------------------- manual record

def stream_info_wire(abi):
    """NET_DVR_STREAM_INFO (72 ABI bytes) -> 72 wire bytes (dwSize as given, reserved not sent)."""
    if type(abi) not in (bytes, bytearray) or len(abi) < 72:
        raise DeviceFunctionError('NET_DVR_STREAM_INFO non valido.', sdk_error=SDK_PARAMETER_ERROR)
    size, channel = struct.unpack_from('<I', abi)[0], struct.unpack_from('<I', abi, 36)[0]
    return struct.pack('!I', size) + bytes(abi[4:36]) + struct.pack('!I', channel) + bytes(32)


def manual_record_start_tail(abi):
    """NET_DVR_MANUAL_RECORD_PARA (108 ABI bytes) -> 108 wire bytes."""
    if type(abi) not in (bytes, bytearray) or len(abi) < 76:
        raise DeviceFunctionError('NET_DVR_MANUAL_RECORD_PARA non valido.', sdk_error=SDK_PARAMETER_ERROR)
    return stream_info_wire(abi[:72]) + struct.pack('!I', struct.unpack_from('<I', abi, 72)[0]) + bytes(32)


def manual_record(device, abi, *, start=True, _allow_write=False):
    _require(_allow_write, '_allow_write')
    tail = manual_record_start_tail(abi) if start else stream_info_wire(abi)
    _family, status, returned, body = _exchange(device, device.command(MANUAL_RECORD_START if start else MANUAL_RECORD_STOP, tail))
    if (status, returned, body) != (1, 0, b''):
        raise _refusal(status, body)
    return {'acknowledged': True, 'device_state_verified': False}


# ---------------------------------------------------------------- e-mail and network-flow tests

class EmailProgress:
    """GetEmailTestProgress state from the bytes received after the ACK."""
    def __init__(self):
        self.buffer = b''; self.state = 0; self.closed = False

    def feed(self, data):
        self.buffer += bytes(data)
        while len(self.buffer) >= 8:
            size, kind = struct.unpack_from('!2I', self.buffer)
            if size < 8:
                raise UnmeasuredReply('Blocco di avanzamento non valido.')
            if len(self.buffer) < size:
                break
            self.state = kind; self.buffer = self.buffer[size:]
        return self.state

    def close(self):
        self.closed = True; self.state = EMAIL_CLOSED_STATE
        return self.state


def check_start_ack(frame):
    _family, status, returned, body = frame
    if (status, returned, body) == (1, 0, b''):
        return
    raise _refusal(status, body)


def flow_test_tail(card_index, interval, size=20):
    """Wire form of NET_DVR_FLOW_TEST_PARAM: dwSize is always sent as 20."""
    if type(card_index) is not int or not -2 ** 31 <= card_index < 2 ** 31:
        raise DeviceFunctionError('Indice della scheda non valido.', sdk_error=SDK_PARAMETER_ERROR)
    return struct.pack('!IiI', 20, card_index, _u32(interval, 'Intervallo')) + bytes(8)


def flow_info(kind, payload):
    """NET_DVR_FLOW_INFO (32 bytes) delivered for one block of the flow-test stream."""
    received = struct.unpack_from('!I', payload)[0] if len(payload) >= 4 else 0
    return struct.pack('<3I', 8 + len(payload), kind, received) + bytes(20)


def dev_state_poll_request(device):
    return device.command(DEV_STATE_POLL)


# ---------------------------------------------------------------- device state (StartGetDevState)
#
# Measured (case ``dev_state``, one-channel synthetic login): every poll is 0x111070 without a
# tail; a status-1 reply body up to 2,048 bytes is zero-padded and mapped byte for byte onto
# NET_DVR_WORKSTATE_V40 (490,264 bytes; camera_native_fn_layouts.MAPS['WORKSTATE_V40'], learned
# on 2,048-byte bodies, zero unmapped bytes; only the first 568 body bytes matter). An empty
# body is the zero body. A body of 11,704 bytes gave another structure and 11,712 a NULL
# pointer: bodies over 2,048 bytes are refused (not measured). Header-only status 13 and a
# closed connection gave the callback a NULL pointer (here: None).

WORKSTATE_V40_BYTES = 490264
WORKSTATE_BODY_MAX = 2048


def work_state_v40(body):
    """NET_DVR_WORKSTATE_V40 bytes the SDK hands to the StartGetDevState callback."""
    from localcamhub_app.cameras.hikvision.camera_native_fn_layouts import MAPS
    layout = MAPS.get('WORKSTATE_V40')
    if layout is None:
        raise NotMeasuredDevice('Mappa NET_DVR_WORKSTATE_V40 non generata.')
    if type(body) not in (bytes, bytearray) or len(body) > WORKSTATE_BODY_MAX:
        raise UnmeasuredReply('Risposta di stato del dispositivo oltre la dimensione misurata.')
    source = bytes(body).ljust(layout['body'], b'\0')
    if layout['untouched']:
        raise UnmeasuredReply('Mappa NET_DVR_WORKSTATE_V40 incompleta.')
    return segments_config.apply_segments(layout['segments'], source, layout['out'])


def dev_state_from_reply(frame):
    """Callback structure for one poll reply: bytes, or None where the SDK passes NULL."""
    _family, status, _returned, body = frame
    if status == 1:
        return work_state_v40(body)
    if status == 13 and not body:
        return None
    raise UnmeasuredReply('Risposta di stato del dispositivo non misurata.')


def poll_dev_state(device):
    """One StartGetDevState poll: request 0x111070, NET_DVR_WORKSTATE_V40 or None (NULL)."""
    from localcamhub_app.cameras.hikvision import camera_native as native
    try:
        frame = _exchange(device, dev_state_poll_request(device))
    except native.NativeError:
        return None
    return dev_state_from_reply(frame)


class DevStatePoller:
    """StartGetDevState/StopGetDevState equivalent: polls every ``timeout_ms`` (0 = never) and
    calls ``callback(device, structure_or_None)`` for each device, in one background thread."""
    def __init__(self, devices, callback, timeout_ms):
        import threading
        self.devices, self.callback = list(devices), callback
        self.interval = _u32(timeout_ms, 'Intervallo') / 1000.0
        self._stop = threading.Event(); self._thread = None
        if not callable(callback):
            raise DeviceFunctionError('Callback non valida.', sdk_error=SDK_PARAMETER_ERROR)

    def poll_once(self):
        for device in self.devices:
            self.callback(device, poll_dev_state(device))

    def start(self):
        import threading
        if self.interval and self._thread is None:
            self._thread = threading.Thread(target=self._run, name='native-dev-state', daemon=True)
            self._thread.start()
        return self

    def _run(self):
        while not self._stop.wait(self.interval):
            self.poll_once()

    def stop(self):
        self._stop.set()
        if self._thread is not None:
            self._thread.join(5)
        return True


# ---------------------------------------------------------------- RemoteControl
#
# Measured (full dwCommand scan 0..65535, then case ``remote_control_maps``): the commands of
# camera_native_fn_layouts.REMOTE_CONTROL send one request each (or, "local", answer TRUE with
# no request at all); every other dwCommand -> 17 locally. The SDK reads the input structure
# beyond a shorter declared length, so the native form is the SDK call with dwInBufferSize =
# the learned length and the structure zero-padded to it. The meaning of the commands (some are
# alarm-host or device actuations) is not known: every call needs ``_allow_destructive=True``.

def _remote_row(command):
    from localcamhub_app.cameras.hikvision.camera_native_fn_layouts import REMOTE_CONTROL
    row = REMOTE_CONTROL.get(command) if type(command) is int else None
    if row is None:
        raise DeviceFunctionError('Comando RemoteControl non misurato.', sdk_error=SDK_PARAMETER_ERROR)
    return row


def remote_control_packet(device, command, structure=b''):
    """Request of RemoteControl(command, structure) as the SDK sends it, or None for "local"."""
    row = _remote_row(command)
    if row == 'local':
        return None
    if type(structure) not in (bytes, bytearray):
        raise DeviceFunctionError('Struttura di ingresso non valida.', sdk_error=SDK_PARAMETER_ERROR)
    if row['dwsize'] and (len(structure) != row['length'] or struct.unpack_from('<I', structure)[0] != row['length']):
        # fixed-size commands: any other length, or dwSize 0, -> 6 (measured)
        raise DeviceFunctionError('Struttura di lunghezza o dwSize diversi da quelli misurati.', sdk_error=6)
    if len(structure) > row['length']:
        raise NotMeasuredDevice('Struttura piu\' lunga della lunghezza misurata: forma non misurata.')
    data = bytes(structure).ljust(row['length'], b'\0')
    raw = bytearray(device.command(row['wire'], segments_config.apply_segments(row['segments'], data, row['tail'])))
    struct.pack_into('!I', raw, 4, row['family'])
    channel = row['channel']
    if type(channel) is tuple:  # ('le16', offset): the LE16 of the structure at that offset
        channel = struct.unpack_from('<H', data, channel[1])[0]
    struct.pack_into('!H', raw, 30, channel)
    return bytes(raw)


def remote_control_result(command, frame):
    """SDK result for one reply frame (``None`` = connection closed before the reply)."""
    replies = _remote_row(command)['replies']
    if frame is None:
        raise DeviceFunctionError('Connessione chiusa prima della risposta: esito incerto, rileggere prima di riprovare.',
                                  outcome='uncertain', sdk_error=replies.get('close'))
    _family, status, returned, body = frame
    if (status, returned, body) == (1, 0, b''):
        return {'acknowledged': True, 'device_state_verified': False}
    label = 'status%d' % status
    if not body and label in replies:
        if replies[label] is None:
            return {'acknowledged': True, 'device_state_verified': False}
        raise DeviceFunctionError('Comando rifiutato dal dispositivo.', outcome='acknowledged', sdk_error=replies[label])
    raise UnmeasuredReply('Risposta a RemoteControl non misurata: rileggere prima di riprovare.')


def remote_control(device, command, structure=b'', *, _allow_destructive=False):
    """RemoteControl equivalent for the measured commands. One request, never retried."""
    _require(_allow_destructive, '_allow_destructive')
    packet = remote_control_packet(device, command, structure)
    if packet is None:
        return {'acknowledged': False, 'local': True, 'device_state_verified': False}
    from localcamhub_app.cameras.hikvision import camera_native as native
    stage = 'connect'
    try:
        with device.wire() as wire:
            stage = 'send'
            wire.send(packet)
            stage = 'reply'
            frame = read_frame(wire, 4096)
    except native.NativeError:
        if stage == 'connect':
            raise DeviceFunctionError('Collegamento non riuscito: nessuna richiesta inviata.') from None
        frame = None
    return remote_control_result(command, frame)


# ---------------------------------------------------------------- Get/SetAlarmSubscribe (request only)
#
# Measured (case ``alarm_subscribe``): without bit 0x10 of login-info byte 102 both functions
# answer 23 locally. With it the SDK sends, on the ARMED connection (after the 0x111020 ACK),
# 0x117000 (Get) or 0x117001 (Set with length 0) with the tail below; Set with a nonzero length
# -> 43 locally. The device answer is an alarm-channel block of kind 166 whose payload BE32 at
# offset 8 ends the call with an SDK error mapped from that status (ALARM_SUBSCRIBE_ERRORS,
# measured for every status 0..1199 and large values, the same for Get and Set: section
# 'alarm_subscribe_status' of tools/rest_functions_sdk_capture.py, 2026-12-01); a payload
# shorter than 28 bytes, or status 1, is not an answer: the SDK keeps reading and fails with
# 10 at its receive timeout. A second kind-166 block after a status-1 one is read the same
# way. The success form was not found (no status, follow-up block kind 0..255, status-1
# payload layout or request-mirroring layout made it TRUE). No sender is provided.

ALARM_SUBSCRIBE_CAPABILITY = (102, 0x10)  # (login-info byte, bit)
ALARM_SUBSCRIBE_PATH = '/ISAPI/Event/notification/subscribeEvent/0'
ALARM_SUBSCRIBE_REPLY_KIND = 166
ALARM_SUBSCRIBE_MIN_PAYLOAD = 28
ALARM_SUBSCRIBE_ERRORS = {3: 1, 4: 2, 5: 13, 7: 4, 8: 15, 9: 16, 10: 16, 11: 20, 12: 19, 13: 23, 14: 11, 15: 18, 16: 22, 17: 14,
                          18: 5, 22: 48, 23: 49, 30: 47, 31: 52, 32: 28, 33: 29, 34: 55, 35: 55, 36: 56, 37: 54, 38: 57, 39: 0,
                          42: 90, 43: 59, 44: 60, 45: 61, 46: 62, 47: 63, 48: 78, 49: 79, 50: 80, 51: 81, 52: 82, 53: 83,
                          54: 86, 57: 91, 60: 92, 61: 93, 62: 94, 63: 95, 64: 87, 67: 99, 71: 1103, 100: 0, 955: 0}


def alarm_subscribe_request(device, method):
    """Request the SDK sends on the armed connection for GetAlarmSubscribe ('GET') or
    SetAlarmSubscribe with a zero length ('PUT')."""
    from localcamhub_app.cameras.hikvision import camera_native_stdxml as stdxml
    commands = {'GET': 0x117000, 'PUT': 0x117001}
    if method not in commands:
        raise DeviceFunctionError('Metodo non misurato.', sdk_error=SDK_PARAMETER_ERROR)
    tail = struct.pack('<I', 4) + bytes(4) + stdxml._block(('%s %s\r\n' % (method, ALARM_SUBSCRIBE_PATH)).encode('ascii'))
    return device.command(commands[method], tail)


def alarm_subscribe_error(kind, payload):
    """SDK error that a kind-166 block ends Get/SetAlarmSubscribe with (any other status is passed
    through); NotMeasuredDevice when the SDK would keep waiting (short payload, status 1: the
    success form is unknown) or for another block kind."""
    if kind != ALARM_SUBSCRIBE_REPLY_KIND:
        raise NotMeasuredDevice('Risposta di abbonamento non misurata.')
    if len(payload) < ALARM_SUBSCRIBE_MIN_PAYLOAD:
        raise NotMeasuredDevice("Blocco troppo corto: l'SDK continua ad aspettare (errore 10).")
    status = struct.unpack_from('!I', payload, 8)[0]
    if status == 1:
        raise NotMeasuredDevice("Forma di successo dell'abbonamento non misurata.")
    return ALARM_SUBSCRIBE_ERRORS.get(status, status)


# ---------------------------------------------------------------- disk format (FormatDisk, FormatDisk_V50)
#
# Measured (cases ``format_v50`` and ``format_flow``): request 0x30c00 with BE32 disk number
# (FormatDisk: the disk argument; FormatDisk_V50(lUserID, NET_DVR_FORMAT_HDD*): the LE32 at
# structure offset 4, other bytes ignored; NULL -> 17). Header-only status 13 -> 23. After the
# positive ACK the device sends 8-byte-header blocks read by GetFormatProgress
# (current disk, position, state), starting at (-1, 0, 0):
#   kind 28: disk = BE32 payload[0:4], position = BE32 payload[4:8] (0 when missing), state 0;
#   kind 29: position 100, state 1, disk kept; later blocks ignored;
#   any other kind, or the connection closing: disk and position kept, state 2.

FORMAT_DISK = 0x30c00
FORMAT_PROGRESS, FORMAT_DONE = 28, 29
FORMAT_RUNNING, FORMAT_SUCCESS, FORMAT_ABNORMAL = 0, 1, 2
FORMAT_ALL_DISKS = 0xFFFFFFFF


class NotMeasuredDevice(DeviceFunctionError):
    """Wire form or map not measured: refused before anything is sent."""


def format_request(device, disk):
    return device.command(FORMAT_DISK, struct.pack('!I', _u32(disk, 'Disco')))


def format_hdd_disk(structure):
    """Disk number carried by a NET_DVR_FORMAT_HDD structure (LE32 at offset 4)."""
    if structure is None:
        raise DeviceFunctionError('Struttura di formattazione assente.', sdk_error=SDK_PARAMETER_ERROR)
    if type(structure) not in (bytes, bytearray) or len(structure) < 8:
        raise DeviceFunctionError('Struttura di formattazione non valida.', sdk_error=SDK_PARAMETER_ERROR)
    return struct.unpack_from('<I', structure, 4)[0]


class FormatProgress:
    """GetFormatProgress values from the blocks the device sends after the ACK."""
    def __init__(self):
        self.disk, self.position, self.state, self.finished = -1, 0, FORMAT_RUNNING, False

    def block(self, kind, payload=b''):
        if self.finished:
            return self.values()
        if kind == FORMAT_PROGRESS:
            self.disk, self.position = struct.unpack('!ii', bytes(payload[:8]).ljust(8, b'\0'))
            self.state = FORMAT_RUNNING
        elif kind == FORMAT_DONE:
            self.position, self.state, self.finished = 100, FORMAT_SUCCESS, True
        else:
            self.state, self.finished = FORMAT_ABNORMAL, True
        return self.values()

    def closed(self):
        if not self.finished:
            self.state, self.finished = FORMAT_ABNORMAL, True
        return self.values()

    def values(self):
        return self.disk, self.position, self.state


def format_disk(device, disk, *, _allow_destructive=False, on_progress=None, max_blocks=1 << 20):
    """FormatDisk + GetFormatProgress until the end: ERASES the disk. One attempt, never retried.

    ``on_progress((disk, position, state))`` is called for every block. Returns the final values
    with ``outcome``: 'finished' (end block 29 or another end kind) or 'closed' (the connection
    ended before an end block: the device may still be formatting).
    """
    _require(_allow_destructive, '_allow_destructive')
    packet = format_request(device, disk)
    from localcamhub_app.cameras.hikvision import camera_native as native
    progress = FormatProgress()
    stage = 'connect'
    try:
        with device.wire() as wire:
            stage = 'send'
            wire.send(packet)
            stage = 'reply'
            _family, status, returned, body = read_frame(wire, 4096)
            if (status, body) == (13, b''):
                raise DeviceFunctionError('Formattazione rifiutata dal dispositivo.', outcome='acknowledged', sdk_error=23)
            if (status, returned, body) != (1, 0, b''):
                raise UnmeasuredReply('Risposta alla formattazione non misurata: rileggere prima di riprovare.')
            stage = 'progress'
            for _ in range(max_blocks):
                size, kind = struct.unpack('!2I', wire.read(8))
                if not 8 <= size <= 4096:
                    raise UnmeasuredReply('Blocco di formattazione non misurato.')
                values = progress.block(kind, wire.read(size - 8))
                if on_progress is not None:
                    on_progress(values)
                if progress.finished:
                    return {'values': values, 'outcome': 'finished', 'device_state_verified': False}
    except native.NativeError:
        if stage == 'connect':
            raise DeviceFunctionError('Collegamento non riuscito: nessuna richiesta inviata.') from None
        if stage != 'progress':
            raise UnmeasuredReply('Esito della formattazione incerto: rileggere prima di riprovare.') from None
    values = progress.closed()
    if on_progress is not None:
        on_progress(values)
    return {'values': values, 'outcome': 'closed', 'device_state_verified': False}


def format_disk_v50(device, structure, *, _allow_destructive=False, on_progress=None):
    """FormatDisk_V50 equivalent (NET_DVR_FORMAT_HDD bytes): same wire and progress as FormatDisk."""
    _require(_allow_destructive, '_allow_destructive')
    return format_disk(device, format_hdd_disk(structure), _allow_destructive=True, on_progress=on_progress)


# ---------------------------------------------------------------- SADP

def sadp_entries(body):
    """GetSadpInfoList reply: BE32 count + count 256-byte entries (accepted sizes measured)."""
    if type(body) not in (bytes, bytearray) or len(body) < 4:
        raise UnmeasuredReply('Elenco SADP non misurato.')
    count = struct.unpack_from('!I', body)[0]
    if len(body) != 4 + count * SADP_ENTRY_BYTES:
        raise UnmeasuredReply('Elenco SADP non misurato.')
    return [bytes(body[4 + i * SADP_ENTRY_BYTES:4 + (i + 1) * SADP_ENTRY_BYTES]) for i in range(count)]


# Measured (case ``sadp_maps``): NET_DVR_SADP_INFO_LIST = LE32 dwSize 244,748, LE16 count, 6 bytes
# the SDK does not write, then 256 entries of 956 bytes; each 256-byte wire entry is mapped by
# MAPS['SADP_LIST'] (IPv4/IPv6 texts, byte-swapped words, copied strings), checked with one and
# two entries. UpdateSadpInfo (0x1110e7, 360-byte tail): bytes 0..127 = base64 of the credential
# argument (C string, at most its first 12 bytes), the rest mapped from NET_DVR_SADP_INFO by
# MAPS['SADP_UPDATE']; the loopback device answered the positive ACK.

SADP_UPDATE = 0x1110e7
SADP_LIST_HEADER, SADP_LIST_ENTRY, SADP_LIST_MAX = 12, 956, 256
SADP_LIST_BYTES = SADP_LIST_HEADER + SADP_LIST_ENTRY * SADP_LIST_MAX
SADP_CREDENTIAL_BYTES = 12


def _layout(name):
    from localcamhub_app.cameras.hikvision.camera_native_fn_layouts import MAPS
    layout = MAPS.get(name)
    if layout is None:
        raise NotMeasuredDevice('Mappa %s non generata.' % name)
    return layout


def sadp_info_list(body, base=None):
    """NET_DVR_SADP_INFO_LIST bytes for a GetSadpInfoList reply body (``base``: caller buffer,
    whose bytes the SDK leaves untouched; zeros by default)."""
    layout = _layout('SADP_LIST')
    entries = sadp_entries(body)
    if len(entries) > SADP_LIST_MAX:
        raise UnmeasuredReply('Elenco SADP oltre le 256 voci della struttura.')
    out = bytearray(bytes(SADP_LIST_BYTES) if base is None else bytes(base))
    if len(out) != SADP_LIST_BYTES:
        raise ValueError('Buffer del chiamante di lunghezza errata.')
    header = [item for item in layout['segments'] if item[0] < SADP_LIST_HEADER]
    entry = [(item[0] - SADP_LIST_HEADER,) + tuple(item[1:]) for item in layout['segments'] if item[0] >= SADP_LIST_HEADER]
    untouched = [(start - SADP_LIST_HEADER, length) for start, length in layout['untouched'] if start >= SADP_LIST_HEADER]
    out[0:6] = segments_config.apply_segments(header, bytes(256), 6)[:6]
    struct.pack_into('<H', out, 4, len(entries))
    for index, wire in enumerate(entries):
        offset = SADP_LIST_HEADER + index * SADP_LIST_ENTRY
        mapped = bytearray(segments_config.apply_segments(entry, wire, SADP_LIST_ENTRY))
        for start, length in untouched:
            mapped[start:start + length] = out[offset + start:offset + start + length]
        out[offset:offset + SADP_LIST_ENTRY] = mapped
    return bytes(out)


def sadp_info_list_request(device):
    return device.command(SADP_LIST)


def sadp_info_list_read(device):
    """GetSadpInfoList equivalent: one request, the NET_DVR_SADP_INFO_LIST bytes."""
    _family, status, _returned, body = _exchange(device, sadp_info_list_request(device))
    if status != 1:
        raise _refusal(status, body)
    return sadp_info_list(body)


def sadp_update_tail(credential, info):
    """360-byte UpdateSadpInfo tail from the credential bytes and NET_DVR_SADP_INFO bytes."""
    import base64
    layout = _layout('SADP_UPDATE')
    if type(credential) not in (bytes, bytearray) or type(info) not in (bytes, bytearray) or len(info) < layout['body']:
        raise DeviceFunctionError('Argomenti di UpdateSadpInfo non validi.', sdk_error=SDK_PARAMETER_ERROR)
    secret = bytes(credential[:SADP_CREDENTIAL_BYTES]).split(b'\0', 1)[0]
    tail = bytearray(segments_config.apply_segments(layout['segments'], bytes(info[:layout['body']]), layout['out']))
    tail[0:128] = base64.b64encode(secret).ljust(128, b'\0')
    return bytes(tail)


def update_sadp_info(device, credential, info, *, _allow_destructive=False):
    """UpdateSadpInfo equivalent (rewrites the device network parameters). One attempt."""
    _require(_allow_destructive, '_allow_destructive')
    packet = device.command(SADP_UPDATE, sadp_update_tail(credential, info))
    from localcamhub_app.cameras.hikvision import camera_native as native
    stage = 'connect'
    try:
        with device.wire() as wire:
            stage = 'send'
            wire.send(packet)
            stage = 'reply'
            _family, status, returned, body = read_frame(wire, 4096)
    except native.NativeError:
        if stage == 'connect':
            raise DeviceFunctionError('Collegamento non riuscito: nessuna richiesta inviata.') from None
        raise UnmeasuredReply('Esito incerto: rileggere prima di riprovare.') from None
    if (status, returned, body) != (1, 0, b''):
        raise UnmeasuredReply('Risposta a UpdateSadpInfo non misurata: rileggere prima di riprovare.')
    return {'acknowledged': True, 'device_state_verified': False}


# ---------------------------------------------------------------- activation

def activation_packet(local_ip, tail):
    """Session-less 0x117100 packet: client IPv4 reversed at 16:20, zero session, fixed auth word."""
    address = ipaddress.IPv4Address(local_ip).packed[::-1]
    body = address + bytes(4) + bytes(8) + bytes(tail)
    return struct.pack('!4I', 16 + len(body), FAMILY, ACTIVATE_AUTH_WORD, ACTIVATE) + body


def activation_password_block(key, password):
    """Second activation tail: AES-128-ECB(key, password NUL-padded to 16 bytes)."""
    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
    if type(key) is not bytes or len(key) != 16 or type(password) is not bytes or not 1 <= len(password) <= 16:
        raise ValueError('Chiave o password di attivazione non valida.')
    encryptor = Cipher(algorithms.AES(key), modes.ECB()).encryptor()
    return encryptor.update(password.ljust(16, b'\0')) + encryptor.finalize()


def activation_key(private_key, body):
    """16-byte key from the first reply: RSA-PKCS1v15 decrypted body, or zeros for no body."""
    from cryptography.hazmat.primitives.asymmetric import padding
    if not body:
        return bytes(16)
    if len(body) != 128:
        raise UnmeasuredReply('Risposta di attivazione non misurata.')
    key = private_key.decrypt(bytes(body), padding.PKCS1v15())
    if len(key) < 16:
        raise UnmeasuredReply('Chiave di attivazione non valida.')
    return key[:16]


def activate(wire, local_ip, password, *, _allow_destructive=False):
    """ActivateDevice equivalent over one transport (``send(bytes)``, ``read(count)``).

    Sets the INITIAL password of a factory-new device: destructive and irreversible on a real
    device, never retried. Only the loopback bench has exercised it; whether the SDK reuses one
    connection for both packets was not measured (the native form uses one).
    """
    _require(_allow_destructive, '_allow_destructive')
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
    if type(password) is not bytes or not 1 <= len(password) <= 16:
        raise ValueError('Password di attivazione non valida (1..16 byte).')
    private = rsa.generate_private_key(public_exponent=65537, key_size=1024)
    public = private.public_key().public_bytes(serialization.Encoding.DER, serialization.PublicFormat.PKCS1)
    wire.send(activation_packet(local_ip, public))
    _family, status, _returned, body = read_frame(wire)
    if status != 1:
        raise _refusal(status, body)
    key = activation_key(private, body)
    wire.send(activation_packet(local_ip, activation_password_block(key, password)))
    _family, status, returned, body = read_frame(wire)
    if (status, returned, body) != (1, 0, b''):
        raise _refusal(status, body)
    return {'acknowledged': True, 'device_state_verified': False}
