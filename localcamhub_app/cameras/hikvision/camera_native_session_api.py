# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""SDK-like session handles over camera_native.Session (Login/_V30/_V40, Logout, TestDVRAlive).

The original SDK returns integer user IDs and fills NET_DVR_DEVICEINFO(_V30/_V40)
from the 252-byte second login reply; it sends no further command to fill them.
The byte mapping below was measured on HCNetSDK V6.1.9.4 with synthetic reply
bodies (tools/session_sdk_capture.py -> test_session_sdk_fixtures.json): every
output byte is either a copy of one reply byte, zero, or one of two derived bytes
(V30 offset 65 = reply[69] XOR 0xC0, V40 offset 104 = reply[104] AND 7).

Measured SDK checks reproduced here (the native Session does not check them):
the fourth header word of the second reply must have a high byte of at least 4
(else error 11). Reply byte 73 bit 0x40 made the SDK refuse the *synthetic* bench
login with error 154, but on 2026-11-27 a real C6N set that bit in the reply to both
the SDK and the native handshake and the SDK login through a read-only relay
succeeded: the refusal depends on something the bench cannot reproduce (it stayed
154 with the real reply body and real header words), so it is not applied here.
The native Session stays stricter where it already was (null session id, first
channel 1..64, 1..4 channels): those refusals keep its own exception, because the
SDK accepts them and has no error code to mirror.

The login handshake is camera_native's (05013d4b00000001 prefix, the form real
cameras accept). The SDK itself logs in with ...0101 and the client MAC; that is a
documented difference, not reproduced. Logout sends 0x10100 and TestDVRAlive sends
0x10200 with an empty tail on a new connection, as the SDK does; no retry follows an
uncertain send. ActivateDevice (initial password) is destructive-class: only the
first request is serialized and the transport refuses to run without
``_allow_destructive=True``; even then it stops before any password leaves.
"""
from __future__ import annotations
from contextlib import contextmanager
import ipaddress
import struct
import threading
import time
from cryptography.hazmat.primitives import serialization
from localcamhub_app.cameras.hikvision import camera_native as native
from localcamhub_app.cameras.hikvision import camera_native_errors as errors
from localcamhub_app.cameras.hikvision import camera_native_runtime as runtime_module

LOGOUT_COMMAND = 0x10100
ALIVE_COMMAND = 0x10200
ACTIVATE_COMMAND = 0x117100
CONTROL_FAMILY = 0x63000000
INFO_BODY_SIZE = 252
DEVICEINFO_SIZE = 54
DEVICEINFO_V30_SIZE = 80
DEVICEINFO_V40_SIZE = 344
REFUSE_BYTE, REFUSE_MASK, REFUSE_ERROR = 73, 0x40, 154
MIN_SECOND_WORD_HIGH_BYTE = 4
PROTO_FLAG_BYTE, PROTO_BOTH = 73, 2  # source of DEVICEINFO_V30 bytes 57-58 (measured)
MAX_USERS = 2048  # GetSDKAbility dwMaxLoginNum (measured)

# Output offset -> second-reply body offset (measured, see module docstring).
_SERIAL = {i: i + 4 for i in range(48)}
V1_COPY = {**_SERIAL, **{48: 55, 49: 56, 50: 57, 51: 52, 52: 53, 53: 54}}
V30_COPY = {**V1_COPY, **{54: 59, 55: 60, 56: 62, 59: 63, 60: 64, 61: 65, 62: 52, 64: 68, 66: 70, 67: 71, 68: 72,
                            69: 73, 70: 75, 71: 76, 72: 77, 73: 78, 74: 79, 75: 81, 76: 83, 77: 82, 78: 86}}
V40_EXTRA = {82: 80, 88: 124, 90: 125, 92: 131, 93: 130, 94: 129, 95: 128, 96: 135, 97: 134, 98: 133, 99: 132,
             100: 136, 103: 139, 105: 140}
# Field names of the public NET_DVR_DEVICEINFO_V30 header for the offsets used by callers.
V30_FIELDS = {'serial': (0, 48), 'alarm_in': 48, 'alarm_out': 49, 'disks': 50, 'dvr_type': 51, 'channels': 52,
              'start_channel': 53, 'audio_channels': 54, 'ip_channels': 55, 'zero_channels': 56}


def _copy(body, size, table):
    out = bytearray(size)
    for target, source in table.items():
        out[target] = body[source]
    return out


def _check_body(body):
    if type(body) is not bytes or len(body) < INFO_BODY_SIZE:
        raise native.NativeError('Risposta di accesso non riconosciuta.')


def device_info(body):
    """NET_DVR_DEVICEINFO (54 bytes) as the SDK fills it from the second login reply."""
    _check_body(body)
    return bytes(_copy(body, DEVICEINFO_SIZE, V1_COPY))


def device_info_v30(body):
    """NET_DVR_DEVICEINFO_V30 (80 bytes)."""
    _check_body(body)
    out = _copy(body, DEVICEINFO_V30_SIZE, V30_COPY)
    out[65] = body[69] ^ 0xC0
    # byMainProto/bySubProto: 2 when bit 0 of reply byte 73 is set, else 0. Measured on
    # the bench over all 128 accepted values of byte 73 (2026-11-27) after a physical read
    # on C6N/H8c/C90 showed the SDK filling them while this mapping left them zero.
    out[57] = out[58] = PROTO_BOTH if body[PROTO_FLAG_BYTE] & 0x01 else 0
    return bytes(out)


def device_info_v40(body):
    """NET_DVR_DEVICEINFO_V40 (344 bytes): V30 header plus the measured V40 tail."""
    out = bytearray(DEVICEINFO_V40_SIZE)
    out[:DEVICEINFO_V30_SIZE] = device_info_v30(body)
    for target, source in V40_EXTRA.items():
        out[target] = body[source]
    out[104] = body[104] & 0x07
    return bytes(out)


def parse_v30(info):
    """Small DTO of the V30 fields callers use; the serial is returned as text."""
    if type(info) is not bytes or len(info) < DEVICEINFO_V30_SIZE:
        raise ValueError('NET_DVR_DEVICEINFO_V30 troppo corta.')
    start, end = V30_FIELDS['serial']
    result = {'serial': info[start:end].split(b'\0', 1)[0].decode('ascii', 'replace')}
    for name, offset in V30_FIELDS.items():
        if name != 'serial':
            result[name] = info[offset]
    result['device_type'] = struct.unpack_from('<H', info, 62)[0]
    return result


class _RecordingSession(native.Session):
    """camera_native.Session that keeps the login reply frames (read-only wrapper)."""
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs); self.login_frames = []; self._recording = False

    @contextmanager
    def wire(self, idle=8):
        with super().wire(idle) as transport:
            if self._recording:
                original = transport.frame

                def frame():
                    result = original(); self.login_frames.append(result); return result
                transport.frame = frame
            yield transport

    def login(self):
        self._recording = True
        try:
            return super().login()
        finally:
            self._recording = False


SDK_CODE = {errors.AUTH_FAILED: runtime_module.PASSWORD_ERROR, errors.NETWORK_TIMEOUT: runtime_module.NETWORK_RECV_TIMEOUT,
            errors.CONNECTION_UNAVAILABLE: runtime_module.NETWORK_FAIL_CONNECT, errors.CONNECTION_CLOSED: runtime_module.NETWORK_RECV_ERROR,
            errors.NETWORK_READ: runtime_module.NETWORK_RECV_ERROR, errors.NETWORK_SEND: runtime_module.NETWORK_SEND_ERROR,
            errors.INVALID_DATA: runtime_module.NETWORK_ERRORDATA, errors.MISCONFIGURED: runtime_module.PARAMETER_ERROR}


class Handle:
    __slots__ = ('user_id', 'session', 'body', 'info_v30', 'info_v40', 'info_v1')

    def __init__(self, user_id, session, body):
        self.user_id, self.session, self.body = user_id, session, body
        self.info_v1, self.info_v30, self.info_v40 = device_info(body), device_info_v30(body), device_info_v40(body)


class SessionApi:
    """User-ID table with the SDK's return conventions (-1/False + runtime last error)."""

    def __init__(self, runtime=None, session_factory=_RecordingSession):
        self.runtime = runtime or runtime_module.default()
        self.factory = session_factory; self._lock = threading.Lock(); self._handles = {}; self._ever = set()

    # -- helpers ------------------------------------------------------------
    def _fail(self, code, value=-1):
        self.runtime._fail(code)
        return value

    def _allocate(self):
        for user_id in range(MAX_USERS):
            if user_id not in self._handles:
                return user_id
        return None

    def _handle(self, user_id):
        with self._lock:
            return self._handles.get(user_id) if type(user_id) is int else None  # None also while reserved

    def _native_failure(self, error):
        code = SDK_CODE.get(errors.native_outcome(error))
        if code is None:
            raise error  # the SDK has no matching code: never invent one
        return self._fail(code)

    # -- login ----------------------------------------------------------------
    def _login(self, host, port, username, password, reserved=None):
        if not self.runtime._guard():
            return None, -1
        if port != 8000:
            raise ValueError('Il protocollo nativo usa solo la porta 8000.')
        row = {'host': host, 'username': username, 'password': password}
        try:
            session = self.factory(row, deadline=time.monotonic() + max(5, self.runtime.connect_timeout_seconds() * 3))
            session.login()
        except native.NativeError as error:
            return None, self._native_failure(error)
        # The deadline above bounds the login only. An SDK user id stays valid until
        # logout, so later requests are bounded by each Wire's idle timeout instead
        # (physical read check 2026-11-27: with the login deadline left in place every
        # request a few seconds after login, TestDVRAlive included, failed before sending).
        session.deadline = float('inf')
        frames = getattr(session, 'login_frames', [])
        if len(frames) < 2:
            session.close(); raise native.NativeError('Risposta di accesso non registrata.')
        _, _, returned, body = frames[1]
        if (returned >> 24) < MIN_SECOND_WORD_HIGH_BYTE or len(body) < INFO_BODY_SIZE:
            session.close(); return None, self._fail(runtime_module.NETWORK_ERRORDATA)
        # REFUSE_BYTE/REFUSE_MASK (error 154) is a bench-only SDK outcome: real cameras set
        # the bit and the SDK accepts their login, so it is deliberately not checked.
        with self._lock:
            user_id = self._allocate() if reserved is None else reserved
            if user_id is None:
                session.close(); return None, self._fail(runtime_module.OVER_MAXLINK)
            handle = Handle(user_id, session, bytes(body[:INFO_BODY_SIZE]))
            self._handles[user_id] = handle; self._ever.add(user_id)
        self.runtime.register_session(user_id); self.runtime._ok()
        return handle, user_id

    def login_v40(self, host, username, password, *, port=8000, callback=None, user=None, asynchronous=False):
        """NET_DVR_Login_V40: user id; device info via ``device_info_v40``.

        Asynchronous form (measured): the user id is returned at once and
        ``callback(user_id, 1, info_v30, user)`` follows on success. The failure
        callback form was not measured; it reports ``(user_id, 0, None, user)``.
        """
        if not asynchronous:
            return self._login(host, port, username, password)[1]
        if not callable(callback):
            return self._fail(runtime_module.PARAMETER_ERROR)
        with self._lock:
            user_id = self._allocate()
            if user_id is None:
                return self._fail(runtime_module.OVER_MAXLINK)
            self._handles[user_id] = None  # reserved until the worker finishes

        def worker():
            try:
                handle, _ = self._login(host, port, username, password, reserved=user_id)
            except (native.NativeError, ValueError):
                handle = None
            if handle is None:
                with self._lock:
                    if self._handles.get(user_id, 0) is None:
                        del self._handles[user_id]
            callback(user_id, 1 if handle else 0, handle.info_v30 if handle else None, user)
        threading.Thread(target=worker, daemon=True).start()
        self.runtime._ok()
        return user_id

    def login_v30(self, host, port, username, password):
        """NET_DVR_Login_V30: (user id, NET_DVR_DEVICEINFO_V30 bytes or None)."""
        handle, user_id = self._login(host, port, username, password)
        return user_id, handle.info_v30 if handle else None

    def login(self, host, port, username, password):
        """NET_DVR_Login: (user id, NET_DVR_DEVICEINFO bytes or None)."""
        handle, user_id = self._login(host, port, username, password)
        return user_id, handle.info_v1 if handle else None

    def device_info_v40(self, user_id):
        handle = self._handle(user_id)
        return handle.info_v40 if handle else self._fail(runtime_module.USERNOTEXIST, None)

    def session(self, user_id):
        """The authenticated camera_native.Session behind a user id (or None)."""
        handle = self._handle(user_id)
        return handle.session if handle else None

    # -- logout -------------------------------------------------------------------
    def logout(self, user_id):
        """NET_DVR_Logout: measured errors 47 for a released id, 17 for a never-used one."""
        if not self.runtime._guard():
            return False
        with self._lock:
            handle = self._handles.pop(user_id, None) if type(user_id) is int else None
            known = type(user_id) is int and user_id in self._ever
        if handle is None:
            return self.runtime._fail(runtime_module.USERNOTEXIST if known else runtime_module.PARAMETER_ERROR)
        self.runtime.unregister_session(user_id)
        handle.session.close()  # sends 0x10100 once, never retried
        return self.runtime._ok()

    logout_v30 = logout

    # -- keepalive ------------------------------------------------------------------
    def test_alive(self, user_id):
        """NET_DVR_TestDVRAlive: one 0x10200 on a new connection, status 1 -> True.

        Measured: any other status or a closed connection gives FALSE with error 7.
        """
        if not self.runtime._guard():
            return False
        handle = self._handle(user_id)
        if handle is None:
            return self.runtime._fail(runtime_module.USERNOTEXIST)
        session = handle.session
        try:
            with session.wire(idle=max(1, self.runtime.recv_timeout_seconds())) as wire:
                wire.send(session.command(ALIVE_COMMAND))
                _, status, returned, _ = wire.frame()
        except native.NativeError:
            return self.runtime._fail(runtime_module.NETWORK_FAIL_CONNECT)
        if status != 1:
            return self.runtime._fail(runtime_module.NETWORK_FAIL_CONNECT)
        return self.runtime._ok()

    # -- channel numbering ---------------------------------------------------------
    def sdk_channel_to_isapi(self, user_id, channel, sdk_to_isapi=True):
        """NET_DVR_SDKChannelToISAPI: identity for single-device layouts (first channel 1).

        Measured only with start channel 1: every channel 0..64 maps to itself in
        both directions. Other layouts (NVR/IP channels) were not measured and
        raise instead of guessing.
        """
        handle = self._handle(user_id)
        if handle is None:
            return self._fail(runtime_module.USERNOTEXIST)
        if type(channel) is not int:
            return self._fail(runtime_module.PARAMETER_ERROR)
        if handle.info_v30[53] != 1 or handle.info_v30[55]:
            raise NotImplementedError('Numerazione canali ISAPI non misurata per questo dispositivo.')
        self.runtime._ok()
        return channel


# -- ActivateDevice (destructive class: initial password) -------------------------

def activation_request(public_der, local_ip=b'\0\0\0\0'):
    """First NET_DVR_ActivateDevice packet: 0x117100, null session, client RSA key.

    Measured on the SDK: family 0x63000000, session id 0, tail = 140-byte PKCS#1
    RSAPublicKey DER (1024 bit). The SDK also puts its MAC in header bytes 24:30;
    the native form keeps zeros there like every native control request.
    """
    key = serialization.load_der_public_key(public_der)
    if key.key_size != 1024 or len(public_der) != 140:
        raise ValueError('Chiave di attivazione non conforme alla forma misurata.')
    if type(local_ip) is not bytes or len(local_ip) != 4:
        raise ValueError('Indirizzo locale non valido.')
    body = local_ip + b'\0' * 4 + b'\0' * 8 + public_der
    return struct.pack('!4I', 16 + len(body), CONTROL_FAMILY, 0, ACTIVATE_COMMAND) + body


def activate_device(host, password, *, _allow_destructive=False):
    """Refuses unless explicitly allowed; even then the reply shape is unmeasured, so
    it stops before any password-derived byte is sent."""
    if _allow_destructive is not True:
        raise PermissionError('Attivazione del dispositivo non consentita senza autorizzazione esplicita.')
    ipaddress.IPv4Address(host)
    if type(password) is not str or not 8 <= len(password) <= 16:
        raise ValueError('Password iniziale non valida.')
    raise NotImplementedError('Risposta di attivazione non misurata: nessun dato inviato.')
