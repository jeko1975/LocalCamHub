# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Optional SessionV2 over TLS: the SDK's ``byHttps`` login (SDK-over-TLS port, usually 8443).

Does not import or load any proprietary SDK. Not used by production code, not hooked to
any route or worker: opt-in candidate until the read-only physical procedure in
docs/integration/pyezvizapi-session.md has run on a camera that opens the TLS port.

Idea from pyEzvizApi (``discover_hcnetsdk_stream_details_for_login``, HTTPSV40 = "the
native binary SDK over TLS, not HTTP/ISAPI", pyezvizapi/hcnetsdk.py@a72e4be; LAN login
candidates with ``https=True`` on port 8443, streaming/local/hcnetsdk/authentication.py
@57be4a4). Re-implemented from the behaviour of the original SDK on the loopback bench
(tools/session_socket_bench.py, HCNetSDK V6.1.9.4, 2026-11-27), not from their code:

* with ``byHttps`` = 1 on NET_DVR_Login_V40 the SDK opens TLS (TLS 1.3 against a Python
  server) to the login port it was given, sends exactly the ``...0101`` RSA login of
  camera_native_session_v2 inside it, closes that connection after the second reply and
  opens a NEW TLS connection for every later request (GET, TestDVRAlive, logout), as it
  does in plain TCP; ``byHttps`` = 2 tries TLS first and falls back to plain TCP on the
  same port; against a plain device ``byHttps`` = 1 fails with SDK error 159;
* the SDK accepted a self-signed certificate (no verification by default). This module
  does NOT: it needs either a caller ``ssl.SSLContext`` (its own verification) or the
  SHA-256 fingerprint of the camera certificate (pinning), checked before any login byte.

Wire content, auth word, MAC, re-login on 151/30/34 and the old-session logout are those
of SessionV2, unchanged: only the transport differs. Nothing here retries a request whose
send was uncertain beyond what SessionV2 already does.
"""
from contextlib import contextmanager
import hashlib
import hmac
import socket
import ssl
import time
from localcamhub_app.cameras.hikvision import camera_native as native
from localcamhub_app.cameras.hikvision import camera_native_session_v2 as v2

DEFAULT_TLS_PORT = 8443  # dwSDKOverTLSPort default advertised by EZVIZ/Hikvision devices


def certificate_fingerprint(der):
    """SHA-256 hex of a DER certificate (the pin format of this module)."""
    return hashlib.sha256(bytes(der)).hexdigest()


def _normalise_pin(pin):
    if pin is None:
        return None
    text = str(pin).replace(':', '').strip().lower()
    if len(text) != 64 or any(c not in '0123456789abcdef' for c in text):
        raise native.NativeError('Impronta del certificato non valida.')
    return text


def pinned_context():
    """Context for a pinned self-signed device certificate: the chain is not trusted,
    the pin is (checked by TlsWire before any byte is sent)."""
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    context.check_hostname = False
    context.verify_mode = ssl.CERT_NONE
    return context


class TlsWire(native.Wire):
    """camera_native.Wire over TLS to ``(host, port)``; same send/read/frame/block/close."""

    def __init__(self, host, deadline, stop=None, idle=8, *, port, context, pin=None, wrap=None):
        self.deadline = deadline; self.stop = stop; self.idle = idle; self.last = time.monotonic()
        self.sock = None; self.on_tick = None
        self.check()
        try:
            raw = socket.create_connection((host, port), timeout=min(5, self.remaining()))
        except OSError:
            raise native.NativeNetworkError('Collegamento SD non disponibile: riprovare.') from None
        try:
            raw.settimeout(min(5, self.remaining()))
            sock = context.wrap_socket(raw, server_hostname=None if not context.check_hostname else host)
        except (OSError, ssl.SSLError):
            raw.close()
            raise native.NativeNetworkError('Collegamento SD non disponibile: riprovare.') from None
        if pin is not None:
            der = sock.getpeercert(binary_form=True) or b''
            if not hmac.compare_digest(certificate_fingerprint(der), pin):
                sock.close()
                # Not retryable: a different certificate is a configuration/security matter.
                raise native.NativeError('Certificato della telecamera diverso da quello atteso.')
        sock.settimeout(1)
        self.sock = wrap(sock) if wrap is not None else sock
        self.tls_version = sock.version()

    def close(self):
        """Close as the SDK does over TLS: no close_notify, TCP reset (SO_LINGER 0) right
        after the reply, not shutdown + FIN (tools/session_tls_conn_bench.py, HCNetSDK
        V6.1.9.4, 2026-11-27). Callers have read their reply by then; nothing is resent."""
        self.abort()


class _TlsSessionWire(v2._SessionWire):
    def _open(self):
        deadline = self._session.deadline if self._deadline is None else min(self._session.deadline, self._deadline)
        self._wire = self._session.tls_wire(deadline, self._session.stop, self._idle)


class _TlsTransport(native.Session):
    """Placed after SessionV2 in the MRO: SessionV2's ``super().wire()`` (its login
    handshake and its pre-login connections) lands here and gets a TLS connection."""

    @contextmanager
    def wire(self, idle=8):
        transport = self.tls_wire(self.deadline, self.stop, idle)
        try:
            yield transport
        finally:
            transport.close()


class SessionTls(v2.SessionV2, _TlsTransport):
    """SessionV2 whose every connection is TLS to ``port`` (default 8443).

    ``tls_context``: caller's ssl.SSLContext (its own verification), or ``pin_sha256``: the
    SHA-256 fingerprint of the device certificate (then the chain itself is not trusted).
    Without ``pin_sha256`` the row's ``tls_sha256`` (ip_cameras.ini, per-camera pin fixed by
    the owner) is used; ``tls_pin_source`` says which one ('argument', 'row' or None).
    At least a context or a pin is required; both may be given (context verification plus pin)."""

    def __init__(self, row, *, port=DEFAULT_TLS_PORT, tls_context=None, pin_sha256=None, wrap=None, **kwargs):
        super().__init__(row, **kwargs)
        if type(port) is not int or not 1 <= port <= 65535:
            raise native.NativeError('Porta TLS non valida.')
        row_pin = str((row or {}).get('tls_sha256') or '').strip() or None
        self.tls_pin_source = 'argument' if pin_sha256 is not None else 'row' if row_pin else None
        self.tls_pin = _normalise_pin(pin_sha256 if pin_sha256 is not None else row_pin)
        if tls_context is None and self.tls_pin is None:
            raise native.NativeError('Sessione TLS: serve un contesto TLS o l\'impronta del certificato.')
        if tls_context is not None and not isinstance(tls_context, ssl.SSLContext):
            raise native.NativeError('Contesto TLS non valido.')
        if tls_context is not None and tls_context.verify_mode == ssl.CERT_NONE and self.tls_pin is None:
            raise native.NativeError('Contesto TLS senza verifica: serve l\'impronta del certificato.')
        self.tls_port = port; self.tls_context = tls_context or pinned_context(); self._wrap = wrap

    def tls_wire(self, deadline, stop, idle):
        return TlsWire(self.host, deadline, stop, idle, port=self.tls_port, context=self.tls_context,
                       pin=self.tls_pin, wrap=self._wrap)

    @contextmanager
    def bounded_wire(self, idle=8, deadline=None):
        if not self.session_id:
            transport = self.tls_wire(self.deadline if deadline is None else min(self.deadline, deadline), self.stop, idle)
            try:
                yield transport
            finally:
                transport.close()
            return
        transport = _TlsSessionWire(self, idle, deadline)
        try:
            yield transport
        finally:
            transport._close()

    def _release(self, packet):
        """As SessionV2._release (one logout, own 2 s budget, never resent), over TLS."""
        try:
            wire = self.tls_wire(time.monotonic() + v2.LOGOUT_SECONDS, None, 1)
        except native.NativeError:
            return False
        try:
            wire.send(packet); wire.frame()
            return True
        except native.NativeError:
            return False
        finally:
            wire.close()
