# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Optional native session in the SDK's own form: ``...0101`` login, MAC, timed auth word, re-login.

Does not import or load any proprietary SDK. In production only the microSD path uses it
(``native_recordings.session``: search and download, owner decision 2026-11-27); every
other caller stays opt-in until the physical read-only check in
docs/integration/session-lifetime.md has passed.
Use it wherever a ``camera_native.Session`` is accepted, for example
``camera_native_session_api.SessionApi(session_factory=SessionV2)``.

Measured black-box on the loopback bench (2026-11-27, HCNetSDK V6.1.9.4, synthetic values,
tools/session_lifetime_bench.py):

* login: body prefix ``05013d4b 00000101`` + client IPv4 reversed + client MAC + ``6f00``,
  then the same user/RSA/proof packets as ``camera_native.Session`` (the proof bytes are
  identical); both exchanges on one connection;
* every later request: client MAC in header bytes 24:30 and the auth word of
  ``camera_native_auth_sdk.sdk_auth_word``, which grows by one per tick-second since login
  and takes as seed the header word of each 16-byte status-1 TestDVRAlive reply;
* the MAC is that of the local adapter holding the connection's source address; for a
  loopback source the SDK used the first Ethernet adapter of the system list;
* while a session is idle the SDK sends only TestDVRAlive, 120 s after login and every
  120 s (camera_native_keepalive reproduces that schedule; not started by this class);
* when a reply carries status 151, 30 or 34 the SDK logs in again (new connection, new
  RSA key, no logout of the old session) and resends the request signed for the new
  session: three attempts at most, with a re-login after each refused one, then the
  last status is reported. TestDVRAlive (0x10200) is not resent: after one successful
  re-login it reports the device alive. Logout (0x10100) never re-logs in. A failed
  re-login keeps the old session and reports the re-login's own failure.

Deliberate difference from the SDK: after a successful re-login this class logs the old
device session out (one 0x10100 signed for the old session, on a separate connection
with its own 2 s budget, never resent, its outcome ignored), so re-logins do not pile up
open sessions on the camera. A re-login refused for its lens layout logs its own new
session out the same way. Re-login and resend apply only to the first reply of a
connection that carried exactly one request, so a download START (0x30103) or anything
sent after media blocks is never resent; only the request that opened the connection is.
Whether the first reply is read with ``frame()`` or with ``read(16)`` makes no
difference. ``close()`` suspends re-login until the next successful ``login()``; the
credentials stay in the object for its whole lifetime because re-login needs them.

Status 151 is the code the real C6N returned to native ``...0001`` sessions about 5 s
after login (tools/physical_read_check.py, ``fresh``): this module reproduces what the
SDK does about it; whether the timed auth word alone avoids the 151 on a real camera is
the open question of the physical check.
"""
from contextlib import contextmanager
import ctypes
import hashlib
import hmac
import ipaddress
import struct
import sys
import threading
import time
import uuid
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from localcamhub_app.cameras.hikvision import camera_native as native
from localcamhub_app.cameras.hikvision.camera_native_auth_sdk import MAC_LENGTH, sdk_auth_word

LOGIN_FAMILY, LOGIN_COMMAND = 0x5a000000, 0x10000
CONTROL_FAMILY = 0x63000000
LOGOUT_COMMAND, ALIVE_COMMAND = 0x10100, 0x10200
LOGIN_PREFIX = bytes.fromhex('05013d4b00000101')
LOGIN_SUFFIX = bytes.fromhex('6f00')
RELOGIN_STATUSES = frozenset({30, 34, 151})  # bench sweep of statuses 0..299: only these
MAX_ATTEMPTS = 3
NO_RELOGIN = frozenset({LOGOUT_COMMAND})
NO_RESEND = frozenset({ALIVE_COMMAND})
LOGOUT_SECONDS = 2  # own budget of a logout, as camera_native.Session.close


def tick_seconds():
    """Whole seconds of the clock the SDK's auth word follows (Windows tick counter)."""
    if sys.platform == 'win32':
        function = ctypes.windll.kernel32.GetTickCount64; function.restype = ctypes.c_uint64
        return int(function()) // 1000
    return int(time.monotonic())


# -- client MAC ------------------------------------------------------------------------
class _IpAddrString(ctypes.Structure):
    pass


_IpAddrString._fields_ = [('next', ctypes.POINTER(_IpAddrString)), ('address', ctypes.c_char * 16),
                          ('mask', ctypes.c_char * 16), ('context', ctypes.c_uint32)]


class _AdapterInfo(ctypes.Structure):
    pass


_AdapterInfo._fields_ = [('next', ctypes.POINTER(_AdapterInfo)), ('combo_index', ctypes.c_uint32),
                         ('name', ctypes.c_char * 260), ('description', ctypes.c_char * 132),
                         ('address_length', ctypes.c_uint), ('address', ctypes.c_ubyte * 8),
                         ('index', ctypes.c_uint32), ('type', ctypes.c_uint), ('dhcp_enabled', ctypes.c_uint),
                         ('current', ctypes.POINTER(_IpAddrString)), ('addresses', _IpAddrString),
                         ('gateways', _IpAddrString), ('dhcp_server', _IpAddrString), ('have_wins', ctypes.c_int),
                         ('primary_wins', _IpAddrString), ('secondary_wins', _IpAddrString),
                         ('lease_obtained', ctypes.c_int64), ('lease_expires', ctypes.c_int64)]


def adapters():
    """[(mac bytes, [IPv4 text, ...]), ...] in the system's GetAdaptersInfo order (Windows)."""
    if sys.platform != 'win32':
        return []
    function = ctypes.windll.iphlpapi.GetAdaptersInfo
    size = ctypes.c_ulong(0)
    function(None, ctypes.byref(size))
    for _ in range(3):
        buffer = ctypes.create_string_buffer(max(size.value, ctypes.sizeof(_AdapterInfo)))
        result = function(buffer, ctypes.byref(size))
        if result == 0:
            break
        if result != 111:  # ERROR_BUFFER_OVERFLOW: retry with the size returned
            return []
    else:
        return []
    out = []
    entry = ctypes.cast(buffer, ctypes.POINTER(_AdapterInfo))
    while entry:
        info = entry.contents
        addresses = []
        item = info.addresses
        while True:
            addresses.append(item.address.decode('ascii', 'replace'))
            if not item.next:
                break
            item = item.next.contents
        if info.address_length == MAC_LENGTH:
            out.append((bytes(info.address[:MAC_LENGTH]), addresses))
        entry = info.next
    return out


def client_mac(local_ip):
    """MAC of the adapter holding ``local_ip``; for a loopback source the first adapter (as the SDK)."""
    listed = adapters()
    for mac, addresses in listed:
        if local_ip in addresses:
            return mac
    if listed:
        return listed[0][0]
    node = uuid.getnode()
    return node.to_bytes(MAC_LENGTH, 'big') if not node >> 40 & 1 else bytes(MAC_LENGTH)


# -- session -------------------------------------------------------------------------
class _SessionWire:
    """One request connection: alive-reply seed update and, if enabled, re-login and resend.

    The re-login decision is taken on the header of the first reply, so callers reading
    with ``frame()`` and callers reading the raw header with ``read(16)`` (for example
    ``camera_native_alt_reads`` and ``camera_native_ezviz_isapi``) share it."""

    def __init__(self, session, idle, deadline=None):
        self._session, self._idle, self._deadline = session, idle, deadline
        self._wire = None; self._sent = []; self._checked = False
        self._open()

    def _open(self):
        deadline = self._session.deadline if self._deadline is None else min(self._session.deadline, self._deadline)
        self._wire = self._session._connect(deadline, self._session.stop, self._idle)

    def _close(self):
        if self._wire is not None:
            wire, self._wire = self._wire, None
            wire.close()

    def send(self, data):
        self._sent.append(bytes(data))
        return self._wire.send(data)

    def _header(self):
        """Header of the first reply after re-login/resend; the wire is left at its body."""
        self._checked = True
        header = self._wire.read(16)
        if len(self._sent) != 1:
            return header
        packet = self._sent[0]
        if len(packet) < 32 or struct.unpack_from('!I', packet)[0] != len(packet):
            return header
        command = struct.unpack_from('!I', packet, 12)[0]
        size, word, status, returned = struct.unpack('!4I', header)
        if self._session.auto_relogin and command not in NO_RELOGIN:
            attempts = 1
            while status in RELOGIN_STATUSES:
                self._session.relogin()  # a failure raises and keeps the old session
                if command in NO_RESEND:
                    # Measured: TestDVRAlive then reports the device alive (no resend).
                    return struct.pack('!4I', size, word, 1, returned)
                if attempts >= MAX_ATTEMPTS:
                    return header
                self._close(); self._open()
                packet = self._session.resign(packet); self._sent = [packet]
                self._wire.send(packet); header = self._wire.read(16); attempts += 1
                size, word, status, returned = struct.unpack('!4I', header)
        if command == ALIVE_COMMAND and status == 1 and size in (0, 16):
            self._session.alive_reply(word)
        return header

    def read(self, count):
        if not self._checked and count == 16:
            return self._header()
        self._checked = True
        return self._wire.read(count)

    def frame(self, short_ack=False):
        header = self._header() if not self._checked else self._wire.read(16)
        size, family, status, command = struct.unpack('!4I', header)
        # Same rule as camera_native.Wire.frame: size word 0 only for the measured search ACK,
        # statuses 151/30/34 whatever the size word.
        if size == 0 and short_ack:
            return family, status, command, b''
        if not 16 <= size <= 1024 ** 2:
            if status in native.RELOGIN_STATUSES:
                return family, status, command, b''
            raise native.NativeError('Intestazione SD non valida.')
        return family, status, command, self._wire.read(size - 16)

    def block(self):
        self._checked = True
        return self._wire.block()

    def __getattr__(self, name):
        return getattr(self._wire, name)

    def __setattr__(self, name, value):
        if name.startswith('_'):
            object.__setattr__(self, name, value)
        else:
            setattr(self._wire, name, value)


class SessionV2(native.Session):
    """camera_native.Session with the SDK's login form, auth word and re-login."""

    def __init__(self, row, *, deadline=None, stop=None, mac=None, clock=None, relogin=True):
        super().__init__(row, deadline=deadline, stop=stop)
        if mac is not None and (type(mac) is not bytes or len(mac) != MAC_LENGTH):
            raise native.NativeError('Indirizzo MAC del client non valido.')
        # Not stored as 'clock': that name is Session.clock(), the camera time read used by
        # the SD search/download. None = this module's tick_seconds, looked up when built.
        self.mac = mac; self.ticks = tick_seconds if clock is None else clock
        self._relogin_enabled = bool(relogin); self._logged_in = False
        self.auth_base = None; self.auth_seed = 0; self.login_tick = None; self.login_frames = []; self.relogins = 0
        self.released = []  # outcome of each old-session logout after a re-login: True = answered
        self._lock = threading.RLock()

    def _connect(self, deadline, stop, idle):
        """Transport hook of every request connection (plain TCP here; a subclass may wrap it)."""
        return native.Wire(self.host, deadline, stop, idle)

    @property
    def auto_relogin(self):
        """Re-login is active only while logged in: close() suspends it, login() restores it."""
        return self._relogin_enabled and self._logged_in

    @auto_relogin.setter
    def auto_relogin(self, value):
        self._relogin_enabled = bool(value)

    @contextmanager
    def wire(self, idle=8):
        with self.bounded_wire(idle) as transport:
            yield transport

    @contextmanager
    def bounded_wire(self, idle=8, deadline=None):
        """Request connection, re-login aware, closing at ``min(self.deadline, deadline)``."""
        if not self.session_id:
            if deadline is None:
                with super().wire(idle) as transport:
                    yield transport
                return
            transport = self._connect(min(self.deadline, deadline), self.stop, idle)
            try:
                yield transport
            finally:
                transport.close()
            return
        transport = _SessionWire(self, idle, deadline)
        try:
            yield transport
        finally:
            transport._close()

    def _handshake(self):
        """Both login exchanges on one connection; returns the new state without applying it."""
        private = rsa.generate_private_key(public_exponent=65537, key_size=1024)
        public = private.public_key().public_bytes(serialization.Encoding.DER, serialization.PublicFormat.PKCS1)
        frames = []
        with super().wire() as wire:
            local_text = wire.sock.getsockname()[0]
            local_ip = ipaddress.IPv4Address(local_text).packed[::-1]
            mac = self.mac if self.mac is not None else client_mac(local_text)
            prefix = LOGIN_PREFIX + local_ip + mac + LOGIN_SUFFIX
            wire.send(self.packet(LOGIN_FAMILY, LOGIN_COMMAND, prefix + self.username.ljust(48, b'\0') + public))
            first = wire.frame(); frames.append(first)
            body = first[3]
            if len(body) < 192:
                raise native.NativeError('Autenticazione SD non supportata dalla telecamera.')
            try:
                challenge = private.decrypt(body[:128], padding.PKCS1v15()).rstrip(b'\0')
            except ValueError:
                raise native.NativeError('Autenticazione SD non valida.') from None
            if len(challenge) < 16:
                raise native.NativeError('Autenticazione SD non valida.')
            digest = hashlib.sha256(self.username + body[128:192] + self.password).hexdigest().encode()
            primary = hmac.new(challenge, self.username, hashlib.md5).digest().ljust(32, b'\0')
            secondary = hmac.new(challenge, digest, hashlib.md5).digest()
            wire.send(self.packet(LOGIN_FAMILY, LOGIN_COMMAND, prefix + primary + secondary))
            second = wire.frame(); frames.append(second); login_tick = self.ticks()
            info = second[3]
            if len(info) < 80 or info[:4] == b'\0' * 4:
                raise native.NativeError('Accesso SD rifiutato: controllare le credenziali.')
        return {'local_ip': local_ip, 'mac': mac, 'session_id': info[:4], 'key': challenge, 'auth_base': first[0],
                'seed': second[0], 'login_tick': login_tick, 'frames': frames, 'first': info[54], 'count': info[53]}

    def _apply(self, state):
        self.local_ip, self.mac, self.session_id, self.key = state['local_ip'], state['mac'], state['session_id'], state['key']
        self.auth_base, self.seed, self.login_tick, self.login_frames = state['auth_base'], state['seed'], state['login_tick'], state['frames']
        self.auth_seed = 0  # measured: every login starts from seed 0

    def _snapshot(self):
        return {'local_ip': self.local_ip, 'mac': self.mac, 'session_id': self.session_id, 'key': self.key,
                'auth_base': self.auth_base, 'login_tick': self.login_tick, 'auth_seed': self.auth_seed}

    def _logout_packet(self, state):
        """Logout (0x10100) signed for ``state``, which need not be the applied one."""
        elapsed = max(0, int(self.ticks()) - int(state['login_tick']))
        auth = sdk_auth_word(state['session_id'], LOGOUT_COMMAND, state['key'], state['mac'], state['auth_base'],
                             elapsed, state.get('auth_seed', 0))
        body = state['local_ip'] + state['session_id'] + state['mac'] + b'\0\0'
        return self.packet(CONTROL_FAMILY, LOGOUT_COMMAND, body, auth)

    def _release(self, packet):
        """Send one logout on a separate connection with its own budget; never resent.

        Not bound to ``self.stop``: a cancelled job must still release the device session.
        Returns True when the camera answered (any status), False otherwise."""
        try:
            wire = self._connect(time.monotonic() + LOGOUT_SECONDS, None, 1)
        except native.NativeError:
            return False
        try:
            wire.send(packet); wire.frame()
            return True
        except native.NativeError:
            return False
        finally:
            wire.close()

    def login(self):
        with self._lock:
            state = self._handshake(); self._apply(state); self._logged_in = True
        first, count = state['first'], state['count']
        if not 1 <= first <= 64 or not 1 <= count <= 4:
            # The camera has already opened a session: release it before refusing the layout.
            self.close(); raise native.NativeError('Obiettivi SD non supportati dalla telecamera.')
        self.first, self.count = first, count
        return self

    def relogin(self):
        """New login replacing the session state, as the SDK does after status 151/30/34;
        then the replaced device session is logged out (see the module notes)."""
        with self._lock:
            if not self.session_id:
                raise native.NativeError('Sessione SD non disponibile.')
            state = self._handshake()
            refused = not 1 <= state['first'] <= 64 or not 1 <= state['count'] <= 4
            if refused:
                packet = self._logout_packet(state)  # the new session is open: release it
            else:
                packet = self._logout_packet(self._snapshot())
                self._apply(state); self.relogins += 1
        outcome = self._release(packet)
        if refused:
            raise native.NativeError('Obiettivi SD non supportati dalla telecamera.')
        self.released.append(outcome)
        return self

    def elapsed(self):
        return max(0, int(self.ticks()) - int(self.login_tick))

    def auth(self, number):
        return sdk_auth_word(self.session_id, number, self.key, self.mac, self.auth_base, self.elapsed(), self.auth_seed)

    def alive_reply(self, word):
        """A 16-byte status-1 reply to TestDVRAlive: its second header word is the next seed."""
        with self._lock:
            self.auth_seed = int(word) & 0xFFFFFFFF

    def command(self, number, tail=b''):
        with self._lock:
            if not self.session_id:
                raise native.NativeError('Sessione SD non disponibile.')
            body = self.local_ip + self.session_id + self.mac + b'\0\0' + tail
            return self.packet(CONTROL_FAMILY, number, body, self.auth(number))

    def resign(self, packet):
        """The same request signed for the current session (session id 20:24, auth word 8:12)."""
        with self._lock:
            command = struct.unpack_from('!I', packet, 12)[0]
            return packet[:8] + struct.pack('!I', self.auth(command)) + packet[12:20] + self.session_id + packet[24:]

    def close(self):
        """Logout as camera_native.Session; re-login stays off until the next login()."""
        self._logged_in = False  # a logout never re-logs in
        password = self.password
        try:
            super().close()
        finally:
            self.password = password  # kept for a later login(): re-login needs it anyway
        self.auth_base = None; self.login_tick = None; self.auth_seed = 0
