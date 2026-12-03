# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Native alarm listen-mode push form, legacy/V51 callbacks, AlarmSetupRequest, re-arming.

Private interoperability candidate for the rest of the HCNetSDK V6.1.9.4 alarm family;
it imports no proprietary library and no production route uses it. Every fact below was
measured on 2026-11-27 with the original SDK against loopback fake devices and synthetic
data (tools/fn_preview_alarm_sdk_capture.py -> test_fn_preview_alarm_sdk_fixtures.json).
Nothing was checked on a camera; arming must not be used on the owner's cameras without
a separate go-ahead.

Listen mode (NET_DVR_StartListen/_V30), device-initiated push:

* one frame per TCP connection: LITTLE-endian total size (at least 12; a smaller value
  or a big-endian size makes the SDK reset the connection after 4 bytes), then a
  little-endian word whose high 16 bits select the alarm kind (the low 16 bits are
  ignored), then a 124-byte header and the alarm records. The SDK reads exactly
  ``size`` bytes, delivers the alarms and resets the connection; it sends nothing.
* header (offsets in the frame): 8 dwDeviceVersion (LE), 12 device name[32], 44 serial[48],
  92 device IPv4 (little-endian, shown as text), 116 link port (LE16), 118 MAC[6];
  96..115 and 124..131 did not reach the callback. The SDK NET_DVR_ALARMER has
  byUserIDValid 0, lUserID -1, socket IP = the connecting address; bytes 364..365 of
  it changed per connection and are left zero here.
* selector -> lCommand (measured): 3 -> COMM_ALARM with 24-byte records (little endian;
  channel bits 1..16, unlike the arming form), 0x12 -> COMM_ALARM_V30 with 100-byte records,
  0x81 -> COMM_ALARM_ALARMHOST with 132-byte records (both exactly the arming-connection
  payloads), one callback per whole record; 4 and 0x14 -> 0x1500, 0x98 -> 0x4993,
  0xa3 -> 0x4996, 0xa4 -> 0x6121 with the whole record area passed through unchanged.
  Other selectors reached by the SDK (2, 5, 0x18, 0x19, 0x1e, 0x20..0x23, 0x80, 0x8c,
  0x92, 0xf5) convert the data in unmeasured ways and are not delivered natively.

Callbacks: the legacy setters (SetDVRMessCallBack, _EX, _NEW, SetDVRMessageCallBack) share
the one global slot with V30/V31 (the last set wins) and a V50/V51 slot overrides it;
V51 behaves like V50 (indexes 0..15, others error 17, fan-out to every set slot).

AlarmSetupRequest(lUserID, param) sends the arming word 0x111020 with a 32-byte zero tail
(the parameter bytes were not transmitted; measured on a fresh session: after an arm/close in
the same session the SDK left a nonzero byte at tail offset 25; with login byte 100 bit 4 set
it sends 0x111021 and with byte 86 bit 7 a transformed tail, both refused natively), returns
TRUE on a 16-byte ACK and then the SDK closes the connection (one-shot, not an arming
handle); bodies fail with 43, statuses
0/2 with 9/2, a closed connection with 10, a NULL parameter with 17 (local).
SetAlarmSetupResponseCallBack returned TRUE for any argument and was never called.
AlarmJoinedRecord(lUserID, a, b, c, d) sends 0x111208 with the four values as BE32;
statuses 0/2/13, a body and a closed connection fail with 9/2/23/43/10.

Automatic re-arming (SDK default reconnect settings): after about 35 s without any frame
the SDK raises exception 0x8006, opens a new connection and arms again; on success 0x8016.
A refused re-arm is retried every 5 s, a re-arm whose connection closes without a reply
every 10 s, each attempt with 0x8006. Heartbeats (wire type 2) keep the channel alive.
"""
from __future__ import annotations
from dataclasses import dataclass
import ipaddress
import socket
import struct
import threading

from localcamhub_app.cameras.hikvision import camera_native_alarm as alarm

LISTEN_HEADER_SIZE = 132
LISTEN_MIN_SIZE = 12
SELECTOR_SHIFT = 16
COMM_ALARM = alarm.COMM_ALARM
COMM_ALARM_V30 = alarm.COMM_ALARM_V30
COMM_ALARM_ALARMHOST = alarm.COMM_ALARM_ALARMHOST
# Every selector that produced an SDK callback (selector -> lCommand), measured.
SELECTOR_COMMANDS = {
    0x02: 0x1100, 0x03: 0x1100, 0x04: 0x1500, 0x05: 0x1500, 0x12: 0x4000, 0x14: 0x1500, 0x18: 0x1102, 0x19: 0x1103,
    0x1e: 0x2810, 0x20: 0x1120, 0x21: 0x1121, 0x22: 0x1122, 0x23: 0x1123, 0x80: 0x1104, 0x81: 0x1105, 0x8c: 0x1202,
    0x92: 0x4006, 0x98: 0x4993, 0xa3: 0x4996, 0xa4: 0x6121, 0xf5: 0x4992}
RECORD_SELECTORS = {0x03: (COMM_ALARM, 24), 0x12: (COMM_ALARM_V30, 100), 0x81: (COMM_ALARM_ALARMHOST, 132)}
PASSTHROUGH_SELECTORS = frozenset({0x04, 0x14, 0x98, 0xa3, 0xa4})

EXCEPTION_ALARM_RECONNECT = 0x8006
EXCEPTION_ALARM_RECONNECT_SUCCESS = 0x8016
REARM_IDLE_SECONDS = 35
REARM_RETRY_REFUSED = 5
REARM_RETRY_CLOSED = 10

ARM_COMMAND = alarm.ARM_COMMAND
SETUP_REQUEST_TAIL = bytes(32)
JOINED_RECORD_COMMAND = 0x111208
REPLY_ERRORS = {0: 9, 2: 2, 13: 23}  # measured for AlarmSetupRequest (0/2) and AlarmJoinedRecord (0/2/13)
SDK_ERROR_BUFFER = 43
SDK_ERROR_RECV_TIMEOUT = 10


def selector(word):
    return (word >> SELECTOR_SHIFT) & 0xffff


def listen_frame(selector_value, header, records):
    """Device-side frame (for loopback tests and fake devices)."""
    if len(header) != LISTEN_HEADER_SIZE - 8:
        raise ValueError('The listen header is 124 bytes.')
    body = bytes(header) + bytes(records)
    return struct.pack('<II', 8 + len(body), (selector_value & 0xffff) << SELECTOR_SHIFT) + body


def listen_header(*, device_version=0, device_name=b'', serial=b'', device_ip='0.0.0.0', link_port=0, mac=bytes(6)):
    header = bytearray(LISTEN_HEADER_SIZE - 8)
    struct.pack_into('<I', header, 0, device_version)
    header[4:4 + len(device_name[:32])] = device_name[:32]; header[36:36 + len(serial[:48])] = serial[:48]
    header[84:88] = ipaddress.IPv4Address(device_ip).packed[::-1]
    struct.pack_into('<H', header, 108, link_port); header[110:116] = bytes(mac)[:6].ljust(6, b'\0')
    return bytes(header)


@dataclass(frozen=True)
class ListenAlarmer:
    """NET_DVR_ALARMER as the SDK fills it for a listen-mode push (measured layout)."""
    serial: bytes
    device_version: int
    device_name: bytes
    mac: bytes
    link_port: int
    device_ip: str
    socket_ip: str

    def abi(self):
        raw = bytearray(alarm.ALARMER_SIZE)
        raw[0:8] = bytes((0, 1, 1, 1, 1, 1, 1, 1))
        struct.pack_into('<i', raw, 8, -1); raw[12:60] = self.serial
        struct.pack_into('<I', raw, 60, self.device_version); raw[64:96] = self.device_name
        raw[96:102] = self.mac; struct.pack_into('<H', raw, 102, self.link_port)
        for offset, text in ((104, self.device_ip), (232, self.socket_ip)):
            data = text.encode('ascii')[:127]; raw[offset:offset + len(data)] = data
        return bytes(raw)


def parse_alarmer(frame, socket_ip):
    ip = str(ipaddress.IPv4Address(bytes(frame[92:96])[::-1]))
    return ListenAlarmer(serial=bytes(frame[44:92]), device_version=struct.unpack_from('<I', frame, 8)[0], device_name=bytes(frame[12:44]),
                         mac=bytes(frame[118:124]), link_port=struct.unpack_from('<H', frame, 116)[0], device_ip=ip, socket_ip=socket_ip)


def decode_comm_alarm(record):
    """24-byte listen record -> NET_DVR_ALARMINFO (216 bytes). Little-endian words; channel
    bits 1..16 (bit 0 ignored), outputs bits 0..3, record channels and disks bits 0..15."""
    kind, inputs, outputs, relate, channels, disks = struct.unpack_from('<6I', record)
    bits = lambda word, count, first=0: [(word >> (first + i)) & 1 for i in range(count)]  # noqa: E731
    out, rel, chan, disk = bits(outputs, 4), bits(relate, 16), bits(channels, 16, 1), bits(disks, 16)
    number = next((i for i in range(32) if (inputs >> i) & 1), 0)
    buffer = struct.pack('<2I4I16I16I16I', kind, number, *out, *rel, *chan, *disk)
    return buffer, {'alarm_type': kind, 'alarm_input': number, 'alarm_outputs': alarm._set_entries(out),
                    'record_channels': alarm._set_entries(rel), 'channels': alarm._set_entries(chan), 'disks': alarm._set_entries(disk),
                    'alarm_type_name': alarm.ALARM_TYPES.get(kind, 'unlisted')}


def parse_listen_frame(frame, socket_ip):
    """One whole frame (size word included) -> (ListenAlarmer, [AlarmMessage]).

    Raises alarm.AlarmFrameError: ``short`` (no header or no complete record),
    ``unknown_type`` (a selector the SDK did not deliver), ``unsupported`` (an SDK-delivered
    selector whose conversion is not measured).
    """
    frame = bytes(frame)
    if len(frame) < LISTEN_HEADER_SIZE or struct.unpack_from('<I', frame)[0] != len(frame):
        raise alarm.AlarmFrameError('short', 'Listen frame shorter than its header.')
    kind = selector(struct.unpack_from('<I', frame, 4)[0]); records = frame[LISTEN_HEADER_SIZE:]
    alarmer = parse_alarmer(frame, socket_ip)
    if kind in PASSTHROUGH_SELECTORS:
        if not records:
            raise alarm.AlarmFrameError('short', 'Empty listen record area.')
        return alarmer, [alarm.AlarmMessage(SELECTOR_COMMANDS[kind], records, {'selector': kind, 'raw': True})]
    if kind not in RECORD_SELECTORS:
        raise alarm.AlarmFrameError('unsupported' if kind in SELECTOR_COMMANDS else 'unknown_type', 'Listen selector not parsed natively.')
    command, size = RECORD_SELECTORS[kind]; messages = []
    for start in range(0, len(records) - size + 1, size):
        record = records[start:start + size]
        if command == COMM_ALARM:
            buffer, decoded = decode_comm_alarm(record)
            messages.append(alarm.AlarmMessage(command, buffer, decoded))
        else:
            messages.append(alarm.decode_alarm(104 if command == COMM_ALARM_V30 else 130, record))
    if not messages:
        raise alarm.AlarmFrameError('short', 'No complete listen record.')
    return alarmer, messages


class PushListener(alarm.AlarmListener):
    """AlarmListener that parses the measured listen-mode push form.

    One frame per connection: read the LE size word (12..max_frame, otherwise the
    connection is reset like the SDK does), read exactly that many bytes, deliver the
    alarms to the callbacks with a ListenAlarmer, then reset the connection.
    """
    def __init__(self, local_address, port, callbacks, *, allowed_sources, **options):
        options.pop('_allow_unmeasured_push_form', None)
        super().__init__(local_address, port, callbacks, allowed_sources=allowed_sources, _allow_unmeasured_push_form=True, **options)
        self.stats.update({'short': 0, 'unsupported': 0, 'unknown_type': 0, 'invalid': 0})

    def _serve(self, conn, source):
        conn.settimeout(1.0); reader = alarm.FrameReader(conn, idle_seconds=self.idle_seconds, max_frame=self.max_frame, stop=self.stop)
        try:
            size = struct.unpack('<I', reader._exact(4))[0]
            if not LISTEN_MIN_SIZE <= size <= self.max_frame:
                self.stats['invalid'] += 1; return
            frame = struct.pack('<I', size) + reader._exact(size - 4); self.stats['frames'] += 1
            try:
                alarmer, messages = parse_listen_frame(frame, source)
            except alarm.AlarmFrameError as error:
                self.stats[error.kind if error.kind in self.stats else 'invalid'] += 1; return
            for message in messages:
                if self.callbacks.dispatch(message, alarmer):
                    self.stats['delivered'] += 1
        except alarm.AlarmError:
            pass
        finally:
            with self.lock:
                self.active.discard(conn)
            alarm._abort(conn)


class PushListenRegistry(alarm.ListenRegistry):
    """StartListen/_V30 handle table (measured codes) whose listeners parse the push form."""
    listener_class = PushListener


# --- legacy and V51 message callbacks ---------------------------------------------------

class LegacyCallbacks(alarm.MessageCallbacks):
    """MessageCallbacks with the legacy argument shapes and the V51 slots.

    Legacy shapes: mess(lCommand, device_ip, buffer, length); mess_ex(lCommand, user_id,
    buffer, length); mess_new(lCommand, device_ip, buffer, length, link_port);
    message(lCommand, device_ip, buffer, length, user). They share the global slot with
    set_v30/set_v31 (last set wins, measured); any V50/V51 slot overrides it.
    """
    def _wrap(self, callback, shape, user):
        if not callback:
            return None
        def call(command, alarmer, buffer, length, _user, callback=callback):
            ip = getattr(alarmer, 'device_ip', ''); uid = getattr(alarmer, 'user_id', -1)
            if shape == 'mess':
                return callback(command, ip, buffer, length)
            if shape == 'mess_ex':
                return callback(command, uid, buffer, length)
            if shape == 'mess_new':
                return callback(command, ip, buffer, length, getattr(alarmer, 'link_port', 0))
            return callback(command, ip, buffer, length, user)
        return call

    def set_mess(self, callback):
        return self.set_v30(self._wrap(callback, 'mess', None))

    def set_mess_ex(self, callback):
        return self.set_v30(self._wrap(callback, 'mess_ex', None))

    def set_mess_new(self, callback):
        return self.set_v30(self._wrap(callback, 'mess_new', None))

    def set_message(self, callback, user=None):
        return self.set_v30(self._wrap(callback, 'message', user))

    set_v51 = alarm.MessageCallbacks.set_v50


# --- AlarmSetupRequest, SetAlarmSetupResponseCallBack, AlarmJoinedRecord ---------------

class SetupResponseCallbacks:
    """SetAlarmSetupResponseCallBack: stores the callback; the SDK returned TRUE for any
    argument and never called it on the bench, so this registry never calls it either."""
    def __init__(self):
        self.callback = None

    def set(self, callback, user=None):
        self.callback = (callback, user) if callback else None
        return True


def _one_shot(device, command, tail, *, timeout, connect, max_body=0):
    packet = device.command(command, tail)
    try:
        sock = (connect or alarm._default_connect)(device.host, timeout)
    except OSError:
        raise alarm.AlarmError('Connection unavailable.', outcome='connection_unavailable') from None
    try:
        sock.settimeout(timeout)
        try:
            sock.sendall(packet); head = alarm._read_exact(sock, 16)
        except socket.timeout:
            raise alarm.AlarmError('No reply.', SDK_ERROR_RECV_TIMEOUT, 'timeout') from None
        except OSError:
            raise alarm.AlarmError('Connection interrupted.', outcome='connection_error') from None
        if head is None:
            raise alarm.AlarmError('Connection closed.', SDK_ERROR_RECV_TIMEOUT, 'connection_closed')
        size, _, status, _ = struct.unpack('!4I', head)
        if status == 1 and size > 16:
            raise alarm.AlarmError('Reply body not accepted by the SDK.', SDK_ERROR_BUFFER, 'refused')
        if size != 16:
            raise alarm.AlarmError('Unmeasured reply.', outcome='unmeasured_reply')
        if status != 1:
            raise alarm.AlarmError('Request refused.', REPLY_ERRORS.get(status), 'refused')
        return True
    finally:
        alarm._close_socket(sock)


def alarm_setup_request(device, param, *, timeout=5.0, _allow_arming=False, _connect=None):
    """NET_DVR_AlarmSetupRequest: one-shot 0x111020 + 32 zero bytes; TRUE on a 16-byte ACK.
    ``param`` must not be None (the SDK fails locally with 17); its bytes are not sent."""
    if _allow_arming is not True:
        raise alarm.AlarmError('Arming disabled: pass _allow_arming=True explicitly.')
    if param is None:
        raise alarm.AlarmError('Setup parameter required.', alarm.SDK_ERROR_PARAMETER)
    # login byte 100 bit 4 (0x111021) or byte 86 bit 7 (transformed tail): not measured, refused, nothing sent
    alarm.check_login_gates(device, alarm.SETUP_REQUEST_LOGIN_GATES)
    return _one_shot(device, ARM_COMMAND, SETUP_REQUEST_TAIL, timeout=timeout, connect=_connect)


def joined_record_tail(a, b, c, d):
    """Four 32-bit arguments as big-endian words (the SDK keeps the low 32 bits)."""
    for value in (a, b, c, d):
        if type(value) is not int:
            raise ValueError('Joined-record arguments are integers.')
    return struct.pack('!4I', *(value & 0xffffffff for value in (a, b, c, d)))


def alarm_joined_record(device, a, b, c, d, *, timeout=5.0, _allow_control=False, _connect=None):
    """NET_DVR_AlarmJoinedRecord: 0x111208 + four BE32 words; status 1 -> True.
    Starts a linked recording on the device: needs ``_allow_control=True``."""
    if _allow_control is not True:
        raise alarm.AlarmError('Joined recording disabled: pass _allow_control=True explicitly.')
    return _one_shot(device, JOINED_RECORD_COMMAND, joined_record_tail(a, b, c, d), timeout=timeout, connect=_connect)


# --- automatic re-arming --------------------------------------------------------------------

class ReArmingAlarmChannel:
    """SetupAlarmChan with the SDK's automatic re-arming (opt-in).

    Wraps alarm.AlarmChannel. When the channel ends because of silence (35 s) or a closed
    connection, ``exception_callback(0x8006)`` is called and a NEW channel is armed; on
    success 0x8016. A refused re-arm is retried after 5 s, a re-arm without reply after
    10 s (the SDK intervals with its default reconnect settings). Each attempt is a new
    arming on a new connection; ``close()`` stops everything. Needs ``_allow_arming=True``.

    ``close()`` wins over a re-arm in flight: the state lock decides, a channel armed after
    close() is closed at once by the watcher (no 0x8016, not counted), and no further
    re-arm starts. The retry pauses wait on the stop event unless ``_sleep`` is given.
    """
    def __init__(self, device, callbacks, *, exception_callback=None, _allow_arming=False, _sleep=None,
                 retry_refused=REARM_RETRY_REFUSED, retry_closed=REARM_RETRY_CLOSED, **options):
        if _allow_arming is not True:
            raise alarm.AlarmError('Arming disabled: pass _allow_arming=True explicitly.')
        self.device = device; self.callbacks = callbacks; self.options = options; self.exception_callback = exception_callback
        self.stop = threading.Event(); self.channel = None; self.thread = None; self.attempts = 0; self.rearms = 0
        self.sleep = self.stop.wait if _sleep is None else _sleep
        self.retry_refused = retry_refused; self.retry_closed = retry_closed
        self._state = threading.Lock(); self.discarded = 0  # channels armed after close(), closed at once

    def _new(self):
        return alarm.AlarmChannel(self.device, self.callbacks, _allow_arming=True, **self.options)

    def _notify(self, kind):
        if self.exception_callback:
            try:
                self.exception_callback(kind)
            except Exception:
                pass

    def open(self):
        with self._state:
            if self.stop.is_set():
                raise alarm.AlarmError('Alarm channel already closed.')
        channel = self._new().open()
        with self._state:
            closed = self.stop.is_set()
            if not closed:
                self.channel = channel
        if closed:
            channel.close(); raise alarm.AlarmError('Alarm channel closed while arming.')
        self.thread = threading.Thread(target=self._watch, name='native-alarm-rearm', daemon=True); self.thread.start()
        return self

    def _adopt(self, channel):
        """Install a just-armed channel unless close() came first; then close it here."""
        with self._state:
            closed = self.stop.is_set()
            if not closed:
                self.channel = channel
        if closed:
            self.discarded += 1
            channel.close()
            return False
        return True

    def _watch(self):
        while not self.stop.is_set():
            current = self.channel
            if current.thread:
                current.thread.join(.5)
            if current.is_open or self.stop.is_set():
                continue
            while not self.stop.is_set():
                self._notify(EXCEPTION_ALARM_RECONNECT); self.attempts += 1
                try:
                    channel = self._new().open()
                except alarm.AlarmError as error:
                    if self.stop.is_set():
                        return
                    self.sleep(self.retry_refused if error.outcome == 'refused' else self.retry_closed)
                    continue
                if not self._adopt(channel):
                    return
                self.rearms += 1; self._notify(EXCEPTION_ALARM_RECONNECT_SUCCESS); break

    def close(self):
        with self._state:
            self.stop.set()
            channel = self.channel
        if channel is not None and channel.is_open:
            channel.close()
        if self.thread and self.thread is not threading.current_thread():
            self.thread.join(3)
        return True
