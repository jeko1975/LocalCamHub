# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Native transparent serial channel (RS-232/RS-485) of the HCNetSDK V6.1.9.4 serial family.

Private candidate; imports no proprietary library and is used by no production route.
The owner's cameras do not declare serial ports (docs/camera-capability-audit.json lists
only the RS232workModeChange node, without ports), so nothing here can be exercised on
them. Measured on 2026-11-27 against the original SDK on a loopback fake device
(tools/serial_sdk_capture.py, test_serial_sdk_fixtures.json):

* NET_DVR_SerialStart(user, port 1=RS-232 / 2=RS-485) and NET_DVR_SerialStart_V40
  (NET_DVR_SERIALSTART_V40, 264 bytes) open a new connection to port 8000 and send control
  command 0x30600 with the port type as a 4-byte big-endian tail; bySerialNum is not sent.
* NET_DVR_SerialSend(handle, channel, data) writes on that connection frames of an 8-byte
  big-endian header (8 + length, channel) and the data, in chunks of at most 1016 bytes.
* NET_DVR_SerialStop sends nothing and resets the connection; a second stop fails with 12.
* Reply status 0, 2 and 13 to 0x30600/0x30601 fail with SDK errors 9, 2 and 23.
* NET_DVR_SendTo232Port and NET_DVR_SendToSerialPort send control command 0x30601 on a
  short connection with tail (port type, port index, data); SendTo232Port uses (1, 0).
  More than 1016 bytes fails locally with SDK error 17.
* Device-to-client data (measured later, tools/fn_preview_alarm_sdk_capture.py): frames
  of a big-endian header (8 + length, type 20) and the data. Each frame reaches the
  callback whole (0 to 70,000 bytes tried, an empty frame too); the V40 callback gets
  lChannel = the serial type given to SerialStart_V40 (bySerialNum is not used), the V1
  callback its dwUser. Type 2 (heartbeat), type 1 (the send-form mirror), every other
  type 0..63 and little-endian headers are dropped by the SDK, and so they are here.

Sending serial data drives external equipment: every send path needs ``_allow_serial=True``.
"""
from __future__ import annotations
import socket
import struct
import threading

START_COMMAND = 0x30600
SEND_DIRECT_COMMAND = 0x30601
RS232, RS485 = 1, 2
MAX_CHUNK = 1016
RECEIVE_TYPE = 20  # measured device-to-client data frame type
SERIALSTART_V40_SIZE = 264
SDK_ERROR_PARAMETER = 17
SDK_ERROR_ORDER = 12
START_REPLY_ERRORS = {0: 9, 2: 2, 13: 23}  # measured for 0x30600 and 0x30601; other statuses fail with no SDK code


class SerialError(Exception):
    def __init__(self, message, sdk_error=None, outcome=None):
        super().__init__(message); self.sdk_error = sdk_error; self.outcome = outcome


def _integer(value, low, high, name):
    if type(value) is not int or not low <= value <= high:
        raise ValueError('Invalid %s.' % name)
    return value


def serialstart_v40_abi(serial_type, serial_number=0):
    """NET_DVR_SERIALSTART_V40 (dwSize, dwSerialType, bySerialNum, byRes[255])."""
    _integer(serial_type, 1, 2, 'serial type'); _integer(serial_number, 0, 255, 'serial number')
    raw = bytearray(SERIALSTART_V40_SIZE); struct.pack_into('<IIB', raw, 0, SERIALSTART_V40_SIZE, serial_type, serial_number)
    return bytes(raw)


def serialstart_v40_from_abi(raw):
    if not isinstance(raw, (bytes, bytearray)) or len(raw) != SERIALSTART_V40_SIZE:
        raise ValueError('Invalid NET_DVR_SERIALSTART_V40 size.')
    size, kind, number = struct.unpack_from('<IIB', raw)
    if size != SERIALSTART_V40_SIZE:
        raise ValueError('Invalid NET_DVR_SERIALSTART_V40 dwSize.')
    return _integer(kind, 1, 2, 'serial type'), number


def start_tail(serial_type):
    return struct.pack('!I', _integer(serial_type, 1, 2, 'serial type'))


def send_frames(channel, data):
    """NET_DVR_SerialSend bytes for one call: 1016-byte chunks, header (8+n, channel)."""
    _integer(channel, -2 ** 31, 2 ** 31 - 1, 'serial channel')
    if not isinstance(data, (bytes, bytearray)) or not data:
        raise ValueError('Serial data must be non-empty bytes.')
    out = bytearray()
    for start in range(0, len(data), MAX_CHUNK):
        chunk = bytes(data[start:start + MAX_CHUNK]); out += struct.pack('!Ii', 8 + len(chunk), channel) + chunk
    return bytes(out)


def direct_tail(serial_type, serial_index, data):
    """NET_DVR_SendToSerialPort / SendTo232Port tail (type, index, data)."""
    _integer(serial_type, 0, 0xffffffff, 'serial type'); _integer(serial_index, 0, 0xffffffff, 'serial index')
    if not isinstance(data, (bytes, bytearray)) or not data:
        raise ValueError('Serial data must be non-empty bytes.')
    if len(data) > MAX_CHUNK:
        raise SerialError('Serial data longer than 1016 bytes.', SDK_ERROR_PARAMETER, 'too_long')
    return struct.pack('!II', serial_type, serial_index) + bytes(data)


def _connect(host, timeout):
    return socket.create_connection((host, 8000), timeout=timeout)


def _exact(sock, count):
    data = bytearray()
    while len(data) < count:
        chunk = sock.recv(count - len(data))
        if not chunk:
            return None
        data.extend(chunk)
    return bytes(data)


def _close(sock):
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


def _ack(sock):
    head = _exact(sock, 16)
    if head is None:
        raise SerialError('Connection closed before the reply.', outcome='connection_closed')
    size, _, status, _ = struct.unpack('!4I', head)
    if size != 16:
        raise SerialError('Unmeasured reply size.', outcome='unmeasured_reply')
    if status != 1:
        raise SerialError('Request refused.', START_REPLY_ERRORS.get(status), 'refused')


class SerialChannel:
    """NET_DVR_SerialStart(_V40) / SerialSend / SerialStop on a logged-in session.

    ``callback(handle, channel, data, length, user)`` follows the V40 callback shape
    (channel = serial type, as measured); the V1 shape (handle, data, length, user) is
    obtained with ``v1_callback=True``. Received frames are bounded by ``max_frame``.
    """
    def __init__(self, device, serial_type, *, callback=None, user=None, v1_callback=False, handle=0,
                 _allow_serial=False, _connect=None, timeout=5.0, _allow_unmeasured_receive_form=False, max_frame=1 << 20):
        if _allow_serial is not True:
            raise SerialError('Serial transparent channel disabled: pass _allow_serial=True explicitly.')
        self.device = device; self.serial_type = _integer(serial_type, 1, 2, 'serial type'); self.callback = callback
        self.user = user; self.v1 = v1_callback is True; self.handle = handle; self.connect = _connect or _connect_default
        self.timeout = timeout; self.max_frame = max(int(max_frame), 8)  # _allow_unmeasured_receive_form: obsolete, ignored
        self.sock = None; self.stop_event = threading.Event(); self.lock = threading.Lock(); self.thread = None
        self.stats = {'sent_frames': 0, 'received_frames': 0, 'ignored_bytes': 0}

    def start(self):
        if self.sock is not None:
            raise SerialError('Serial channel already started.', SDK_ERROR_ORDER)
        packet = self.device.command(START_COMMAND, start_tail(self.serial_type))
        try:
            sock = self.connect(self.device.host, self.timeout)
        except OSError:
            raise SerialError('Serial connection unavailable.', outcome='connection_unavailable') from None
        try:
            sock.settimeout(self.timeout); sock.sendall(packet); _ack(sock)
        except (OSError, SerialError) as error:
            _close(sock)
            if isinstance(error, SerialError):
                raise
            raise SerialError('Serial start interrupted.', outcome='connection_error') from None
        sock.settimeout(1.0); self.sock = sock
        self.thread = threading.Thread(target=self._read, name='native-serial-reader', daemon=True); self.thread.start()
        return self

    def _read(self):
        buffer = bytearray()
        while not self.stop_event.is_set():
            try:
                chunk = self.sock.recv(65536)
            except socket.timeout:
                continue
            except OSError:
                return
            if not chunk:
                return
            buffer += chunk
            while len(buffer) >= 8:
                size, kind = struct.unpack_from('!II', buffer)
                if not 8 <= size <= self.max_frame:
                    self.stats['ignored_bytes'] += len(buffer); buffer.clear(); return
                if len(buffer) < size:
                    break
                data = bytes(buffer[8:size]); del buffer[:size]
                if kind != RECEIVE_TYPE:
                    self.stats['ignored_bytes'] += size; continue
                self.stats['received_frames'] += 1
                if self.callback:
                    try:
                        if self.v1:
                            self.callback(self.handle, data, len(data), self.user)
                        else:
                            self.callback(self.handle, self.serial_type, data, len(data), self.user)
                    except Exception:
                        pass

    def send(self, channel, data):
        """NET_DVR_SerialSend. One write; an interrupted write is not retried."""
        if self.sock is None or self.stop_event.is_set():
            raise SerialError('Serial channel not started.', SDK_ERROR_ORDER)
        frames = send_frames(channel, data)
        with self.lock:
            try:
                self.sock.sendall(frames)
            except OSError:
                raise SerialError('Serial send interrupted: check the device before resending.', outcome='uncertain') from None
        self.stats['sent_frames'] += (len(data) + MAX_CHUNK - 1) // MAX_CHUNK
        return True

    def stop(self):
        """NET_DVR_SerialStop: no wire command, the connection is reset (as the SDK does)."""
        if self.sock is None or self.stop_event.is_set():
            raise SerialError('Serial channel not started.', SDK_ERROR_ORDER)
        self.stop_event.set()
        try:
            self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack('hh', 1, 0))
        except OSError:
            pass
        try:
            self.sock.close()
        except OSError:
            pass
        if self.thread:
            self.thread.join(3)
        return True


_connect_default = _connect


def send_to_serial_port(device, serial_type, serial_index, data, *, _allow_serial=False, _connect=None, timeout=5.0):
    """NET_DVR_SendToSerialPort (no transparent channel). Needs ``_allow_serial=True``."""
    if _allow_serial is not True:
        raise SerialError('Serial send disabled: pass _allow_serial=True explicitly.')
    _integer(serial_type, 1, 2, 'serial type')
    tail = direct_tail(serial_type, serial_index, data)
    packet = device.command(SEND_DIRECT_COMMAND, tail)
    try:
        sock = (_connect or _connect_default)(device.host, timeout)
    except OSError:
        raise SerialError('Serial connection unavailable.', outcome='connection_unavailable') from None
    try:
        sock.settimeout(timeout)
        try:
            sock.sendall(packet); _ack(sock)
        except socket.timeout:
            raise SerialError('No reply: check the device before resending.', outcome='uncertain') from None
        except OSError:
            raise SerialError('Serial send interrupted: check the device before resending.', outcome='uncertain') from None
    finally:
        _close(sock)
    return {'acknowledged': True, 'delivery_to_serial_device_verified': False}


def send_to_232_port(device, data, *, _allow_serial=False, _connect=None, timeout=5.0):
    """NET_DVR_SendTo232Port: same command with port type 1 and index 0 (measured)."""
    if _allow_serial is not True:
        raise SerialError('Serial send disabled: pass _allow_serial=True explicitly.')
    tail = direct_tail(RS232, 0, data)
    packet = device.command(SEND_DIRECT_COMMAND, tail)
    try:
        sock = (_connect or _connect_default)(device.host, timeout)
    except OSError:
        raise SerialError('Serial connection unavailable.', outcome='connection_unavailable') from None
    try:
        sock.settimeout(timeout)
        try:
            sock.sendall(packet); _ack(sock)
        except (socket.timeout, OSError):
            raise SerialError('Serial send interrupted: check the device before resending.', outcome='uncertain') from None
    finally:
        _close(sock)
    return {'acknowledged': True, 'delivery_to_serial_device_verified': False}


# ---------------------------------------------------------------- transparent parameters
# NET_DVR_GetTransparentParam(lUserID, lpInBuf, dwInSize, lpOutBuf, dwOutSize) and
# NET_DVR_SetTransparentParam(lUserID, lpInBuf, dwInSize): prototypes found black-box on
# 2026-11-27 (tools/rest_functions_sdk_capture.py, test_rest_functions_sdk_fixtures.json;
# loopback fake device, synthetic data). The input bytes are the tail of 0xff1111 (get)
# / 0xff2222 (set) verbatim (family 0x63000000, header bytes 30:32 zero, short
# connection); get accepts an empty input, set refuses it (17). The get reply body is
# copied verbatim into the caller's buffer (an empty body writes nothing); a body longer
# than dwOutSize fails with 43; dwOutSize 0 or a NULL output -> 17. Set: only the empty
# positive ACK is accepted (any body -> 43). Status 0 / 2 / 13 / closed -> 9 / 2 / 23 / 9;
# unknown user -> 47. The payload format is device specific and not interpreted here.
TRANSPARENT_GET = 0xff1111
TRANSPARENT_SET = 0xff2222
TRANSPARENT_REPLY_ERRORS = {0: 9, 2: 2, 13: 23}
SDK_ERROR_BUFFER = 43
SDK_ERROR_RECV = 9
MAX_TRANSPARENT = 2 * 1024 ** 2


def _transparent_exchange(device, command, data):
    if not isinstance(data, (bytes, bytearray)) or len(data) > MAX_TRANSPARENT:
        raise ValueError('Transparent parameter data must be bytes (at most 2 MiB).')
    packet = device.command(command, bytes(data))
    stage = 'connect'
    try:
        with device.wire() as wire:
            stage = 'send'; wire.send(packet)
            stage = 'reply'; return wire.frame()
    except Exception:  # camera_native.NativeError and socket errors
        if stage == 'connect':
            raise SerialError('Connection unavailable: nothing sent.', outcome='not_sent') from None
        raise SerialError('No reply: check the device before resending.', SDK_ERROR_RECV, 'uncertain') from None


def get_transparent_param(device, data, out_size):
    """NET_DVR_GetTransparentParam: the reply body (what the SDK copies to lpOutBuf)."""
    if type(out_size) is not int or not 0 <= out_size <= MAX_TRANSPARENT:
        raise ValueError('Invalid output size.')
    if out_size == 0:
        raise SerialError('Output buffer size 0.', SDK_ERROR_PARAMETER, 'not_sent')
    _family, status, _returned, body = _transparent_exchange(device, TRANSPARENT_GET, data)
    if status != 1:
        raise SerialError('The device refused the request (status %d).' % status, TRANSPARENT_REPLY_ERRORS.get(status), 'refused')
    if len(body) > out_size:
        raise SerialError('Reply longer than the output buffer.', SDK_ERROR_BUFFER, 'acknowledged')
    return body


def set_transparent_param(device, data, *, _allow_write=False):
    """NET_DVR_SetTransparentParam: opaque device-specific data, needs _allow_write=True.
    One request, never retried; only the empty positive ACK counts as accepted."""
    if _allow_write is not True:
        raise SerialError('Transparent parameter write disabled: pass _allow_write=True explicitly.')
    if not isinstance(data, (bytes, bytearray)) or not data:
        raise SerialError('Empty input.', SDK_ERROR_PARAMETER, 'not_sent')
    _family, status, _returned, body = _transparent_exchange(device, TRANSPARENT_SET, data)
    if status != 1:
        raise SerialError('The device refused the request (status %d).' % status, TRANSPARENT_REPLY_ERRORS.get(status), 'refused')
    if body:
        raise SerialError('Reply body not accepted by the SDK: re-read before retrying.', SDK_ERROR_BUFFER, 'uncertain')
    return {'acknowledged': True, 'device_state_verified': False}
