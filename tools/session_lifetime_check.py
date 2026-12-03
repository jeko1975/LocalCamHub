# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Owner-run physical READ-ONLY check: how long a native session stays valid on one camera.

NOT part of the package, never imported by production code and never run by the test
suite against a camera. Procedure and interpretation: docs/integration/session-lifetime.md.

    python tools/session_lifetime_check.py --ini <ip_cameras.ini> --camera <name>
        --output <file OUTSIDE the repository> --owner-go-ahead
        [--variants native,native-timed,v2-strict,v2] [--schedule 10,30,60,300] [--alive-before-get]

For every variant: one login, then idle (nothing sent) until each checkpoint, one GET of
the device time (0x20500, NET_DVR_GET_TIMECFG) at each checkpoint, optionally preceded by
one TestDVRAlive (0x10200), then logout (0x10100). Variants:

* ``native``    the October ``...0001`` session with the auth word frozen at login
                (camera_native.Session with ``timed_auth=False``): the baseline that
                answered 151 at 10/30/60/300 s on C6N and C90 (2026-11-27);
* ``native-keepsock`` / ``native-onesock``: the same frozen ``...0001`` session with the
                login TCP connection kept open until logout (pyEzvizApi PR #304), with
                later commands on new connections / on the login connection (C6N/C90:
                151 identical / no reply: holding the connection does not help);
* ``native-timed`` camera_native.Session as it is now: ``...0001`` login, auth word
                = session id + whole tick seconds since login (pyEzvizApi "addend =
                session id + delta"). Expected: status 1 with a 24-byte body everywhere;
* ``v2-strict`` camera_native_session_v2.SessionV2 without re-login: does the SDK's
                ``...0101`` form with the timed auth word alone keep the session valid?
* ``v2``        SessionV2 with the SDK's re-login on 151/30/34 (re-logins are counted);
* ``v2-sdk``    as ``v2`` plus the SDK's background TestDVRAlive 120 s after login and
                every 120 s (camera_native_keepalive): the SDK's whole behaviour.

Read-only by construction:

* this process can open TCP connections only to the ini camera's address, port 8000;
* every packet sent must be one whole request whose command word is in ``ALLOWED``
  (login, logout, TestDVRAlive, GET time); anything else is refused before any byte
  leaves, and ``ALLOWED`` is checked at import against the repository's known
  SET/control words (tools/physical_read_check.DENIED);
* no retry beyond what the variant itself does; credentials, address and reply bodies
  are never printed or written. The output holds statuses, sizes, timings, re-login
  counts and the reply header words only.
"""
from __future__ import annotations
import argparse
from contextlib import contextmanager
import json
from pathlib import Path
import socket
import struct
import sys
import time

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / 'tools'))
from localcamhub_app.cameras.hikvision import camera_native as native  # noqa: E402
from localcamhub_app.cameras.hikvision import camera_native_keepalive as keepalive  # noqa: E402
from localcamhub_app.cameras.hikvision import camera_native_session_v2 as v2  # noqa: E402
import physical_read_check as prc  # noqa: E402

LOGIN, LOGOUT, ALIVE, TIME_GET = 0x10000, 0x10100, 0x10200, 0x20500
ALLOWED = frozenset({LOGIN, LOGOUT, ALIVE, TIME_GET})
VARIANTS = ('native', 'native-keepsock', 'native-onesock', 'native-timed', 'v2-strict', 'v2', 'v2-sdk')
DEFAULT_SCHEDULE = (10, 30, 60, 300)
if ALLOWED & prc.DENIED:
    raise SystemExit('Read-only allowlist overlaps a known write/control word: refusing to run.')
_CONNECT = socket.create_connection


class Refused(native.NativeError):
    """A connection or packet outside the read-only allowlist was refused before sending."""


class _Guarded:
    def __init__(self, real, log):
        self._real, self._log = real, log

    def sendall(self, data, *args):
        data = bytes(data)
        if len(data) < 16 or struct.unpack_from('!I', data)[0] != len(data):
            raise Refused('Packet shape refused by the read-only guard.')
        command = struct.unpack_from('!I', data, 12)[0]
        if command not in ALLOWED:
            self._log.append(('refused', command))
            raise Refused('Command 0x%x refused by the read-only guard.' % command)
        self._log.append(('sent', command))
        return self._real.sendall(data, *args)

    def send(self, data, *args):
        self.sendall(data)
        return len(data)

    def __getattr__(self, name):
        return getattr(self._real, name)


@contextmanager
def guard(host, log, connect=None):
    """Only (host, 8000) and only ALLOWED command words, for the whole process."""
    real_connect = connect or _CONNECT

    def guarded(address, *args, **kwargs):
        if tuple(address) != (host, 8000):
            raise Refused('Destination refused by the read-only guard.')
        return _Guarded(real_connect(address, *args, **kwargs), log)
    original = socket.create_connection
    socket.create_connection = guarded
    try:
        yield
    finally:
        socket.create_connection = original


class _Frozen(native.Session):
    """The October native session: auth word frozen at login (baseline only)."""
    timed_auth = False


class _KeepLoginSocket(_Frozen):
    """Native ``...0001`` session that keeps the TCP connection of the login open until
    close() (pyEzvizApi PR #304: "Newer cameras invalidate the session when that socket
    closes"). ``same_socket=False``: later commands use new connections as usual;
    ``same_socket=True``: every command goes over the login connection."""
    def __init__(self, row, *, same_socket, **kwargs):
        super().__init__(row, **kwargs); self.same_socket = same_socket; self.login_wire = None

    @contextmanager
    def wire(self, idle=8):
        if self.login_wire is None:
            transport = native.Wire(self.host, self.deadline, self.stop, idle)
            self.login_wire = transport
            yield transport  # not closed: kept open for the whole session
            return
        if self.same_socket:
            self.login_wire.deadline = max(self.login_wire.deadline, self.deadline)
            self.login_wire.last = time.monotonic(); self.login_wire.idle = max(self.login_wire.idle, idle)
            yield self.login_wire
            return
        transport = native.Wire(self.host, self.deadline, self.stop, idle)
        try:
            yield transport
        finally:
            transport.close()

    def close(self):
        try:
            super().close()
        finally:
            if self.login_wire is not None:
                self.login_wire.close(); self.login_wire = None


def make_session(row, variant, **options):
    if variant == 'native':
        return _Frozen(row)
    if variant == 'native-timed':
        return native.Session(row)
    if variant in ('native-keepsock', 'native-onesock'):
        return _KeepLoginSocket(row, same_socket=variant == 'native-onesock')
    if variant in ('v2-strict', 'v2', 'v2-sdk'):
        return v2.SessionV2(row, relogin=variant != 'v2-strict', **options)
    raise SystemExit('Unknown variant: %s' % variant)


def _outcome(error):
    return {'error': type(error).__name__}


def run_variant(row, variant, schedule, *, alive_before_get=False, sleep=time.sleep, monotonic=time.monotonic,
                keepalive_interval=keepalive.INTERVAL_SECONDS, **options):
    """One login, idle until each checkpoint, one GET (optionally after one alive), logout."""
    session = make_session(row, variant, **options); beats = None
    result = {'variant': variant, 'login': None, 'checks': [], 'logout': None}
    try:
        session.login()
    except native.NativeError as error:
        result['login'] = _outcome(error); return result
    start = monotonic(); session.deadline = float('inf'); result['login'] = {'ok': True}
    if variant == 'v2-sdk':
        beats = keepalive.Keepalive(session, keepalive_interval, start=start, monotonic=monotonic).start()
    try:
        for checkpoint in schedule:
            remaining = start + checkpoint - monotonic()
            if remaining > 0:
                sleep(remaining)
            check = {'at_seconds': checkpoint, 'elapsed_seconds': round(monotonic() - start, 1)}
            try:
                if alive_before_get:
                    with session.wire() as wire:
                        wire.send(session.command(ALIVE)); word, status, fourth, body = wire.frame()
                    check['alive'] = {'status': status, 'reply_word': word, 'body_len': len(body)}
                with session.wire() as wire:
                    wire.send(session.command(TIME_GET)); word, status, fourth, body = wire.frame()
                check['get'] = {'status': status, 'reply_word': word, 'fourth_word': fourth, 'body_len': len(body),
                                'ok': status == 1 and len(body) == 24}
            except native.NativeError as error:
                check['get'] = _outcome(error)
            check['relogins'] = getattr(session, 'relogins', 0)
            if variant.startswith('native'):
                check['auth_elapsed_seconds'] = session.elapsed() if session.timed_auth else 0
            result['checks'].append(check)
    finally:
        if beats is not None:
            beats.stop(); result['keepalive'] = {'beats': beats.beats, 'results': [str(r) for r in beats.results]}
        try:
            session.close(); result['logout'] = {'sent': True, 'status': getattr(session, 'logout_status', None)}
        except native.NativeError as error:
            result['logout'] = _outcome(error)
    return result


def summary(result):
    checks = ['%ss:%s' % (c['at_seconds'], c['get'].get('status', c['get'].get('error'))) for c in result['checks']]
    return '%-9s login=%s %s relogins=%s' % (result['variant'], 'ok' if (result['login'] or {}).get('ok') else result['login'],
                                              ' '.join(checks), result['checks'][-1]['relogins'] if result['checks'] else 0)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument('--ini', required=True); parser.add_argument('--camera', required=True)
    parser.add_argument('--output', required=True, help='JSON result file outside the repository')
    parser.add_argument('--variants', default=','.join(VARIANTS))
    parser.add_argument('--schedule', default=','.join(map(str, DEFAULT_SCHEDULE)), help='checkpoints in seconds after login')
    parser.add_argument('--alive-before-get', action='store_true', help='one TestDVRAlive before each GET')
    parser.add_argument('--pause', type=float, default=5.0, help='seconds between variants')
    parser.add_argument('--owner-go-ahead', action='store_true', help='the owner allowed this read-only run on this camera')
    args = parser.parse_args(argv)
    if not args.owner_go_ahead:
        raise SystemExit('Physical check: needs the owner go-ahead flag.')
    output = Path(args.output).resolve()
    if output == ROOT or ROOT in output.parents:
        raise SystemExit('Write the result outside the repository.')
    variants = [v.strip() for v in args.variants.split(',') if v.strip()]
    schedule = sorted({int(v) for v in args.schedule.split(',') if v.strip()})
    if not variants or any(v not in VARIANTS for v in variants) or not schedule or schedule[0] < 0 or schedule[-1] > 3600:
        raise SystemExit('Invalid variants or schedule.')
    name, row = prc.load_row(args.ini, args.camera)
    log = []; results = []
    with guard(row['host'], log):
        for index, variant in enumerate(variants):
            if index:
                time.sleep(args.pause)
            results.append(run_variant(row, variant, schedule, alive_before_get=args.alive_before_get))
            print(summary(results[-1]), flush=True)
    data = {'camera_family': prc.family_of(row.get('model')), 'date': time.strftime('%Y-%m-%d'), 'schedule': schedule,
            'alive_before_get': args.alive_before_get, 'results': results,
            'sent_commands': sorted({hex(c) for kind, c in log if kind == 'sent'}), 'refused': [hex(c) for kind, c in log if kind == 'refused']}
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(data, indent=1, sort_keys=True) + '\n', encoding='utf-8')
    print('written', output, '(camera', name, 'not stored)')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
