# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Shared original-SDK oracle bench: loopback fake device, SDK loader, request capture.

NOT part of the runtime package and never imported by it. Family capture scripts
(tools/*_sdk_capture.py) use it to record what the original HCNetSDK serializes, so
that native serializers can be compared byte by byte on synthetic fixtures.

The SDK only ever connects to 127.0.0.1:<ephemeral port> served by FakeDevice.
Two login modes:

* ``synthetic`` (default): the fake device answers the login itself with the reply
  shape measured on 2026-11-27 from one read-only C90 login through a login-only
  relay (see ``SyntheticLogin``). Without the measured first-reply status word
  0x01000063 and the second-reply fourth word with high byte 5, HCNetSDK V6.1.9.4
  fails with error 11. If the SDK still refuses, ``sdk_login`` raises
  ``LoginUnavailable`` and capture scripts must report "not captured" instead of
  inventing fixtures.
  Comparison limits of this mode, measured the same day: the SDK logs in with the
  ...0101 prefix and its later control requests carry the client MAC in header bytes
  24:30 (the native client sends zeros) and an auth word that does not follow
  camera_native_auth.auth_word (the native ...0001 login and its auth word are the
  ones accepted by the real cameras). Compare tails, sizes, command words and the
  channel at 30:32; never treat the auth word or bytes 24:30 as a native mismatch.
  The auth word of that login form is reproduced by camera_native_auth_sdk (it adds the
  first login reply word and the elapsed seconds); camera_native_session_v2 sends it.
* ``relay``: ONLY the two login exchanges (0x10000) and logout (0x10100) are
  forwarded to one owner-approved camera; every other command is answered by the
  fake device and never reaches the camera. It needs an explicit owner go-ahead
  (``--relay-go-ahead``), an ini path and a camera section. Credentials, address
  and camera replies are never printed or written. In this mode the auth word of
  later commands cannot be checked (the challenge key stays inside the SDK).

Typical use from a capture script::

    sdk = Sdk.load(args.sdk_dir)
    with FakeDevice(handlers={0x110040: reply_get}) as device, sdk.login(device) as uid:
        fn = sdk.fn('NET_DVR_GetDVRConfig', [I32, U32, I32, C.c_void_p, U32, C.POINTER(U32)], I32)
        ok = fn(uid, 1040, 1, buf, 116, C.byref(ret))
        packets = device.take(0x110040)

Never point the SDK at another address from a capture script; never send SET,
control or media commands to a real camera through this bench.
"""
from __future__ import annotations
import argparse
import configparser
from contextlib import contextmanager
import ctypes as C
import hashlib
import os
from pathlib import Path
import socket
import struct
import sys
import threading
import time

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
from cryptography.hazmat.primitives import serialization  # noqa: E402
from cryptography.hazmat.primitives.asymmetric import padding  # noqa: E402

LOOPBACK = '127.0.0.1'
I32, U32, U16, U8 = C.c_int32, C.c_uint32, C.c_uint16, C.c_uint8
LOGIN, LOGOUT = 0x10000, 0x10100
RELAY_FORWARD = frozenset({LOGIN, LOGOUT})
CHALLENGE = b'0123456789abcdef'
# 64 non-NUL bytes: with a NUL-padded salt the SDK's second login proof differed from
# the native one (session-lifetime bench, 2026-11-27).
SALT = (b'synthetic-salt-' + b'0123456789abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTU')[:64]
SESSION_ID = b'\1\2\3\4'
SEED = 12345678
ACK = struct.pack('!4I', 16, 1, 1, 0)


class LoginUnavailable(RuntimeError):
    """The original SDK did not accept the bench login: nothing can be captured."""


def frame(word, status, body=b'', returned=0):
    return struct.pack('!4I', 16 + len(body), word, status, returned) + body


def block(kind, payload=b''):
    return struct.pack('!2I', 8 + len(payload), kind) + payload


def exact(conn, count):
    data = bytearray()
    while len(data) < count:
        chunk = conn.recv(count - len(data))
        if not chunk:
            return None
        data.extend(chunk)
    return bytes(data)


def request_fields(packet):
    """Decode the 32-byte control header of a captured request (no secrets inside)."""
    size, family, auth, command = struct.unpack_from('!4I', packet)
    return {'size': size, 'family': family, 'auth': auth, 'command': command,
            'client_ip_le': packet[16:20].hex(), 'session_id': packet[20:24].hex(),
            'bytes24_32': packet[24:32].hex(), 'channel_be16': struct.unpack_from('!H', packet, 30)[0] if len(packet) >= 32 else None,
            'tail': packet[32:]}


class SyntheticLogin:
    """Best-known login emulation (the native client's shape). See module docstring."""
    # Shape measured on 2026-11-27 from one owner-approved read-only C90 login through a
    # login-only relay (raw bytes kept outside the repository): first reply 16+192 bytes
    # with third header word 0x01000063 (not 1); second reply 16+252 bytes, status 1,
    # session id at 0:4, NUL-terminated serial at 4:48, channel count 53, first channel 54,
    # and a nonzero fourth header word whose high byte is 5 (the SDK returns error 11 when
    # that word is 0 or 1; 0x05000000 is accepted). All values here are invented; only
    # lengths, the status word and the high byte come from the capture.
    FIRST_STATUS = 0x01000063
    INFO_SIZE = 252
    SECOND_RETURNED = 0x05000000

    def __init__(self, session_id=SESSION_ID, seed=SEED, challenge=CHALLENGE, first=1, count=1,
                 first_status=FIRST_STATUS, first_word=0x5A5A0001, info_size=INFO_SIZE, serial=b'SYNTHETIC0001', second_returned=SECOND_RETURNED):
        self.session_id, self.seed, self.challenge, self.first, self.count = session_id, seed, challenge, first, count
        self.first_status, self.first_word, self.info_size, self.serial = first_status, first_word, info_size, serial
        self.second_returned = second_returned

    def reply(self, step, packet):
        if step == 0:
            for start in range(16, len(packet) - 2):
                if packet[start] != 0x30:
                    continue
                try:
                    key = serialization.load_der_public_key(packet[start:])
                except ValueError:
                    continue
                body = key.encrypt(self.challenge, padding.PKCS1v15()) + SALT
                return frame(self.first_word, self.first_status, body)
            raise ValueError('No RSA public key in the synthetic login request.')
        info = bytearray(self.info_size); info[:4] = self.session_id; info[4:4 + len(self.serial)] = self.serial
        info[53] = self.count; info[54] = self.first
        return frame(self.seed, 1, bytes(info), self.second_returned)


class RelayLogin:
    """Forward only login/logout to one owner-approved camera. Never anything else."""
    def __init__(self, host, port=8000):
        self.host, self.port = host, port


class FakeDevice:
    """Loopback-only fake device. ``handlers`` maps wire command -> callable(packet, device)
    returning bytes to send, ``None`` to close the connection, or a list of byte chunks.
    Unknown commands get ``default`` (a positive 16-byte ACK unless overridden)."""
    def __init__(self, handlers=None, *, login=None, default=ACK, hold=None):
        self.handlers = dict(handlers or {}); self.login = login or SyntheticLogin(); self.default = default
        self.hold = hold; self.lock = threading.Lock(); self.requests = []; self.forwarded = 0; self.connections = 0
        self.listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.listener.bind((LOOPBACK, 0)); self.listener.listen(32); self.port = self.listener.getsockname()[1]
        self._thread = threading.Thread(target=self._accept, daemon=True); self._thread.start()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    def close(self):
        try:
            self.listener.close()
        except OSError:
            pass

    def _accept(self):
        while True:
            try:
                conn, address = self.listener.accept()
            except OSError:
                return
            if address[0] != LOOPBACK:
                conn.close(); continue
            with self.lock:
                self.connections += 1
            threading.Thread(target=self._serve, args=(conn,), daemon=True).start()

    def _relay(self, conn, packet, state):
        if state.get('upstream') is None:
            upstream = socket.create_connection((self.login.host, self.login.port), timeout=10)
            state['upstream'] = upstream
            def pump():
                try:
                    while True:
                        chunk = upstream.recv(65536)
                        if not chunk:
                            break
                        conn.sendall(chunk)
                except OSError:
                    pass
            threading.Thread(target=pump, daemon=True).start()
        with self.lock:
            self.forwarded += 1
        state['upstream'].sendall(packet)

    def _serve(self, conn):
        state = {'login_step': 0, 'upstream': None}
        conn.settimeout(15)
        try:
            while True:
                head = exact(conn, 16)
                if head is None:
                    return
                size = struct.unpack_from('!I', head)[0]
                if not 16 <= size <= 16 * 1024 ** 2:
                    return
                packet = head + (exact(conn, size - 16) or b'')
                command = struct.unpack_from('!I', packet, 12)[0]
                with self.lock:
                    self.requests.append((time.monotonic(), command, packet))
                if command in RELAY_FORWARD and isinstance(self.login, RelayLogin):
                    self._relay(conn, packet, state); continue
                if command == LOGIN:
                    conn.sendall(self.login.reply(state['login_step'], packet)); state['login_step'] += 1; continue
                handler = self.handlers.get(command)
                reply = handler(packet, self) if handler else self.default
                if reply is None:
                    return
                for chunk in (reply if isinstance(reply, list) else [reply]):
                    if isinstance(chunk, (int, float)):
                        time.sleep(chunk)
                    elif chunk:
                        conn.sendall(chunk)
        except OSError:
            return
        finally:
            upstream = state.get('upstream')
            if upstream:
                time.sleep(.3)
                try:
                    upstream.close()
                except OSError:
                    pass
            try:
                conn.close()
            except OSError:
                pass

    def take(self, command=None):
        """Return and drop the captured requests for ``command`` (all when None)."""
        with self.lock:
            found = [p for _, n, p in self.requests if command is None or n == command]
            self.requests = [item for item in self.requests if command is not None and item[1] != command]
        return found

    def commands(self):
        with self.lock:
            return [n for _, n, _ in self.requests]


class Sdk:
    """Original SDK loaded from a folder OUTSIDE the repository (e.g. <work>\\_sdk_probe)."""
    def __init__(self, lib, sha256, folder):
        self.lib, self.dll_sha256, self.folder = lib, sha256, folder; self._declared = {}

    @classmethod
    def load(cls, folder, *, recv_timeout_ms=3000, log_dir=None):
        folder = Path(folder).resolve(); dll = folder / 'HCNetSDK.dll'
        if sys.platform != 'win32' or not dll.is_file():
            raise SystemExit('HCNetSDK.dll not found in --sdk-dir.')
        if ROOT in dll.parents:
            raise SystemExit('Refusing to load an SDK copy inside the repository.')
        for path in (folder, folder / 'HCNetSDKCom'):
            if path.is_dir():
                os.add_dll_directory(str(path))
        lib = C.WinDLL(str(dll)); self = cls(lib, hashlib.sha256(dll.read_bytes()).hexdigest(), folder)
        init_cfg = self.fn('NET_DVR_SetSDKInitCfg', [I32, C.c_void_p], I32)
        location = C.create_string_buffer(384); location.value = str(folder).encode('mbcs'); init_cfg(2, location)
        for command, pattern in ((3, '*crypto*.dll'), (4, '*ssl*.dll')):
            match = next(folder.glob(pattern), None)
            if match:
                init_cfg(command, C.create_string_buffer(str(match).encode('mbcs')))
        if not self.fn('NET_DVR_Init', [], I32)():
            raise SystemExit('SDK init failed.')
        if log_dir:
            Path(log_dir).mkdir(parents=True, exist_ok=True)
            self.fn('NET_DVR_SetLogToFile', [U32, C.c_char_p, I32], I32)(3, (str(Path(log_dir)) + '\\').encode('mbcs'), 0)
        self.fn('NET_DVR_SetConnectTime', [U32, U32], I32)(3000, 1)
        self.fn('NET_DVR_SetRecvTimeOut', [U32], I32)(recv_timeout_ms)
        return self

    def fn(self, name, argtypes, restype):
        function = getattr(self.lib, name); function.argtypes = argtypes; function.restype = restype
        self._declared[name] = (tuple(argtypes), restype)
        return function

    def last_error(self):
        return int(self.fn('NET_DVR_GetLastError', [], U32)())

    @contextmanager
    def login(self, device, username=b'synthetic', password=b'synthetic-only'):
        from localcamhub_app.cameras import sd_recordings_sdk as reference
        login = reference.Login(); login.address = LOOPBACK.encode('ascii'); login.port = device.port
        login.username = username; login.password = password
        info = C.create_string_buffer(1024)
        uid = self.fn('NET_DVR_Login_V40', [C.POINTER(reference.Login), C.c_void_p], I32)(C.byref(login), info)
        if uid < 0:
            raise LoginUnavailable('Bench login refused by the original SDK (error %d).' % self.last_error())
        try:
            yield uid
        finally:
            self.fn('NET_DVR_Logout', [I32], I32)(uid)

    def cleanup(self):
        self.fn('NET_DVR_Cleanup', [], I32)()


def relay_from_ini(ini, camera):
    """Owner-run only. Returns (RelayLogin, username, password) without printing them."""
    parser = configparser.ConfigParser(interpolation=None); parser.read(ini, encoding='utf-8-sig')
    section = parser['camera:' + camera]
    return RelayLogin(section['host'].strip()), section['username'].strip().encode(), section['password'].encode()


def add_bench_arguments(parser):
    parser.add_argument('--sdk-dir', required=True, help='SDK copy outside the repository')
    parser.add_argument('--relay-ini', help='owner ini (relay mode only)')
    parser.add_argument('--relay-camera', help='camera section name (relay mode only)')
    parser.add_argument('--relay-go-ahead', action='store_true', help='owner gave the go-ahead for login-only relay')
    parser.add_argument('--sdk-log-dir', help='optional SDK log folder outside the repository')


@contextmanager
def bench(args, handlers=None, **device_options):
    """Open SDK + fake device + login for a capture script. Yields (sdk, device, uid)."""
    sdk = Sdk.load(args.sdk_dir, log_dir=getattr(args, 'sdk_log_dir', None))
    credentials = {}
    login = None
    if getattr(args, 'relay_ini', None) or getattr(args, 'relay_camera', None):
        if not args.relay_go_ahead or not (args.relay_ini and args.relay_camera):
            raise SystemExit('Relay mode needs --relay-ini, --relay-camera and the owner go-ahead flag.')
        login, user, password = relay_from_ini(args.relay_ini, args.relay_camera)
        credentials = {'username': user, 'password': password}
    device = FakeDevice(handlers, login=login, **device_options)
    try:
        with sdk.login(device, **credentials) as uid:
            yield sdk, device, uid
    finally:
        device.close(); time.sleep(.2); sdk.cleanup()


def main():
    parser = argparse.ArgumentParser(description='Check that the original SDK logs in to the bench.')
    add_bench_arguments(parser); args = parser.parse_args()
    try:
        with bench(args) as (sdk, device, uid):
            print('login ok, uid', uid, 'mode', 'relay' if args.relay_ini else 'synthetic')
            print('commands seen after login:', sorted({hex(c) for c in device.commands() if c != LOGIN}))
    except LoginUnavailable as error:
        print('NOT AVAILABLE:', error); return 2
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
