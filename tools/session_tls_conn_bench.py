# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Owner-run loopback bench: TLS connection handling of the original SDK (byHttps=1) vs SessionTls.

NOT part of the runtime package and never imported by it. Questions raised by the C90
read-only run of camera_native_session_tls.SessionTls (login over TLS ok, then a network
error on every GET and no reply to logout; the C6N answered at 10/60/300 s):

1. how many TLS connections the SDK opens for login and requests, whether two are ever
   open at the same time, whether the login connection is reused;
2. whether it offers and obtains TLS session resumption (session id, session ticket,
   TLS 1.3 PSK); seen server side as ``session_reused`` of Python ``ssl``;
3. how it closes: close_notify or not, then FIN or reset, and who closes first;
4. the pauses between connections, the handshake timeout and the retries after a slow
   (delayed ServerHello) or refused (FIN, reset, fatal alert, silence) handshake.

The fake device is a raw socket + ``ssl.MemoryBIO`` TLS server, so the closing records and
the TCP end (FIN or reset) are seen separately. Loopback only (127.0.0.1, ephemeral
ports), synthetic values, black-box: the SDK is only called through its public API,
nothing is disassembled, no camera or network device is contacted. The self-signed
certificate is generated in a temporary folder and deleted afterwards. The fixture keeps
only connection facts (times, command words, TLS flags, record types and lengths): no
key, MAC, certificate or packet body.

    python tools/session_tls_conn_bench.py --sdk-dir <folder with HCNetSDK.dll>
        [--output tests/fixtures/test_session_tls_conn_sdk_fixtures.json] [--only sdk|session_tls]

The ``session_tls`` part needs no DLL: the loopback test test_session_tls_conn.py runs it
against the same fake device. Its clients: ``session_tls`` = the module as it is (since
422dbf4 TlsWire.close resets as the SDK), ``proposed_reset_close`` = the same reset close
kept as a separate transport, ``fin_close`` = shutdown + FIN (what the module did before
422dbf4, for comparison), ``notify_close`` = close_notify then FIN (comparison only).

``--only sdk`` / ``--only session_tls`` regenerate that part only: an existing output file
keeps its other parts (and their capture time in ``captured_utc_parts``), so a partial run
on the default fixture never drops the SDK measurements.
"""
from __future__ import annotations
import argparse
import ctypes as C
import datetime as dt
import ipaddress
import json
from pathlib import Path
import select
import socket
import ssl
import struct
import sys
import tempfile
import threading
import time
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / 'tools'))
from localcamhub_app.cameras.hikvision import camera_native as native  # noqa: E402
from localcamhub_app.cameras.hikvision import camera_native_session_tls as tls  # noqa: E402

FIXTURE = ROOT / 'tests' / 'fixtures' / 'test_session_tls_conn_sdk_fixtures.json'
LOOPBACK = '127.0.0.1'
LOGIN, LOGOUT, ALIVE, TIME_GET = 0x10000, 0x10100, 0x10200, 0x20500
SYNTHETIC_HOST = '192.0.2.78'
_CONNECT = socket.create_connection
ALERT_HANDSHAKE_FAILURE = bytes.fromhex('15030300020228')
GRACE = 1.5  # seconds the device waits for the TCP end after a close_notify
OVERLAP_SLACK = .005
# TLS_RSA_WITH_* (static RSA key exchange, no forward secrecy): IANA code points
RSA_KEY_EXCHANGE = frozenset({0x002f, 0x0035, 0x003c, 0x003d, 0x009c, 0x009d, 0x0041, 0x0084, 0x00ba, 0x00c0,
                              0xc09c, 0xc09d, 0xc0a0, 0xc0a1})


# -- certificate and contexts ----------------------------------------------------------
def self_signed(folder, name='tls-conn-bench'):
    """(cert path, key path, pin) of a fresh self-signed certificate for 127.0.0.1."""
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
    from cryptography.x509.oid import NameOID
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, name)])
    now = dt.datetime.now(dt.timezone.utc)
    cert = (x509.CertificateBuilder().subject_name(subject).issuer_name(subject).public_key(key.public_key())
            .serial_number(x509.random_serial_number()).not_valid_before(now - dt.timedelta(days=1))
            .not_valid_after(now + dt.timedelta(days=2))
            .add_extension(x509.SubjectAlternativeName([x509.IPAddress(ipaddress.ip_address(LOOPBACK))]), False)
            .sign(key, hashes.SHA256()))
    cert_path, key_path = Path(folder) / (name + '.crt'), Path(folder) / (name + '.key')
    cert_path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    key_path.write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.TraditionalOpenSSL,
                                           serialization.NoEncryption()))
    return cert_path, key_path, tls.certificate_fingerprint(cert.public_bytes(serialization.Encoding.DER))


def server_context(cert_path, key_path, maximum=ssl.TLSVersion.TLSv1_2):
    """Server context with OpenSSL's default session cache and tickets (resumption possible).
    The physical C6N and C90 negotiated TLS 1.2 (probe 2026-11-27): that is the default."""
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(cert_path, key_path)
    context.maximum_version = maximum
    return context


# -- ClientHello facts -----------------------------------------------------------------
def client_hello_facts(record):
    """Resumption-related facts of one TLS ClientHello record (no bytes kept)."""
    facts = {'record_version': None, 'session_id_len': None, 'ticket_ext': None, 'ticket_len': 0, 'psk_ext': False,
             'offers_tls13': False, 'extended_master_secret': False, 'server_name': False, 'cipher_suites': None}
    try:
        if record[0] != 0x16 or record[5] != 0x01:
            return facts
        facts['record_version'] = '%#06x' % struct.unpack_from('!H', record, 1)[0]
        body = record[9:]
        pos = 2 + 32
        sid = body[pos]; facts['session_id_len'] = sid; pos += 1 + sid
        suites = struct.unpack_from('!H', body, pos)[0]; facts['cipher_suites'] = suites // 2
        ids = [struct.unpack_from('!H', body, pos + 2 + 2 * i)[0] for i in range(suites // 2)]
        facts['rsa_key_exchange_suites'] = sum(1 for i in ids if i in RSA_KEY_EXCHANGE)
        facts['ecdhe_suites'] = sum(1 for i in ids if 0xc000 <= i <= 0xc0ff or 0xcca8 <= i <= 0xccad)
        pos += 2 + suites
        pos += 1 + body[pos]
        end = pos + 2 + struct.unpack_from('!H', body, pos)[0]; pos += 2
        facts['ticket_ext'] = False
        while pos + 4 <= end:
            kind, size = struct.unpack_from('!HH', body, pos); data = body[pos + 4:pos + 4 + size]; pos += 4 + size
            if kind == 0:
                facts['server_name'] = True
            elif kind == 23:
                facts['extended_master_secret'] = True
            elif kind == 35:
                facts['ticket_ext'] = True; facts['ticket_len'] = size
            elif kind == 41:
                facts['psk_ext'] = True
            elif kind == 43:
                versions = [struct.unpack_from('!H', data, 1 + 2 * i)[0] for i in range(data[0] // 2)] if data else []
                facts['offers_tls13'] = 0x0304 in versions
    except (IndexError, struct.error):
        pass
    return facts


# -- fake device -----------------------------------------------------------------------
class TlsConnDevice:
    """Loopback TLS fake device that logs every connection.

    ``policy(index, record)`` -> action for connection ``index`` (0-based, in accept
    order), decided after its ClientHello: ``'ok'``, ``('delay', s)`` (ServerHello after
    ``s`` seconds), ``'drop'`` (FIN), ``'reset'`` (RST), ``'alert'`` (fatal
    handshake_failure, then FIN), ``'silent'`` (no answer until ``hold``).
    ``slot`` (an EMULATED hypothesis, not a measured camera) gives the device ONE TLS
    worker: while it is held, a new TLS connection gets ``slot_busy`` (``'reset'`` or
    ``'silent'``) after its ClientHello. ``slot_release`` says which client close frees
    it at once: ``'close_notify'``, ``'reset_or_close_notify'`` or ``'tcp_end'`` (any);
    any other close keeps it for ``slot_stuck`` more seconds.
    ``login`` is an object with ``reply(step, packet)`` (default: the bench's TimedLogin)."""

    def __init__(self, context, *, policy=None, hold=20.0, slot=False, slot_release='tcp_end', slot_busy='reset',
                 slot_stuck=60.0, login=None):
        self.context = context; self.policy = policy or (lambda index, record: 'ok'); self.hold = hold
        self.slot = slot; self.slot_release = slot_release; self.slot_busy = slot_busy; self.slot_stuck = slot_stuck
        self.slot_owner = None; self.slot_until = None
        self.lock = threading.Lock(); self.connections = []; self.second_reply_at = None; self.packets = []
        self.login = login; self.state = {}
        self.listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.listener.bind((LOOPBACK, 0)); self.listener.listen(16); self.port = self.listener.getsockname()[1]
        self.threads = []
        threading.Thread(target=self._accept, daemon=True).start()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        try:
            self.listener.close()
        except OSError:
            pass

    def connect(self, address, timeout=None, *args, **kwargs):
        """socket.create_connection replacement for SessionTls: only the synthetic host."""
        if tuple(address) != (SYNTHETIC_HOST, tls.DEFAULT_TLS_PORT):
            raise AssertionError('Only the synthetic host and TLS port are redirected to the bench.')
        return _CONNECT((LOOPBACK, self.port), timeout)

    def wait_idle(self, timeout=5.0):
        """Wait until every connection thread finished (closing facts complete)."""
        end = time.monotonic() + timeout
        for thread in list(self.threads):
            thread.join(max(0, end - time.monotonic()))

    def _accept(self):
        while True:
            try:
                conn, address = self.listener.accept()
            except OSError:
                return
            if address[0] != LOOPBACK:
                conn.close(); continue
            record = {'opened': time.monotonic(), 'tls': False, 'hello': None, 'action': None, 'hello_at': None,
                      'handshake_done': None, 'tls_version': None, 'session_reused': None, 'requests': [],
                      'replies': [], 'closed': None, 'closed_by': None, 'close_kind': None, 'client_gave_up_after': None,
                      'post_reply_records': [], 'tls_error': None, 'slot': None}
            with self.lock:
                record['index'] = len(self.connections); self.connections.append(record)
            thread = threading.Thread(target=self._serve, args=(conn, record), daemon=True)
            self.threads.append(thread); thread.start()

    # raw helpers
    @staticmethod
    def _recv(conn, timeout):
        """bytes, b'' (FIN) or 'reset'; None on timeout."""
        ready = select.select([conn], [], [], timeout)[0]
        if not ready:
            return None
        try:
            return conn.recv(65536)
        except (ConnectionResetError, ConnectionAbortedError):
            return 'reset'
        except OSError:
            return 'reset'

    @staticmethod
    def _records(stream, out, t):
        """Split complete TLS records off ``stream`` (bytearray) into ``out`` as (t, type, len)."""
        while len(stream) >= 5:
            size = struct.unpack_from('!H', stream, 3)[0]
            if len(stream) < 5 + size:
                break
            out.append((t, stream[0], size)); del stream[:5 + size]

    def _serve(self, conn, record):
        try:
            self._serve_inner(conn, record)
        except Exception as error:  # noqa: BLE001 - bench must log, not die
            record['tls_error'] = record['tls_error'] or ('bench:' + type(error).__name__)
        finally:
            if record['closed'] is None:
                record['closed'] = time.monotonic()
            with self.lock:
                if self.slot_owner == record['index'] and self.slot_until is None:
                    kind = str(record['close_kind'])
                    freed = (self.slot_release == 'tcp_end' or kind.startswith('close_notify')
                             or (self.slot_release == 'reset_or_close_notify' and kind.startswith('reset')))
                    self.slot_until = time.monotonic() + (0 if freed else self.slot_stuck)
                    record['slot'] = 'freed' if freed else 'stuck'
            try:
                conn.close()
            except OSError:
                pass

    def _end(self, record, by, kind):
        record['closed'] = time.monotonic(); record['closed_by'] = by; record['close_kind'] = kind

    def _serve_inner(self, conn, record):
        conn.setblocking(True)
        stream = bytearray(); records = []
        while len(stream) < 5 or len(stream) < 5 + struct.unpack_from('!H', stream, 3)[0]:
            chunk = self._recv(conn, self.hold)
            if chunk is None:
                return self._end(record, 'device', 'idle_timeout_before_hello')
            if chunk in (b'', 'reset'):
                return self._end(record, 'client', 'fin_before_hello' if chunk == b'' else 'reset_before_hello')
            stream.extend(chunk)
        if stream[0] != 0x16:
            return self._end(record, 'device', 'not_tls')
        record['tls'] = True; record['hello_at'] = time.monotonic()
        hello_size = 5 + struct.unpack_from('!H', stream, 3)[0]
        record['hello'] = client_hello_facts(bytes(stream[:hello_size]))
        pending = bytes(stream); stream.clear()
        action = self.policy(record['index'], record)
        with self.lock:
            if self.slot and action == 'ok':
                if self.slot_owner is not None and (self.slot_until is None or time.monotonic() < self.slot_until):
                    action = self.slot_busy; record['slot'] = 'busy'
                else:
                    self.slot_owner = record['index']; self.slot_until = None; record['slot'] = 'taken'
        record['action'] = action if isinstance(action, str) else '%s:%s' % action
        if action in ('drop', 'reset', 'alert'):
            if action == 'reset':
                conn.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack('ii', 1, 0))
            elif action == 'alert':
                conn.sendall(ALERT_HANDSHAKE_FAILURE)
            self._end(record, 'device', action)
            if action != 'reset':
                try:
                    conn.shutdown(socket.SHUT_WR)
                except OSError:
                    pass
                time.sleep(.2)
            return None
        wait = self.hold if action == 'silent' else (action[1] if isinstance(action, tuple) else 0)
        end = time.monotonic() + wait
        while time.monotonic() < end:
            chunk = self._recv(conn, min(.05, max(0, end - time.monotonic())))
            if chunk is None:
                continue
            if chunk in (b'', 'reset'):
                record['client_gave_up_after'] = round(time.monotonic() - record['hello_at'], 2)
                return self._end(record, 'client', 'fin_during_handshake' if chunk == b'' else 'reset_during_handshake')
            pending += chunk
        if action == 'silent':
            return self._end(record, 'device', 'silent_timeout')
        incoming, outgoing = ssl.MemoryBIO(), ssl.MemoryBIO()
        obj = self.context.wrap_bio(incoming, outgoing, server_side=True)
        incoming.write(pending)

        def flush():
            data = outgoing.read()
            if data:
                conn.sendall(data)

        while True:
            try:
                obj.do_handshake(); break
            except ssl.SSLWantReadError:
                flush()
                chunk = self._recv(conn, self.hold)
                if chunk is None:
                    return self._end(record, 'device', 'idle_timeout_in_handshake')
                if chunk in (b'', 'reset'):
                    return self._end(record, 'client', 'fin_in_handshake' if chunk == b'' else 'reset_in_handshake')
                incoming.write(chunk)
            except ssl.SSLError as error:
                record['tls_error'] = type(error).__name__ + ':' + str(error.reason or '')
                flush()
                return self._end(record, 'device', 'handshake_failed')
        flush()
        record['handshake_done'] = time.monotonic(); record['tls_version'] = obj.version()
        record['session_reused'] = bool(obj.session_reused); record['cipher'] = (obj.cipher() or (None,))[0]
        buffer = bytearray(); last_reply = None
        while True:
            # one framed request
            while len(buffer) < 16 or len(buffer) < struct.unpack_from('!I', buffer)[0]:
                try:
                    data = obj.read(65536)
                    if data:
                        buffer.extend(data); continue
                    # CPython returns b'' (not SSLZeroReturnError) for a received close_notify;
                    # with a MemoryBIO "no data yet" is SSLWantReadError instead.
                    return self._after_close_notify(conn, obj, outgoing, record, last_reply, records)
                except ssl.SSLWantReadError:
                    pass
                except ssl.SSLZeroReturnError:
                    return self._after_close_notify(conn, obj, outgoing, record, last_reply, records)
                except ssl.SSLError as error:
                    record['tls_error'] = type(error).__name__ + ':' + str(error.reason or '')
                    return self._end(record, 'client', 'tls_error')
                chunk = self._recv(conn, self.hold)
                if chunk is None:
                    return self._end(record, 'device', 'idle_timeout')
                if chunk in (b'', 'reset'):
                    self._post(record, records, last_reply)
                    return self._end(record, 'client', ('fin' if chunk == b'' else 'reset') + '_without_close_notify')
                raw = bytearray(chunk); self._records(raw, records, time.monotonic()); incoming.write(chunk)
                if len(buffer) >= 4 and not 16 <= struct.unpack_from('!I', buffer)[0] <= 1024 ** 2:
                    return self._end(record, 'device', 'bad_size')
            size = struct.unpack_from('!I', buffer)[0]
            packet = bytes(buffer[:size]); del buffer[:size]
            command = struct.unpack_from('!I', packet, 12)[0]
            with self.lock:
                record['requests'].append((time.monotonic(), command)); self.packets.append(packet)
            reply = self._reply(packet, command, record)
            obj.write(reply); flush(); last_reply = time.monotonic(); record['replies'].append(last_reply)

    def _reply(self, packet, command, record):
        import sdk_oracle as oracle
        if command == LOGIN:
            step = sum(1 for _, c in record['requests'] if c == LOGIN) - 1
            login = self.login
            if login is None:
                if 'login' not in self.state:
                    from session_lifetime_bench import TimedLogin
                    self.state['login'] = TimedLogin()
                login = self.state['login']
            reply = login.reply(step, packet)
            if step == 1 and self.second_reply_at is None:
                self.second_reply_at = time.monotonic()
            return reply
        if command == TIME_GET:
            return oracle.frame(0, 1, struct.pack('!6I', 2026, 11, 27, 10, 0, 0))
        return oracle.ACK

    def _post(self, record, records, last_reply):
        if last_reply is not None:
            record['post_reply_records'] = [{'type': kind, 'len': size} for t, kind, size in records if t > last_reply]

    def _after_close_notify(self, conn, obj, outgoing, record, last_reply, records):
        """Client close_notify received: answer with ours, then see how TCP ends."""
        self._post(record, records, last_reply)
        try:
            obj.unwrap()
        except ssl.SSLError:
            pass
        try:
            data = outgoing.read()
            if data:
                conn.sendall(data)
        except OSError:
            return self._end(record, 'client', 'close_notify_then_reset')
        chunk = None; end = time.monotonic() + GRACE
        while time.monotonic() < end:
            chunk = self._recv(conn, max(0, end - time.monotonic()))
            if chunk in (b'', 'reset', None):
                break
        kind = {b'': 'close_notify_then_fin', 'reset': 'close_notify_then_reset', None: 'close_notify_tcp_left_open'}.get(chunk, 'close_notify_then_data')
        return self._end(record, 'client', kind)

    def report(self):
        """Connection logs, times in seconds from the second login reply (else first open)."""
        with self.lock:
            origin = self.second_reply_at or (self.connections[0]['opened'] if self.connections else 0)
            rel = lambda t: None if t is None else round(t - origin, 2)  # noqa: E731
            out = []
            for r in self.connections:
                # Device-side times: the accept of the next connection and the reset of the
                # previous one are seen by different threads, so overlaps under OVERLAP_SLACK
                # are ordering noise, not two connections open at once.
                overlap = [o['index'] for o in self.connections if o is not r and o['closed'] is not None
                           and r['closed'] is not None
                           and min(o['closed'], r['closed']) - max(o['opened'], r['opened']) > OVERLAP_SLACK]
                out.append({'index': r['index'], 'opened': rel(r['opened']), 'closed': rel(r['closed']),
                            'open_together_with': overlap, 'cipher': r.get('cipher'),
                            'closed_by': r['closed_by'], 'close_kind': r['close_kind'], 'action': r['action'],
                            'tls': r['tls'], 'tls_version': r['tls_version'], 'session_reused': r['session_reused'],
                            'hello': r['hello'], 'tls_error': r['tls_error'], 'slot': r['slot'],
                            'client_gave_up_after': r['client_gave_up_after'],
                            'handshake_seconds': None if r['handshake_done'] is None or r['hello_at'] is None
                            else round(r['handshake_done'] - r['hello_at'], 2),
                            'close_after_reply': round(r['closed'] - r['replies'][-1], 3) if r['replies'] and r['closed'] else None,
                            'post_reply_records': r['post_reply_records'],
                            'requests': [{'command': '%#x' % c, 'at': rel(t)} for t, c in r['requests']]})
        return out


def connection_summary(connections):
    """Derived facts: counts, maximum overlap, gaps, resumption, close kinds."""
    peak = 1 + max((len(c['open_together_with']) for c in connections), default=-1)
    ordered = sorted(connections, key=lambda c: c['opened'])
    gaps = [round(b['opened'] - a['closed'], 2) for a, b in zip(ordered, ordered[1:])
            if a['closed'] is not None and b['opened'] is not None]
    login_conns = [c for c in connections if any(r['command'] == '%#x' % LOGIN for r in c['requests'])]
    return {'connections': len(connections), 'tls_connections': sum(1 for c in connections if c['tls']),
            'max_open_at_once': peak, 'gaps_between_connections': gaps,
            'requests_per_connection': [len(c['requests']) for c in ordered],
            'login_connection_reused': any(len({r['command'] for r in c['requests']}) > 1 for c in login_conns),
            'session_reused': [c['session_reused'] for c in ordered if c['tls_version']],
            'ticket_offered_len': [c['hello']['ticket_len'] if c['hello'] else None for c in ordered],
            'close_kinds': [c['close_kind'] for c in ordered], 'closed_by': [c['closed_by'] for c in ordered],
            'close_after_reply': [c['close_after_reply'] for c in ordered]}


# Emulated device hypotheses (NOT measurements of a camera): one TLS worker that is freed
# at once only by some kinds of client close, otherwise held for 60 s.
EMULATIONS = {
    'one_slot_freed_by_close_notify': dict(slot=True, slot_release='close_notify', slot_busy='reset'),
    'one_slot_stuck_after_fin': dict(slot=True, slot_release='reset_or_close_notify', slot_busy='silent', slot_stuck=60.0),
}


# -- SessionTls and the proposed transport (no DLL) -------------------------------------
class ResetCloseTlsWire(tls.TlsWire):
    """TlsWire closing as the SDK does over TLS: no close_notify, TCP reset (SO_LINGER 0)
    right after the reply. Same change as the diff proposed in
    docs/integration/pyezvizapi-session.md ("Connessioni TLS"); kept here so that the bench,
    the loopback test and tools/session_tls_check.py can run it without touching the module."""

    def close(self):
        self.abort()


class FinCloseTlsWire(tls.TlsWire):
    """For comparison only (NOT what the SDK does): no close_notify, shutdown + FIN, i.e. the
    close of camera_native_session_tls before 422dbf4 (plain camera_native.Wire.close)."""

    def close(self):
        native.Wire.close(self)


class NotifyCloseTlsWire(tls.TlsWire):
    """For comparison only (NOT what the SDK does): close_notify, then shutdown + FIN."""

    def close(self):
        if self.sock:
            try:
                self.sock.settimeout(.5); self.sock.unwrap()
            except (OSError, ssl.SSLError, ValueError):
                pass
        native.Wire.close(self)


def session_class(wire_class):
    """SessionTls whose connections are ``wire_class`` (a TlsWire subclass)."""
    class Variant(tls.SessionTls):
        def tls_wire(self, deadline, stop, idle):
            return wire_class(self.host, deadline, stop, idle, port=self.tls_port, context=self.tls_context,
                              pin=self.tls_pin, wrap=self._wrap)
    Variant.__name__ = 'SessionTls_' + wire_class.__name__
    return Variant


ProposedSessionTls = session_class(ResetCloseTlsWire)
FinSessionTls = session_class(FinCloseTlsWire)
NotifySessionTls = session_class(NotifyCloseTlsWire)
CLIENTS = (('session_tls', tls.SessionTls), ('proposed_reset_close', ProposedSessionTls),
           ('fin_close', FinSessionTls), ('notify_close', NotifySessionTls))
SESSION_TLS_PARTS = tuple(name for name, _ in CLIENTS)


def run_client(device, pin, *, cls=None, burst=5, pause=1.0):
    """login, ``burst`` GETs back to back, pause, GET, TestDVRAlive, logout (SessionTls)."""
    cls = cls or tls.SessionTls
    steps = {}
    with patch.object(tls.socket, 'create_connection', device.connect):
        session = cls({'host': SYNTHETIC_HOST, 'username': 'synthetic', 'password': 'synthetic-only'}, pin_sha256=pin)
        started = time.monotonic()
        try:
            session.login(); steps['login'] = {'ok': True, 'seconds': round(time.monotonic() - started, 2)}
        except native.NativeError as error:
            steps['login'] = {'ok': False, 'error': type(error).__name__, 'seconds': round(time.monotonic() - started, 2)}
            device.wait_idle(); return {'steps': steps, 'connections': device.report()}
        session.deadline = float('inf')

        def get():
            started = time.monotonic()
            try:
                with session.wire() as wire:
                    wire.send(session.command(TIME_GET)); status = wire.frame()[1]
                return {'ok': status == 1, 'seconds': round(time.monotonic() - started, 2)}
            except native.NativeError as error:
                return {'ok': False, 'error': type(error).__name__, 'seconds': round(time.monotonic() - started, 2)}
        steps['burst'] = [get() for _ in range(burst)]
        time.sleep(pause); steps['get_after_pause'] = get()
        try:
            with session.wire() as wire:
                wire.send(session.command(ALIVE)); wire.frame(); steps['alive'] = {'ok': True}
        except native.NativeError as error:
            steps['alive'] = {'ok': False, 'error': type(error).__name__}
        try:
            session.close(); steps['logout'] = {'ok': True}
        except native.NativeError as error:
            steps['logout'] = {'ok': False, 'error': type(error).__name__}
    time.sleep(GRACE + .3); device.wait_idle()
    return {'steps': steps, 'connections': device.report()}


def client_get_case(device, pin, *, cls=None):
    """login, then ONE GET (the connection the policy disturbs), then logout."""
    cls = cls or tls.SessionTls
    with patch.object(tls.socket, 'create_connection', device.connect):
        session = cls({'host': SYNTHETIC_HOST, 'username': 'synthetic', 'password': 'synthetic-only'}, pin_sha256=pin)
        session.login(); session.deadline = float('inf')
        started = time.monotonic()
        try:
            with session.wire() as wire:
                wire.send(session.command(TIME_GET)); ok = wire.frame()[1] == 1; error = None
        except native.NativeError as exc:
            ok, error = False, type(exc).__name__
        result = {'ok': ok, 'error': error, 'seconds': round(time.monotonic() - started, 2)}
        try:
            session.close()
        except native.NativeError:
            pass
    time.sleep(.3); device.wait_idle(timeout=8)
    return {'get': result, 'connections': device.report()}


def session_tls_part(cert, key, pin, *, delays=(2.0, 6.0), refusals=('drop', 'reset', 'alert')):
    """Every SessionTls (current and proposed) case, against fresh fake devices. No DLL."""
    out = {}
    for name, cls in CLIENTS:
        part = {}
        for label, maximum in (('tls12', ssl.TLSVersion.TLSv1_2), ('tls13', ssl.TLSVersion.TLSv1_3)):
            with TlsConnDevice(server_context(cert, key, maximum)) as device:
                case = run_client(device, pin, cls=cls); case['summary'] = connection_summary(case['connections'])
                part['baseline_' + label] = case
        for emulation, options in EMULATIONS.items():
            with TlsConnDevice(server_context(cert, key), **options) as device:
                case = run_client(device, pin, cls=cls, burst=2); case['summary'] = connection_summary(case['connections'])
                part[emulation] = case
        for delay in delays:
            with TlsConnDevice(server_context(cert, key), policy=lambda i, r, d=delay: ('delay', d) if i == 1 else 'ok') as device:
                case = client_get_case(device, pin, cls=cls); case['summary'] = connection_summary(case['connections'])
                part['get_handshake_delay_%g' % delay] = case
        for refusal in refusals:
            with TlsConnDevice(server_context(cert, key), policy=lambda i, r, a=refusal: a if i == 1 else 'ok') as device:
                case = client_get_case(device, pin, cls=cls); case['summary'] = connection_summary(case['connections'])
                part['get_handshake_' + refusal] = case
        out[name] = part
    return out


# -- original SDK ----------------------------------------------------------------------
def load_sdk_untouched_timeouts(folder):
    """As sdk_oracle.Sdk.load (same init configuration) but WITHOUT NET_DVR_SetConnectTime
    and NET_DVR_SetRecvTimeOut, to observe the SDK's own default handshake timeout."""
    import hashlib
    import os
    import sdk_oracle as oracle
    folder = Path(folder).resolve(); dll = folder / 'HCNetSDK.dll'
    if sys.platform != 'win32' or not dll.is_file():
        raise SystemExit('HCNetSDK.dll not found in --sdk-dir.')
    if ROOT in dll.parents:
        raise SystemExit('Refusing to load an SDK copy inside the repository.')
    for path in (folder, folder / 'HCNetSDKCom'):
        if path.is_dir():
            os.add_dll_directory(str(path))
    sdk = oracle.Sdk(C.WinDLL(str(dll)), hashlib.sha256(dll.read_bytes()).hexdigest(), folder)
    init_cfg = sdk.fn('NET_DVR_SetSDKInitCfg', [C.c_int32, C.c_void_p], C.c_int32)
    location = C.create_string_buffer(384); location.value = str(folder).encode('mbcs'); init_cfg(2, location)
    for command, pattern in ((3, '*crypto*.dll'), (4, '*ssl*.dll')):
        match = next(folder.glob(pattern), None)
        if match:
            init_cfg(command, C.create_string_buffer(str(match).encode('mbcs')))
    if not sdk.fn('NET_DVR_Init', [], C.c_int32)():
        raise SystemExit('SDK init failed.')
    return sdk


class SdkBench:
    def __init__(self, sdk_dir, *, default_timeouts=False):
        import sdk_oracle as oracle
        self.oracle = oracle
        self.sdk = load_sdk_untouched_timeouts(sdk_dir) if default_timeouts else oracle.Sdk.load(sdk_dir)
        I32, U32 = C.c_int32, C.c_uint32
        self.get = self.sdk.fn('NET_DVR_GetDVRConfig', [I32, U32, I32, C.c_void_p, U32, C.POINTER(U32)], I32)
        self.alive = self.sdk.fn('NET_DVR_TestDVRAlive', [I32], I32)
        self.logout = self.sdk.fn('NET_DVR_Logout', [I32], I32)
        self.connect_time = self.sdk.fn('NET_DVR_SetConnectTime', [U32, U32], I32)
        self.recv_timeout = self.sdk.fn('NET_DVR_SetRecvTimeOut', [U32], I32)

    def timeouts(self, connect_ms=3000, attempts=1, recv_ms=3000):
        self.connect_time(connect_ms, attempts); self.recv_timeout(recv_ms)
        return {'connect_ms': connect_ms, 'attempts': attempts, 'recv_ms': recv_ms}

    def login(self, device):
        from localcamhub_app.cameras import sd_recordings_sdk as reference
        login = reference.Login(); login.address = LOOPBACK.encode('ascii'); login.port = device.port
        login.username = b'synthetic'; login.password = b'synthetic-only'; login.https = 1; login.mode = 0
        info = C.create_string_buffer(1024)
        fn = self.sdk.fn('NET_DVR_Login_V40', [C.POINTER(reference.Login), C.c_void_p], C.c_int32)
        started = time.monotonic(); uid = fn(C.byref(login), info)
        return uid, (self.sdk.last_error() if uid < 0 else 0), round(time.monotonic() - started, 2)

    def sdk_get(self, uid):
        buffer = C.create_string_buffer(256); returned = C.c_uint32()
        started = time.monotonic(); ok = self.get(uid, 118, 1, buffer, 256, C.byref(returned))
        return {'ok': bool(ok), 'error': 0 if ok else self.sdk.last_error(), 'seconds': round(time.monotonic() - started, 2)}

    def full(self, device, burst=5, pause=1.0):
        uid, error, seconds = self.login(device)
        steps = {'login': {'ok': uid >= 0, 'error': error, 'seconds': seconds}}
        if uid >= 0:
            steps['burst'] = [self.sdk_get(uid) for _ in range(burst)]
            time.sleep(pause); steps['get_after_pause'] = self.sdk_get(uid)
            steps['alive'] = {'ok': bool(self.alive(uid))}
            steps['logout'] = {'ok': bool(self.logout(uid))}
        time.sleep(GRACE + .3); device.wait_idle()
        return {'steps': steps, 'connections': device.report()}

    def get_case(self, device):
        uid, error, seconds = self.login(device)
        if uid < 0:
            return {'login': {'ok': False, 'error': error, 'seconds': seconds}, 'connections': device.report()}
        result = self.sdk_get(uid)
        self.logout(uid); time.sleep(.3); device.wait_idle(timeout=8)
        return {'get': result, 'connections': device.report()}

    def login_case(self, device):
        uid, error, seconds = self.login(device)
        if uid >= 0:
            self.logout(uid)
        time.sleep(.3); device.wait_idle(timeout=8)
        return {'login': {'ok': uid >= 0, 'error': error, 'seconds': seconds}, 'connections': device.report()}

    def run_defaults(self, cert, key):
        """Handshake timeout and retries with the SDK's own default timeouts (fresh process)."""
        out = {'timeouts': 'SDK defaults (NET_DVR_SetConnectTime / SetRecvTimeOut never called)'}
        for target in ('login', 'get'):
            index = 0 if target == 'login' else 1
            with TlsConnDevice(server_context(cert, key), hold=40.0,
                               policy=lambda i, r, n=index: 'silent' if i == n else 'ok') as device:
                case = self.login_case(device) if target == 'login' else self.get_case(device)
                case['summary'] = connection_summary(case['connections'])
                out[target + '_handshake_silent'] = case
        return out

    def run(self, cert, key, *, quick=False):
        out = {}
        out['timeouts_default'] = self.timeouts()
        for label, maximum in (('tls12', ssl.TLSVersion.TLSv1_2), ('tls13', ssl.TLSVersion.TLSv1_3)):
            with TlsConnDevice(server_context(cert, key, maximum)) as device:
                case = self.full(device); case['summary'] = connection_summary(case['connections'])
                out['baseline_' + label] = case
        for emulation, options in EMULATIONS.items():
            with TlsConnDevice(server_context(cert, key), **options) as device:
                case = self.full(device, burst=2); case['summary'] = connection_summary(case['connections'])
                out[emulation] = case
        delays = (1.0, 2.0, 4.0, 6.0) if not quick else (2.0, 6.0)
        refusals = ('drop', 'reset', 'alert', 'silent')
        for timeouts in ((3000, 1, 3000), (3000, 3, 3000), (5000, 1, 8000)):
            tag = 'c%d_a%d_r%d' % timeouts; settings = self.timeouts(*timeouts); block = {'timeouts': settings}
            for delay in delays:
                with TlsConnDevice(server_context(cert, key), policy=lambda i, r, d=delay: ('delay', d) if i == 1 else 'ok') as device:
                    case = self.get_case(device); case['summary'] = connection_summary(case['connections'])
                    block['get_handshake_delay_%g' % delay] = case
            for refusal in refusals:
                with TlsConnDevice(server_context(cert, key), hold=12.0,
                                   policy=lambda i, r, a=refusal: a if i == 1 else 'ok') as device:
                    case = self.get_case(device); case['summary'] = connection_summary(case['connections'])
                    block['get_handshake_' + refusal] = case
            for delay in delays:
                with TlsConnDevice(server_context(cert, key), policy=lambda i, r, d=delay: ('delay', d) if i == 0 else 'ok') as device:
                    case = self.login_case(device); case['summary'] = connection_summary(case['connections'])
                    block['login_handshake_delay_%g' % delay] = case
            for refusal in refusals:
                with TlsConnDevice(server_context(cert, key), hold=12.0,
                                   policy=lambda i, r, a=refusal: a if i == 0 else 'ok') as device:
                    case = self.login_case(device); case['summary'] = connection_summary(case['connections'])
                    block['login_handshake_' + refusal] = case
            out[tag] = block
            if quick:
                break
        self.timeouts()
        return out


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument('--sdk-dir'); parser.add_argument('--output', default=str(FIXTURE))
    parser.add_argument('--only', choices=('sdk', 'session_tls'))
    parser.add_argument('--quick', action='store_true', help='fewer delays, one timeout setting')
    parser.add_argument('--sdk-defaults-child', action='store_true', help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    if args.sdk_defaults_child:  # one SDK init per process: the default-timeout run has its own
        with tempfile.TemporaryDirectory() as folder:
            cert, key, _ = self_signed(folder)
            bench = SdkBench(args.sdk_dir, default_timeouts=True)
            result = bench.run_defaults(cert, key); bench.sdk.cleanup()
        Path(args.output).write_text(json.dumps(result, sort_keys=True), encoding='utf-8')
        return 0
    now = time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())
    data = {'source': 'loopback fake TLS device (raw socket + MemoryBIO), synthetic values; original HCNetSDK '
                      'byHttps=1 through its public API only; no key, MAC, certificate or body stored',
            'captured_utc': now,
            'times': 'seconds from the second login reply (else from the first connection)',
            'device': 'TLS 1.2 unless the case says tls13; OpenSSL session cache and tickets on; '
                      'answers a close_notify with its own and waits %.1f s for the TCP end' % GRACE}
    data = partial_base(data, args.only, Path(args.output), now)
    with tempfile.TemporaryDirectory() as folder:
        cert, key, pin = self_signed(folder)
        if args.only != 'session_tls':
            if not args.sdk_dir:
                raise SystemExit('--sdk-dir is needed for the SDK part.')
            bench = SdkBench(args.sdk_dir); data['dll_sha256'] = bench.sdk.dll_sha256
            data['sdk'] = bench.run(cert, key, quick=args.quick); bench.sdk.cleanup()
            import subprocess
            child = Path(folder) / 'defaults.json'
            subprocess.run([sys.executable, '-W', 'ignore', str(Path(__file__).resolve()), '--sdk-dir', args.sdk_dir,
                            '--sdk-defaults-child', '--output', str(child)], check=True, timeout=300)
            data['sdk']['sdk_default_timeouts'] = json.loads(child.read_text(encoding='utf-8'))
        if args.only != 'sdk':
            data.update(session_tls_part(cert, key, pin))
    for part in ('sdk',) + tuple(name for name, _ in CLIENTS):
        for name, case in _cases(data.get(part) or {}):
            print(part, name, json.dumps(case.get('summary')), json.dumps({k: v for k, v in case.items()
                                                                            if k not in ('connections', 'summary')}))
    Path(args.output).write_text(json.dumps(data, indent=1, sort_keys=True) + '\n', encoding='utf-8')
    print('written', args.output)
    return 0


def partial_base(fresh, only, output, now):
    """``fresh`` for a full run; for ``--only`` the existing output with the regenerated
    part removed (so a partial run never drops the other part's measurements)."""
    if not only or not output.exists():
        return fresh
    data = json.loads(output.read_text(encoding='utf-8'))
    parts = data.setdefault('captured_utc_parts', {})
    for name in ('sdk',) + SESSION_TLS_PARTS:
        if name in data:
            parts.setdefault(name, data.get('captured_utc'))
    dropped = ('sdk', 'dll_sha256') if only == 'sdk' else SESSION_TLS_PARTS
    for name in dropped:
        data.pop(name, None)
    for name in (('sdk',) if only == 'sdk' else SESSION_TLS_PARTS):
        parts[name] = now
    for key in ('source', 'times', 'device'):
        data[key] = fresh[key]
    return data


def _cases(part, prefix=''):
    for name, case in part.items():
        if isinstance(case, dict) and 'connections' in case:
            yield prefix + name, case
        elif isinstance(case, dict):
            yield from _cases(case, prefix + name + '/')


if __name__ == '__main__':
    raise SystemExit(main())
