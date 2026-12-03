# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Native alarm family: arming, alarm frames, message callbacks, listen mode, alarm outputs.

Private interoperability candidate for the HCNetSDK V6.1.9.4 alarm interfaces. It imports
no proprietary library and is not selected by any production route. Every wire fact below
was measured on 2026-11-27 with the original SDK against a loopback fake device
(tools/alarm_sdk_capture.py, fixtures in test_alarm_sdk_fixtures.json); nothing here was
checked on a camera, and arming or alarm outputs must not be used on the owner's cameras
without a separate go-ahead.

Measured facts used here:

* NET_DVR_SetupAlarmChan and _V30/_V41/_V50 open a new TCP connection to port 8000 and send
  control command 0x111020 with no tail (32 bytes), whatever the SETUPALARM parameters or
  the V50 subscription XML, with the synthetic login data. The login reply decides the form
  (measured 2026-11-30): byte 64 bit 2 or byte 100 bit 5 set -> other forms, not measured
  field by field, refused natively (ARM_LOGIN_GATES). Reply status 1 arms (family
  word and an 8-byte padding are ignored); 0, 2 and 13 fail with SDK errors 9, 2 and 23;
  a closed or silent connection fails with error 10.
* NET_DVR_CloseAlarmChan and _V30 send nothing: they only close the connection.
* On the armed connection the device pushes frames of an 8-byte header (total size and
  alarm wire type, big endian) plus payload. Wire type 2 is the heartbeat (no callback);
  20, 104, 130 and 147 become COMM_ALARM, COMM_ALARM_V30, COMM_ALARM_ALARMHOST and
  COMM_ALARM_V40. Unknown types are dropped. Any frame keeps the connection alive; after
  about 35 s of silence the SDK closes it and arms again.
* Bitmaps are converted to the SDK byte arrays as described in decode_alarm().
* Callbacks: once any NET_DVR_SetDVRMessageCallBack_V50 slot is set (indexes 0..15, other
  indexes fail with error 17) the V30/V31 global callback is no longer called; each set
  V50 slot receives the alarm.
* NET_DVR_GetAlarmOut_V30 sends 0x111010, NET_DVR_GetAlarmOut 0x30402, NET_DVR_SetAlarmOut
  0x30401 with port and state as two big-endian words, without local validation.
* NET_DVR_StartListen_V30 binds the given address and port; a second listener on the same
  port fails with error 17, NET_DVR_StopListen_V30 on an unknown handle with 17 and on a
  stopped handle with 12; NET_DVR_StartListen started twice and NET_DVR_StopListen without
  a listener fail with 12. The device-push form accepted in listen mode (little-endian
  size, selector word, 124-byte header, records) was measured later and is parsed by
  camera_native_alarm_listen.PushListener; AlarmListener here keeps refusing pushes unless
  the labelled loopback-only candidate flag is given.
"""
from __future__ import annotations
from dataclasses import dataclass
import ipaddress
import socket
import struct
import threading
import time

# lCommand values (public SDK documentation, open.hikvision.com).
COMM_ALARM = 0x1100
COMM_ALARM_ALARMHOST = 0x1105
COMM_ALARM_V30 = 0x4000
COMM_ALARM_V40 = 0x4007

ARM_COMMAND = 0x111020
ALARM_OUT_GET_V30 = 0x111010
ALARM_OUT_GET = 0x30402
ALARM_OUT_SET = 0x30401
HEARTBEAT_TYPE = 2
WIRE_TYPES = {20: COMM_ALARM, 104: COMM_ALARM_V30, 130: COMM_ALARM_ALARMHOST, 147: COMM_ALARM_V40}
MIN_PAYLOAD = {20: 24, 104: 100, 130: 132, 147: 396}
SDK_IDLE_SECONDS = 35  # measured: silent arming connection closed and re-armed after 35.1 s
ARM_REPLY_ERRORS = {0: 9, 2: 2, 13: 23}  # wire status -> SDK error (arming, alarm out GET/SET)
SDK_ERROR_NETWORK_RECV_TIMEOUT = 10
SDK_ERROR_PARAMETER = 17
SDK_ERROR_ORDER = 12
SDK_ERROR_BUFFER_SMALL = 43  # measured for alarm output replies longer than the structure
MAX_FRAME = 1 << 20
SETUPALARM_SIZE = 20
SETUPALARM_V50_SIZE = 148
ALARMER_SIZE = 372
ALARMINFO_SIZE = 216
ALARMINFO_V30_SIZE = 268
ALARMINFO_V40_SIZE = 160  # Windows x64 layout: fixed header 152 + pAlarmData pointer
ALARMHOST_INFO_SIZE = 676
MAX_ALARMOUT_V30 = 96

# V40 alarm types and the pAlarmData they consume (measured, see v40_type_classes in the fixture).
V40_IO_TYPES = frozenset((0, 23))
V40_DISK_TYPES = frozenset((1, 4, 5))
V40_CHANNEL_TYPES = frozenset((2, 3, 6, 9, 10, 13, 15, 19, 28))
V40_UNMEASURED_TYPES = frozenset((32,))  # consumes data of an unmeasured shape: refused
V40_RECORD_HOST_TYPE = 17
ALARM_TYPES = {0: 'signal_input', 1: 'hdd_full', 2: 'video_loss', 3: 'motion', 4: 'hdd_unformatted', 5: 'hdd_error',
               6: 'tamper', 7: 'standard_mismatch', 8: 'illegal_access', 9: 'video_signal_exception', 10: 'recording_exception',
               11: 'scene_change', 12: 'array_exception', 13: 'resolution_mismatch', 15: 'smart_detection', 16: 'poe_power_exception',
               17: 'recording_host', 19: 'audio_loss', 23: 'pulse_alarm'}


class AlarmError(Exception):
    """Alarm operation failed. ``sdk_error`` is the SDK code only where it was measured."""
    def __init__(self, message, sdk_error=None, outcome=None):
        super().__init__(message); self.sdk_error = sdk_error; self.outcome = outcome


class AlarmFrameError(ValueError):
    """A pushed frame was not delivered. ``kind``: short, unsupported, unknown_type, invalid."""
    def __init__(self, kind, message):
        super().__init__(message); self.kind = kind


def _integer(value, low, high, name):
    if type(value) is not int or not low <= value <= high:
        raise ValueError('Invalid %s.' % name)
    return value


# --- NET_DVR_SETUPALARM_PARAM(_V50): SDK ABI serializer (the SDK sent none of it on the wire) ---

@dataclass(frozen=True)
class SetupAlarmParam:
    level: int = 0
    alarm_info_type: int = 0
    ret_alarm_type_v40: int = 0
    ret_dev_info_version: int = 0
    ret_vqd_alarm_type: int = 0
    face_alarm_detection: int = 0
    support: int = 0
    broken_net_http: int = 0
    task_no: int = 0
    deploy_type: int = 0
    alarm_type_url: int = 0
    custom_ctrl: int = 0

    def validated(self):
        _integer(self.level, 0, 2, 'alarm level'); _integer(self.task_no, 0, 0xffff, 'task number')
        for name in ('alarm_info_type', 'ret_alarm_type_v40', 'ret_dev_info_version', 'ret_vqd_alarm_type', 'face_alarm_detection', 'deploy_type', 'custom_ctrl'):
            _integer(getattr(self, name), 0, 1, name)
        _integer(self.support, 0, 3, 'support bits'); _integer(self.broken_net_http, 0, 63, 'broken-network bits')
        _integer(self.alarm_type_url, 0, 7, 'URL bits')
        return self


def setup_param_abi(param=None, *, v50=False):
    """NET_DVR_SETUPALARM_PARAM (20 bytes) or _V50 (148 bytes), little-endian C layout."""
    p = (param or SetupAlarmParam()).validated(); size = SETUPALARM_V50_SIZE if v50 else SETUPALARM_SIZE
    raw = bytearray(size)
    struct.pack_into('<I8BHB3xBB', raw, 0, size, p.level, p.alarm_info_type, p.ret_alarm_type_v40, p.ret_dev_info_version,
                     p.ret_vqd_alarm_type, p.face_alarm_detection, p.support, p.broken_net_http, p.task_no, p.deploy_type,
                     p.alarm_type_url, p.custom_ctrl)
    return bytes(raw)


def setup_param_from_abi(raw):
    if not isinstance(raw, (bytes, bytearray)) or len(raw) not in (SETUPALARM_SIZE, SETUPALARM_V50_SIZE):
        raise ValueError('Invalid SETUPALARM structure size.')
    size, *values = struct.unpack_from('<I8BHB3xBB', raw)
    if size != len(raw):
        raise ValueError('SETUPALARM dwSize does not match the structure.')
    return SetupAlarmParam(*values).validated()


# Login gates (measured 2026-11-30, tools/alarm_login_gates_capture.py: every bit of the second
# login reply set alone on the synthetic body). The bare 0x111020 above holds only while these
# bits are clear: byte 64 bit 2 -> the SDK sends 0x111020 with a 20-byte tail (BE32 20, then the
# SETUPALARM fields), byte 100 bit 5 -> 0x111021 with a 156-byte tail (274 with the V50
# subscription), for every SetupAlarmChan version. Those tails were not measured field by field:
# the native arming refuses such a login (nothing sent).
ARM_LOGIN_GATES = ((64, 2), (100, 5))
# NET_DVR_AlarmSetupRequest: byte 100 bit 4 -> 0x111021 instead of 0x111020; byte 86 bit 7 -> the
# 32-byte tail transformed (a 16-byte block repeated: the same bit transforms SET tails). Not
# measured further: refused natively.
SETUP_REQUEST_LOGIN_GATES = ((86, 7), (100, 4))


class ArmingNotMeasured(AlarmError):
    """The login reply selects an arming form that was not measured: nothing was sent."""


def check_login_gates(device, gates):
    """Refuse before any I/O unless the session's second login reply (``device.login_info``,
    as camera_native.Session keeps it) has every bit of ``gates`` clear."""
    info = getattr(device, 'login_info', None)
    if type(info) not in (bytes, bytearray) or len(info) <= max(byte for byte, _bit in gates):
        raise ArmingNotMeasured('The login reply is needed to choose the arming form: nothing sent.', outcome='login_info_missing')
    for byte, bit in gates:
        if info[byte] >> bit & 1:
            raise ArmingNotMeasured('This login selects an arming form that was not measured (login byte %d bit %d): nothing sent.'
                                    % (byte, bit), outcome='not_measured')


def arm_request(device):
    """The measured arming packet: control command 0x111020, no tail (all API versions), for a
    login whose ARM_LOGIN_GATES bits are clear; ArmingNotMeasured otherwise."""
    check_login_gates(device, ARM_LOGIN_GATES)
    return device.command(ARM_COMMAND)


# --- NET_DVR_ALARMER ---

@dataclass(frozen=True)
class Alarmer:
    """SDK callback device information. Valid flags follow the measured SDK pattern."""
    user_id: int = 0
    serial: bytes = b''
    device_ip: str = ''
    link_port: int = 8000
    socket_ip: str = ''
    device_name: bytes = b''
    mac: bytes = b''
    device_version: int | None = None

    def abi(self):
        if type(self.user_id) is not int or not -2 ** 31 <= self.user_id < 2 ** 31:
            raise ValueError('Invalid user id.')
        serial, name = bytes(self.serial)[:47], bytes(self.device_name)[:31]
        if self.mac and len(self.mac) != 6:
            raise ValueError('Invalid MAC address.')
        raw = bytearray(ALARMER_SIZE)
        raw[0:8] = bytes((1, 1 if serial else 0, 0 if self.device_version is None else 1, 1 if name else 0,
                          1 if self.mac else 0, 1, 1 if self.device_ip else 0, 1 if self.socket_ip else 0))
        struct.pack_into('<i', raw, 8, self.user_id); raw[12:12 + len(serial)] = serial
        struct.pack_into('<I', raw, 60, self.device_version or 0); raw[64:64 + len(name)] = name
        raw[96:96 + len(self.mac)] = bytes(self.mac); struct.pack_into('<H', raw, 102, _integer(self.link_port, 0, 65535, 'port'))
        for offset, text in ((104, self.device_ip), (232, self.socket_ip)):
            data = text.encode('ascii')[:127]; raw[offset:offset + len(data)] = data
        raw[360] = 1 if ':' in self.device_ip else 0
        return bytes(raw)


# --- pushed alarm frames ---

@dataclass(frozen=True)
class AlarmMessage:
    """One delivered alarm: SDK lCommand, pAlarmInfo bytes (pointers zeroed) and decoded view.

    ``alarm_data`` carries what the SDK puts behind NET_DVR_ALARMINFO_V40.pAlarmData
    (little-endian DWORD lists, then picture bytes); the pointer fields in ``buffer`` are 0.
    """
    command: int
    buffer: bytes
    decoded: dict
    alarm_data: bytes = b''


def _bits_lsb(data, count):
    """Byte stream, least significant bit first: bit b of byte j is entry 8*j+b."""
    return [(data[i >> 3] >> (i & 7)) & 1 if (i >> 3) < len(data) else 0 for i in range(count)]


def _lowest(bits):
    return next((i for i, bit in enumerate(bits) if bit), 0)


def _set_entries(values):
    return [i + 1 for i, value in enumerate(values) if value]


def _decode_v1(payload):
    kind, inputs, outputs, relate, channels, disks = struct.unpack_from('!6I', payload)
    word_bits = lambda word, count: [(word >> i) & 1 for i in range(count)]
    out, rel, chan, disk = word_bits(outputs, 4), word_bits(relate, 16), word_bits(channels, 16), word_bits(disks, 16)
    number = _lowest(word_bits(inputs, 32))
    buffer = struct.pack('<2I4I16I16I16I', kind, number, *out, *rel, *chan, *disk)
    return buffer, {'alarm_type': kind, 'alarm_input': number, 'alarm_outputs': _set_entries(out),
                    'record_channels': _set_entries(rel), 'channels': _set_entries(chan), 'disks': _set_entries(disk)}


def _decode_v30(payload):
    kind = struct.unpack_from('!I', payload)[0]
    number = _lowest(_bits_lsb(payload[4:24], 160))
    out, rel, chan, disk = (_bits_lsb(payload[a:a + n], m) for a, n, m in ((36, 12, 96), (52, 8, 64), (68, 8, 64), (84, 5, 33)))
    buffer = struct.pack('<2I', kind, number) + bytes(out) + bytes(rel) + bytes(chan) + bytes(disk) + b'\0\0\0'
    return buffer, {'alarm_type': kind, 'alarm_input': number, 'alarm_outputs': _set_entries(out),
                    'record_channels': _set_entries(rel), 'channels': _set_entries(chan), 'disks': _set_entries(disk)}


def _decode_alarmhost(payload):
    kind = struct.unpack_from('!I', payload)[0]; inputs = _bits_lsb(payload[4:68], 512)
    buffer = struct.pack('<I', kind) + bytes(inputs) + bytes(ALARMHOST_INFO_SIZE - 516)
    return buffer, {'alarm_type': kind, 'alarm_inputs': _set_entries(inputs)}


def _time_ex(raw):
    year = struct.unpack_from('!H', raw)[0]
    return struct.pack('<H', year) + bytes(raw[2:8]), {'year': year, 'month': raw[2], 'day': raw[3], 'hour': raw[4], 'minute': raw[5], 'second': raw[6]}


def _decode_v40(payload):
    kind = struct.unpack_from('!I', payload)[0]
    if kind in V40_UNMEASURED_TYPES:
        raise AlarmFrameError('unsupported', 'V40 alarm type with unmeasured extra data.')
    when, clock = _time_ex(payload[4:12])
    union = bytearray(128); decoded = {'alarm_type': kind, 'time': clock}; data = b''; need = 396
    if kind in V40_IO_TYPES:
        number, outs, recs = struct.unpack_from('!3I', payload, 12)
        if outs > 4096 or recs > 4096:
            raise AlarmFrameError('invalid', 'V40 counts out of bounds.')
        need += 4 * (outs + recs); struct.pack_into('<3I', union, 0, number, outs, recs)
        decoded.update(alarm_input=number, trigger_output_count=outs, trigger_record_count=recs)
    elif kind in V40_CHANNEL_TYPES:
        count, picture = struct.unpack_from('!2I', payload, 12)
        if count > 4096 or picture > MAX_FRAME:
            raise AlarmFrameError('invalid', 'V40 counts out of bounds.')
        need += 4 * count + picture; struct.pack_into('<2I2B', union, 0, count, picture, payload[20], payload[21])
        decoded.update(channel_count=count, picture_length=picture, picture_url=payload[20], target=payload[21])
    elif kind in V40_DISK_TYPES:
        count = struct.unpack_from('!I', payload, 12)[0]
        if count > 4096:
            raise AlarmFrameError('invalid', 'V40 counts out of bounds.')
        need += 4 * count; struct.pack_into('<I', union, 0, count); decoded.update(disk_count=count)
    elif kind == V40_RECORD_HOST_TYPE:
        end, end_clock = _time_ex(payload[16:24]); union[0] = payload[12]; union[4:12] = end
        decoded.update(sub_alarm_type=payload[12], record_end_time=end_clock)
    if len(payload) < need:
        raise AlarmFrameError('short', 'V40 alarm shorter than its declared data.')
    words = (need - 396 - decoded.get('picture_length', 0)) // 4
    values = struct.unpack_from('!%dI' % words, payload, 396)
    data = struct.pack('<%dI' % words, *values) + bytes(payload[396 + 4 * words:need])
    if kind in V40_IO_TYPES:
        outs = decoded['trigger_output_count']; decoded.update(trigger_outputs=list(values[:outs]), trigger_record_channels=list(values[outs:]))
    elif kind in V40_CHANNEL_TYPES:
        decoded.update(channels=list(values), picture=bytes(payload[396 + 4 * words:need]))
    elif kind in V40_DISK_TYPES:
        decoded.update(disks=list(values))
    tail = bytes(payload[140:143]) + b'\0'
    decoded.update(time_difference=tuple(payload[140:143]))
    buffer = struct.pack('<I', kind) + when + b'\0' * 4 + bytes(union) + tail + bytes(4) + bytes(8)
    return buffer, decoded, data


def decode_alarm(wire_type, payload):
    """Decode one pushed payload into an AlarmMessage exactly as the SDK fills pAlarmInfo.

    Raises AlarmFrameError: ``short`` (the SDK then reports lCommand 0x7fff instead; the
    native path does not imitate that message), ``unknown_type`` (the SDK drops it),
    ``unsupported`` (an SDK-known type this module does not parse: not delivered).
    """
    if type(wire_type) is not int or not isinstance(payload, (bytes, bytearray)):
        raise AlarmFrameError('invalid', 'Invalid alarm frame.')
    if wire_type == HEARTBEAT_TYPE:
        raise AlarmFrameError('heartbeat', 'Heartbeat frame.')
    command = WIRE_TYPES.get(wire_type)
    if command is None:
        raise AlarmFrameError('unknown_type', 'Alarm wire type %d not parsed natively.' % wire_type)
    payload = bytes(payload)
    if len(payload) < MIN_PAYLOAD[wire_type]:
        raise AlarmFrameError('short', 'Alarm payload shorter than the structure.')
    if command == COMM_ALARM:
        buffer, decoded = _decode_v1(payload); data = b''
    elif command == COMM_ALARM_V30:
        buffer, decoded = _decode_v30(payload); data = b''
    elif command == COMM_ALARM_ALARMHOST:
        buffer, decoded = _decode_alarmhost(payload); data = b''
    else:
        buffer, decoded, data = _decode_v40(payload)
    decoded['alarm_type_name'] = ALARM_TYPES.get(decoded['alarm_type'], 'unlisted')
    return AlarmMessage(command, buffer, decoded, data)


def push_frame(wire_type, payload):
    """Device-side frame (for loopback tests and fake devices)."""
    return struct.pack('!2I', 8 + len(payload), wire_type) + bytes(payload)


# --- message callbacks (NET_DVR_SetDVRMessageCallBack_V30/_V31/_V50) ---

class MessageCallbacks:
    """Client-side equivalent of the SDK message-callback registry.

    Callbacks receive the SDK argument shape (lCommand, Alarmer, buffer bytes, buffer
    length, user). With any V50 slot set, the global V30/V31 callback is not called
    (measured). Exceptions raised by a callback are counted and never stop the reader.
    """
    def __init__(self):
        self.lock = threading.Lock(); self.global_callback = None; self.slots = {}; self.errors = 0

    def set_v30(self, callback, user=None):
        with self.lock:
            self.global_callback = (callback, user) if callback else None
        return True

    set_v31 = set_v30

    def set_v50(self, index, callback, user=None):
        if type(index) is not int or not 0 <= index <= 15:
            raise AlarmError('Invalid callback index.', SDK_ERROR_PARAMETER)
        with self.lock:
            if callback:
                self.slots[index] = (callback, user)
            else:
                self.slots.pop(index, None)
        return True

    def targets(self):
        with self.lock:
            if self.slots:
                return [self.slots[i] for i in sorted(self.slots)]
            return [self.global_callback] if self.global_callback else []

    def dispatch(self, message, alarmer):
        delivered = 0
        for callback, user in self.targets():
            try:
                callback(message.command, alarmer, message.buffer, len(message.buffer), user)
                delivered += 1
            except Exception:
                with self.lock:
                    self.errors += 1
        return delivered


# --- frame reader shared by the arming connection ---

class FrameReader:
    """Bounded reader of 8-byte-header alarm frames with idle detection."""
    def __init__(self, sock, *, idle_seconds=SDK_IDLE_SECONDS, max_frame=MAX_FRAME, stop=None):
        self.sock = sock; self.idle_seconds = idle_seconds; self.max_frame = max_frame; self.stop = stop or threading.Event()
        self.last = time.monotonic()

    def _exact(self, count):
        data = bytearray()
        while len(data) < count:
            if self.stop.is_set():
                raise AlarmError('Alarm channel closed.', outcome='closed')
            if time.monotonic() - self.last > self.idle_seconds:
                raise AlarmError('Alarm channel idle.', outcome='idle_timeout')
            try:
                chunk = self.sock.recv(min(65536, count - len(data)))
            except socket.timeout:
                continue
            except OSError:
                raise AlarmError('Alarm channel interrupted.', outcome='connection_error') from None
            if not chunk:
                raise AlarmError('Alarm channel closed by the device.', outcome='connection_closed')
            data.extend(chunk); self.last = time.monotonic()
        return bytes(data)

    def frame(self):
        size, kind = struct.unpack('!2I', self._exact(8))
        if not 8 <= size <= self.max_frame:
            raise AlarmError('Invalid alarm frame size.', outcome='invalid_frame')
        return kind, self._exact(size - 8)


def _default_connect(host, timeout):
    return socket.create_connection((host, 8000), timeout=timeout)


class AlarmChannel:
    """NET_DVR_SetupAlarmChan_V30/_V41/_V50 + NET_DVR_CloseAlarmChan_V30 on one session.

    ``device`` is a logged-in camera_native.Session (or compatible): ``host`` and
    ``command(number)``. Arming changes device state, so it needs ``_allow_arming=True``.
    The SETUPALARM parameters are validated for API parity but, as measured, not sent.
    No automatic re-arming (the SDK re-arms after a drop): ``closed_reason`` tells why the
    channel ended. The arming request is sent once; an uncertain outcome is not retried.
    """
    def __init__(self, device, callbacks, *, param=None, v50=False, subscription=b'', alarmer=None,
                 _allow_arming=False, _connect=None, idle_seconds=SDK_IDLE_SECONDS, reply_timeout=5.0, max_frame=MAX_FRAME):
        if _allow_arming is not True:
            raise AlarmError('Arming disabled: pass _allow_arming=True explicitly.')
        if param is not None:
            param.validated()
        if not isinstance(subscription, (bytes, bytearray)) or len(subscription) > 65536 or subscription and not v50:
            raise ValueError('Invalid subscription data.')
        self.device = device; self.callbacks = callbacks; self.connect = _connect or _default_connect
        self.idle_seconds = idle_seconds; self.reply_timeout = reply_timeout; self.max_frame = max_frame
        self.alarmer = alarmer or Alarmer(device_ip=getattr(device, 'host', ''), serial=getattr(device, 'serial', b'') or b'')
        self.sock = None; self.thread = None; self.stop = threading.Event(); self.closed_reason = None
        self.stats = {'frames': 0, 'heartbeats': 0, 'delivered': 0, 'short': 0, 'unknown_type': 0, 'unsupported': 0, 'invalid': 0}

    def open(self):
        if self.sock is not None:
            raise AlarmError('Alarm channel already open.', SDK_ERROR_ORDER)
        packet = arm_request(self.device)
        try:
            sock = self.connect(self.device.host, self.reply_timeout)
        except OSError:
            raise AlarmError('Alarm connection unavailable.', outcome='connection_unavailable') from None
        try:
            sock.settimeout(self.reply_timeout)
            try:
                sock.sendall(packet)
                head = _read_exact(sock, 16)
            except socket.timeout:
                raise AlarmError('No arming reply.', SDK_ERROR_NETWORK_RECV_TIMEOUT, 'timeout') from None
            except OSError:
                raise AlarmError('Arming interrupted.', SDK_ERROR_NETWORK_RECV_TIMEOUT, 'connection_error') from None
            if head is None:
                raise AlarmError('Arming connection closed.', SDK_ERROR_NETWORK_RECV_TIMEOUT, 'connection_closed')
            size, _, status, _ = struct.unpack('!4I', head)
            if size not in (16, 24):
                raise AlarmError('Unmeasured arming reply.', outcome='unmeasured_reply')
            if size == 24 and _read_exact(sock, 8) != bytes(8):
                raise AlarmError('Unmeasured arming reply.', outcome='unmeasured_reply')
            if status != 1:
                raise AlarmError('Arming refused.', ARM_REPLY_ERRORS.get(status), 'refused')
        except Exception:
            _close_socket(sock); raise
        sock.settimeout(1.0); self.sock = sock
        self.thread = threading.Thread(target=self._run, name='native-alarm-reader', daemon=True); self.thread.start()
        return self

    def _run(self):
        reader = FrameReader(self.sock, idle_seconds=self.idle_seconds, max_frame=self.max_frame, stop=self.stop)
        try:
            while not self.stop.is_set():
                kind, payload = reader.frame(); self.stats['frames'] += 1
                try:
                    message = decode_alarm(kind, payload)
                except AlarmFrameError as error:
                    self.stats['heartbeats' if error.kind == 'heartbeat' else error.kind] += 1
                    continue
                if self.callbacks.dispatch(message, self.alarmer):
                    self.stats['delivered'] += 1
        except AlarmError as error:
            self.closed_reason = 'closed' if self.stop.is_set() else error.outcome
        finally:
            _close_socket(self.sock)

    @property
    def is_open(self):
        return bool(self.thread and self.thread.is_alive())

    def close(self):
        """NET_DVR_CloseAlarmChan_V30: no wire command, the connection is closed."""
        if self.sock is None or self.stop.is_set():
            raise AlarmError('Alarm channel not open.', SDK_ERROR_ORDER)
        self.stop.set()
        try:
            self.sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        if self.thread:
            self.thread.join(3)
        self.closed_reason = self.closed_reason or 'closed'
        return True

    def __enter__(self):
        return self.open()

    def __exit__(self, *exc):
        if self.sock is not None and not self.stop.is_set():
            self.close()


def _read_exact(sock, count):
    data = bytearray()
    while len(data) < count:
        chunk = sock.recv(count - len(data))
        if not chunk:
            return None
        data.extend(chunk)
    return bytes(data)


def _close_socket(sock):
    if sock is None:
        return
    try:
        sock.shutdown(socket.SHUT_RDWR)
    except OSError:
        pass
    try:
        sock.close()
    except OSError:
        pass


# --- alarm outputs ---

def _exchange(device, command, tail=b'', *, timeout=5.0, connect=None):
    """One request on its own connection; returns (status, body). Never retried."""
    packet = device.command(command, tail)
    try:
        sock = (connect or _default_connect)(device.host, timeout)
    except OSError:
        raise AlarmError('Connection unavailable.', outcome='connection_unavailable') from None
    try:
        sock.settimeout(timeout)
        try:
            sock.sendall(packet); head = _read_exact(sock, 16)
            if head is None:
                raise AlarmError('Connection closed.', SDK_ERROR_NETWORK_RECV_TIMEOUT, 'connection_closed')
            size, _, status, _ = struct.unpack('!4I', head)
            if not 16 <= size <= 16 + 64:
                raise AlarmError('Unmeasured reply size.', outcome='unmeasured_reply')
            body = _read_exact(sock, size - 16) if size > 16 else b''
            if body is None:
                raise AlarmError('Connection closed.', SDK_ERROR_NETWORK_RECV_TIMEOUT, 'connection_closed')
        except socket.timeout:
            raise AlarmError('No reply.', SDK_ERROR_NETWORK_RECV_TIMEOUT, 'timeout') from None
        except OSError:
            raise AlarmError('Connection interrupted.', outcome='connection_error') from None
    finally:
        _close_socket(sock)
    if status != 1:
        raise AlarmError('Request refused.', ARM_REPLY_ERRORS.get(status), 'refused')
    return body


def decode_alarm_out_v30(body):
    """NET_DVR_ALARMOUTSTATUS_V30.Output[96] from the reply body (measured: <=16 bytes)."""
    if len(body) > 16:
        raise AlarmError('Alarm output reply longer than the structure.', SDK_ERROR_BUFFER_SMALL, 'invalid_reply')
    return bytes(_bits_lsb(bytes(body), MAX_ALARMOUT_V30))


def decode_alarm_out_v1(body):
    """NET_DVR_ALARMOUTSTATUS.Output[4]: big-endian word padded with zeros (measured: <=4 bytes)."""
    if len(body) > 4:
        raise AlarmError('Alarm output reply longer than the structure.', SDK_ERROR_BUFFER_SMALL, 'invalid_reply')
    word = struct.unpack('!I', bytes(body).ljust(4, b'\0'))[0]
    return bytes((word >> i) & 1 for i in range(4))


def get_alarm_out_v30(device, *, _connect=None):
    return decode_alarm_out_v30(_exchange(device, ALARM_OUT_GET_V30, connect=_connect))


def get_alarm_out(device, *, _connect=None):
    return decode_alarm_out_v1(_exchange(device, ALARM_OUT_GET, connect=_connect))


def alarm_out_tail(port, state):
    """NET_DVR_SetAlarmOut tail: port and state as big-endian 32-bit words (SDK sends any LONG)."""
    _integer(port, -2 ** 31, 2 ** 31 - 1, 'alarm output port'); _integer(state, -2 ** 31, 2 ** 31 - 1, 'alarm output state')
    return struct.pack('!ii', port, state)


def set_alarm_out(device, port, state, *, _allow_write=False, _connect=None):
    """NET_DVR_SetAlarmOut. Control-class (drives a relay): needs ``_allow_write=True``.

    The native path accepts only the documented states 0/1 and ports 0..95, 0xff, 0xff00,
    although the SDK itself forwards any value unchecked.
    """
    if _allow_write is not True:
        raise AlarmError('Alarm output control disabled: pass _allow_write=True explicitly.')
    if type(state) is not int or state not in (0, 1) or type(port) is not int or not (0 <= port <= 95 or port in (0xff, 0xff00)):
        raise ValueError('Invalid alarm output request.')
    _exchange(device, ALARM_OUT_SET, alarm_out_tail(port, state), connect=_connect)
    return {'acknowledged': True, 'physical_output_verified': False}


# --- listen mode (NET_DVR_StartListen/_V30, NET_DVR_StopListen/_V30) ---

class AlarmListener:
    """Local TCP server for device-initiated alarm pushes, bound to one chosen address.

    The accepted device-push form is NOT measured (the SDK reset both tried forms), so a
    listener only parses pushes with ``_allow_unmeasured_push_form=True``, using the
    arming-connection frame form as a labelled candidate. Without it, connections from
    authorised sources are closed like the SDK did for both tried forms. Sources outside
    ``allowed_sources`` are closed immediately. Bounded: connections, frame size, idle time.
    """
    def __init__(self, local_address, port, callbacks, *, allowed_sources, max_connections=8,
                 idle_seconds=SDK_IDLE_SECONDS, max_frame=MAX_FRAME, _allow_unmeasured_push_form=False):
        address = ipaddress.ip_address(local_address)
        if address.is_unspecified or address.is_multicast:
            raise ValueError('Bind the listener to one explicit local address.')
        sources = frozenset(str(ipaddress.ip_address(item)) for item in allowed_sources)
        if not sources:
            raise ValueError('At least one authorised source address is required.')
        self.address = str(address); self.port = _integer(port, 0, 65535, 'listen port'); self.callbacks = callbacks
        self.sources = sources; self.max_connections = _integer(max_connections, 1, 64, 'connection limit')
        self.idle_seconds = idle_seconds; self.max_frame = max_frame; self.parse = _allow_unmeasured_push_form is True
        self.sock = None; self.stop = threading.Event(); self.active = set(); self.lock = threading.Lock()
        self.stats = {'accepted': 0, 'refused_source': 0, 'refused_limit': 0, 'delivered': 0, 'frames': 0, 'dropped': 0}

    def start(self):
        if self.sock is not None:
            raise AlarmError('Listener already started.', SDK_ERROR_ORDER)
        family = socket.AF_INET6 if ':' in self.address else socket.AF_INET
        sock = socket.socket(family, socket.SOCK_STREAM)
        try:
            if hasattr(socket, 'SO_EXCLUSIVEADDRUSE'):
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            sock.bind((self.address, self.port)); sock.listen(self.max_connections)
        except OSError:
            sock.close(); raise AlarmError('Listen address unavailable.', SDK_ERROR_PARAMETER, 'bind_failed') from None
        sock.settimeout(.5); self.sock = sock; self.port = sock.getsockname()[1]
        threading.Thread(target=self._accept, name='native-alarm-listen', daemon=True).start()
        return self

    def _accept(self):
        while not self.stop.is_set():
            try:
                conn, peer = self.sock.accept()
            except socket.timeout:
                continue
            except OSError:
                return
            source = str(ipaddress.ip_address(peer[0]))
            with self.lock:
                full = len(self.active) >= self.max_connections
            if source not in self.sources or full or not self.parse:
                self.stats['refused_source' if source not in self.sources else 'refused_limit' if full else 'dropped'] += 1
                _abort(conn); continue
            self.stats['accepted'] += 1
            with self.lock:
                self.active.add(conn)
            threading.Thread(target=self._serve, args=(conn, source), daemon=True).start()

    def _serve(self, conn, source):
        conn.settimeout(1.0); reader = FrameReader(conn, idle_seconds=self.idle_seconds, max_frame=self.max_frame, stop=self.stop)
        alarmer = Alarmer(device_ip=source, link_port=0, socket_ip=source)
        try:
            while not self.stop.is_set():
                kind, payload = reader.frame(); self.stats['frames'] += 1
                try:
                    message = decode_alarm(kind, payload)
                except AlarmFrameError:
                    continue
                if self.callbacks.dispatch(message, alarmer):
                    self.stats['delivered'] += 1
        except AlarmError:
            pass
        finally:
            with self.lock:
                self.active.discard(conn)
            _close_socket(conn)

    def stop_listen(self):
        if self.sock is None or self.stop.is_set():
            raise AlarmError('Listener not running.', SDK_ERROR_ORDER)
        self.stop.set(); _close_socket(self.sock)
        with self.lock:
            for conn in list(self.active):
                _close_socket(conn)
        return True


def _abort(conn):
    try:
        conn.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack('hh', 1, 0))
    except OSError:
        pass
    _close_socket(conn)


class ListenRegistry:
    """Handle table equivalent to NET_DVR_StartListen_V30/StopListen_V30 (measured codes)."""
    listener_class = AlarmListener  # camera_native_alarm_listen.PushListenRegistry parses the measured push form

    def __init__(self):
        self.lock = threading.Lock(); self.listeners = {}; self.next_handle = 0; self.v1 = None

    def start(self, local_address, port, callbacks, **options):
        with self.lock:
            if any(item.port == port and item.address == str(ipaddress.ip_address(local_address)) for item in self.listeners.values()):
                raise AlarmError('Port already listening.', SDK_ERROR_PARAMETER, 'bind_failed')
        listener = self.listener_class(local_address, port, callbacks, **options).start()
        with self.lock:
            handle = self.next_handle; self.next_handle += 1; self.listeners[handle] = listener
        return handle

    def start_v1(self, local_address, port, callbacks, **options):
        """NET_DVR_StartListen: one global listener using the global callbacks; again -> 12."""
        with self.lock:
            if getattr(self, 'v1', None) is not None:
                raise AlarmError('Listener already started.', SDK_ERROR_ORDER)
            self.v1 = self.listener_class(local_address, port, callbacks, **options)
        try:
            self.v1.start()
        except AlarmError:
            self.v1 = None; raise
        return True

    def stop_v1(self):
        """NET_DVR_StopListen: stops the global listener; without one -> 12."""
        with self.lock:
            listener, self.v1 = getattr(self, 'v1', None), None
        if listener is None:
            raise AlarmError('Listener not running.', SDK_ERROR_ORDER)
        return listener.stop_listen()

    def stop(self, handle):
        with self.lock:
            if handle in self.listeners:
                listener = self.listeners.pop(handle)
            elif type(handle) is int and 0 <= handle < self.next_handle:
                raise AlarmError('Listener already stopped.', SDK_ERROR_ORDER)
            else:
                raise AlarmError('Unknown listen handle.', SDK_ERROR_PARAMETER)
        return listener.stop_listen()


# --- session helper ---

def session_class():
    """camera_native.Session subclass that keeps the login serial for NET_DVR_ALARMER."""
    from localcamhub_app.cameras.hikvision import camera_native as native
    from contextlib import contextmanager

    class AlarmSession(native.Session):
        serial = b''

        @contextmanager
        def wire(self, idle=8):
            with super().wire(idle) as transport:
                if self.session_id is None:
                    original = transport.frame
                    def recorded():
                        result = original(); self._login_body = result[3]; return result
                    transport.frame = recorded
                yield transport

        def login(self):
            self._login_body = b''
            super().login()
            body = self._login_body; self._login_body = b''
            self.serial = body[4:48].split(b'\0', 1)[0] if len(body) >= 48 else b''
            return self
    return AlarmSession
