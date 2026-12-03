# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Owner-run physical READ-ONLY check: does one camera speak the SDK over TLS (byHttps)?

NOT part of the package, never imported by production code and never run by the test
suite against a camera. Procedure and interpretation: docs/integration/pyezvizapi-session.md.

    python tools/session_tls_check.py --ini <ip_cameras.ini> --camera <name> --owner-go-ahead
        --output <file OUTSIDE the repository> [--port 8443] [--pin <sha256>] [--schedule 10,60]
        [--close reset|fin|notify] [--settle <s>]

Step ``probe`` (always): one TCP connection to (camera, port) and one TLS handshake, no
application byte sent; records whether TLS is accepted, the TLS version and the SHA-256
fingerprint of the certificate (a public value). Step ``session`` (only with a pin: ``--pin``
or, when it is missing, the camera's ``tls_sha256`` in the ini, i.e. the fingerprint the
owner fixed from a previous probe; ``pin_source`` in the result says which one): one
camera_native_session_tls.SessionTls login, one GET of the device time (0x20500) at each
checkpoint, logout.

Read-only by construction: connections only to the ini camera's address on ``--port``;
inside TLS every packet must be one whole request whose command word is login 0x10000,
logout 0x10100 or GET time 0x20500 (checked at import against
tools/physical_read_check.DENIED), anything else is refused before it is sent; no
retry beyond SessionV2's own re-login on 151/30/34 (counted). Credentials, address and
reply bodies are never printed or written.

``--close`` chooses how every TLS connection (probe and session) is closed: ``reset``
(default) = camera_native_session_tls as it is since 422dbf4, i.e. as the original SDK on
the bench (no close_notify, TCP reset); ``fin`` = no close_notify, shutdown + FIN (the
module before 422dbf4, tools/session_tls_conn_bench.FinSessionTls); ``notify`` =
close_notify then FIN (comparison only). Before 2026-11-28 ``fin`` used the module's
SessionTls, so after 422dbf4 a ``fin`` run closed only the probe with FIN and the session
connections with a reset (docs/pyezvizapi-physical-audit-2026-11-27.json). Each GET records its duration, whether the TCP connect succeeded
and whether the request was sent, so a refused connect, a stalled handshake and a missing
reply can be told apart. ``--settle`` waits between the probe and the session login.
"""
from __future__ import annotations
import argparse
import configparser
from contextlib import contextmanager
import json
from pathlib import Path
import socket
import ssl
import struct
import sys
import time

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / 'tools'))
from localcamhub_app.cameras.hikvision import camera_native as native  # noqa: E402
from localcamhub_app.cameras.hikvision import camera_native_session_tls as tls  # noqa: E402
from localcamhub_app.cameras import ip_cameras  # noqa: E402
import physical_read_check as prc  # noqa: E402
import session_tls_conn_bench as conn_bench  # noqa: E402

LOGIN, LOGOUT, TIME_GET = 0x10000, 0x10100, 0x20500
ALLOWED = frozenset({LOGIN, LOGOUT, TIME_GET})
if ALLOWED & prc.DENIED:
    raise SystemExit('Read-only allowlist overlaps a known write/control word: refusing to run.')
_CONNECT = socket.create_connection
SESSIONS = {'reset': tls.SessionTls, 'fin': conn_bench.FinSessionTls, 'notify': conn_bench.NotifySessionTls}


class Refused(native.NativeError):
    """A connection or packet outside the read-only allowlist, refused before sending."""


class Guarded:
    """Plaintext-side guard on the TLS socket (camera_native_session_tls ``wrap`` hook)."""

    def __init__(self, real, log):
        self._real, self._log = real, log

    def sendall(self, data, *args):
        data = bytes(data)
        if len(data) < 16 or struct.unpack_from('!I', data)[0] != len(data):
            raise Refused('Packet shape refused by the read-only guard.')
        command = struct.unpack_from('!I', data, 12)[0]
        if command not in ALLOWED:
            self._log.append(('refused', command)); raise Refused('Command 0x%x refused by the read-only guard.' % command)
        self._log.append(('sent', command))
        return self._real.sendall(data, *args)

    def send(self, data, *args):
        self.sendall(data); return len(data)

    def __getattr__(self, name):
        return getattr(self._real, name)


@contextmanager
def destination(host, port, connect=None, events=None):
    """Only (host, port) may be connected, for the whole process. ``events`` (a list)
    receives ('connect', ok, seconds) for each allowed TCP connect."""
    real = connect or _CONNECT

    def guarded(address, *args, **kwargs):
        if tuple(address) != (host, port):
            raise Refused('Destination refused by the read-only guard.')
        started = time.monotonic()
        try:
            sock = real(address, *args, **kwargs)
        except OSError:
            if events is not None:
                events.append(('connect', False, round(time.monotonic() - started, 2)))
            raise
        if events is not None:
            events.append(('connect', True, round(time.monotonic() - started, 2)))
        return sock
    original = socket.create_connection
    socket.create_connection = guarded
    try:
        yield
    finally:
        socket.create_connection = original


def _close_tls(sock, close):
    """Close one TLS socket as ``close`` says (see the module docstring)."""
    if close == 'reset':
        try:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack('ii', 1, 0))
        except OSError:
            pass
    elif close == 'notify':
        try:
            sock.settimeout(.5); sock.unwrap()
        except (OSError, ssl.SSLError, ValueError):
            pass
    sock.close()


def probe(host, port, timeout=5.0, close='reset'):
    """TCP + TLS handshake only; no application data. Public certificate facts only."""
    result = {'port': port, 'tcp_open': False, 'tls_accepted': False}
    try:
        raw = socket.create_connection((host, port), timeout=timeout)
    except OSError as error:
        result['error'] = type(error).__name__; return result
    result['tcp_open'] = True
    try:
        sock = tls.pinned_context().wrap_socket(raw, server_hostname=None)
    except (OSError, ssl.SSLError) as error:
        raw.close(); result['error'] = type(error).__name__; return result
    try:
        der = sock.getpeercert(binary_form=True) or b''
        result.update(tls_accepted=True, tls_version=sock.version(), certificate_sha256=tls.certificate_fingerprint(der),
                      certificate_bytes=len(der), cipher=(sock.cipher() or (None,))[0], close=close)
    finally:
        _close_tls(sock, close)
    return result


def load_camera(ini, name):
    """physical_read_check.load_row plus the optional per-camera pin ``tls_sha256``."""
    name, row = prc.load_row(ini, name)
    parser = configparser.ConfigParser(interpolation=None)
    with Path(ini).open(encoding='utf-8-sig') as source:
        parser.read_file(source)
    try:
        pin = ip_cameras.normalize_tls_sha256(parser['camera:' + name].get('tls_sha256', ''))
    except ValueError as error:
        raise SystemExit(str(error)) from None
    if pin:
        row['tls_sha256'] = pin
    return name, row


def pin_source(pin, row):
    """Where the session pin comes from: ``--pin`` wins over the ini ``tls_sha256``."""
    return '--pin' if pin else 'ini:tls_sha256' if row.get('tls_sha256') else None


def session_run(row, port, pin, schedule, *, sleep=time.sleep, monotonic=time.monotonic, log=None, events=None,
                close='reset', **options):
    """``pin`` None: SessionTls takes the row's ``tls_sha256``."""
    log = [] if log is None else log
    events = [] if events is None else events
    item = SESSIONS[close](row, port=port, pin_sha256=pin, wrap=lambda sock: Guarded(sock, log), **options)
    result = {'login': None, 'checks': [], 'logout': None, 'pin_source': pin_source(pin, row), 'close': close}
    started = time.monotonic()
    try:
        item.login()
    except native.NativeError as error:
        result['login'] = {'error': type(error).__name__}; result['login_seconds'] = round(time.monotonic() - started, 2)
        return result
    result['login_seconds'] = round(time.monotonic() - started, 2)
    start = monotonic(); item.deadline = float('inf'); result['login'] = {'ok': True}
    try:
        for checkpoint in schedule:
            remaining = start + checkpoint - monotonic()
            if remaining > 0:
                sleep(remaining)
            check = {'at_seconds': checkpoint}
            mark, sent_before, started = len(events), len(log), time.monotonic()
            try:
                with item.wire() as wire:
                    wire.send(item.command(TIME_GET)); word, status, fourth, body = wire.frame()
                check['get'] = {'status': status, 'reply_word': word, 'fourth_word': fourth, 'body_len': len(body),
                                'ok': status == 1 and len(body) == 24}
            except native.NativeError as error:
                check['get'] = {'error': type(error).__name__}
            check['seconds'] = round(time.monotonic() - started, 2)
            check['connects'] = [ok for kind, ok, _ in events[mark:] if kind == 'connect']
            check['sent'] = [hex(c) for kind, c in log[sent_before:] if kind == 'sent']
            check['relogins'] = item.relogins
            result['checks'].append(check)
    finally:
        try:
            item.close(); result['logout'] = {'sent': True}
        except native.NativeError as error:
            result['logout'] = {'error': type(error).__name__}
    return result


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument('--ini', required=True); parser.add_argument('--camera', required=True)
    parser.add_argument('--output', required=True, help='JSON result file outside the repository')
    parser.add_argument('--port', type=int, default=tls.DEFAULT_TLS_PORT)
    parser.add_argument('--pin', help='certificate SHA-256 read from a previous probe; enables the session step '
                                      '(default: the camera tls_sha256 in the ini, if any)')
    parser.add_argument('--schedule', default='10,60', help='GET checkpoints in seconds after login')
    parser.add_argument('--close', choices=sorted(SESSIONS), default='reset',
                        help='how TLS connections (probe and session) are closed: reset (module as is, as the SDK), '
                             'fin (shutdown + FIN, the module before 422dbf4), notify (close_notify then FIN)')
    parser.add_argument('--settle', type=float, default=0.0, help='seconds between probe and session login (0-120)')
    parser.add_argument('--owner-go-ahead', action='store_true', help='the owner allowed this read-only run on this camera')
    args = parser.parse_args(argv)
    if not args.owner_go_ahead:
        raise SystemExit('Physical check: needs the owner go-ahead flag.')
    output = Path(args.output).resolve()
    if output == ROOT or ROOT in output.parents:
        raise SystemExit('Write the result outside the repository.')
    schedule = sorted({int(v) for v in args.schedule.split(',') if v.strip()})
    if not 1 <= args.port <= 65535 or not schedule or schedule[0] < 0 or schedule[-1] > 600 or not 0 <= args.settle <= 120:
        raise SystemExit('Invalid port or schedule.')
    name, row = load_camera(args.ini, args.camera)
    log, events = [], []
    with destination(row['host'], args.port, events=events):
        data = {'camera_family': prc.family_of(row.get('model')), 'date': time.strftime('%Y-%m-%d'),
                'probe': probe(row['host'], args.port, close=args.close), 'pin_source': pin_source(args.pin, row),
                'settle_seconds': args.settle}
        print('probe', {k: v for k, v in data['probe'].items() if k != 'certificate_sha256'},
              'pin_source', data['pin_source'], flush=True)
        if data['pin_source'] and data['probe'].get('tls_accepted'):
            time.sleep(args.settle)
            data['session'] = session_run(row, args.port, args.pin, schedule, log=log, events=events, close=args.close)
            print('session', data['session'], flush=True)
    data['sent_commands'] = sorted({hex(c) for kind, c in log if kind == 'sent'})
    data['refused'] = [hex(c) for kind, c in log if kind == 'refused']
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(data, indent=1, sort_keys=True) + '\n', encoding='utf-8')
    print('written', output, '(camera', name, 'not stored; fingerprint in the file only)')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
