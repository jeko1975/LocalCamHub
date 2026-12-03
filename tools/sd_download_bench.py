# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""microSD download: the SDK path and the native path on the same loopback stream.

NOT part of the runtime package and never imported by it. Loopback bench only: a fake
device of tools/sdk_oracle.py on 127.0.0.1 serves one scripted media stream per case; no
camera is contacted and every byte is synthetic.

Both sides run the PRODUCTION download code unchanged:

* SDK: ``sd_recordings_sdk.download_raw`` (GetFileByTime_V40, PlayBackControl_V40 start and
  heartbeat 25 every 2 s, GetDownloadPos until 100, StopGetFile). Only ``session`` (the
  login port: the bench device is not on 8000) and ``_skew`` (camera clock) are replaced,
  and ``SDK_DIRECTORY`` points at the SDK copy given with --sdk-dir.
* Native: ``native_recordings.download_raw`` with its default SessionV2 session (OPEN
  0x30102, START 0x30103, keepalive 0x30109 every 2 s, blocks 19 / 20 / 21). Only the TCP
  connect of the synthetic host is redirected to the bench device, and ``skew`` is zero.

    python tools/sd_download_bench.py capture --sdk-dir <folder with HCNetSDK.dll> [--only a,b]

The event carries native_end = end + 3 s (as the native search reports it), so the OPEN
window each side requests is recorded too ('open_window').

Writes test_sd_download_bench_fixtures.json: per case and side the outcome, the exception,
the SDK error (GetLastError after the failure) or the native diagnostic, the bytes written,
whether they equal the stream sent, the GetDownloadPos trace (SDK) and the keepalive
times. Each case runs in its own child process.
"""
from __future__ import annotations
import argparse
from contextlib import contextmanager
import ctypes as C
from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
for _path in (ROOT, ROOT / 'tools'):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))
import sdk_oracle as oracle  # noqa: E402

FIXTURE = ROOT / 'tests' / 'fixtures' / 'test_sd_download_bench_fixtures.json'
SYNTHETIC_HOST = '192.0.2.88'
OPEN, START, KEEPALIVE = 0x30102, 0x30103, 0x30109
SYSTEM = b'IMKH' + bytes(range(1, 37))
BLOCK = 2048
MEDIA = bytes((k * 13 + 7) & 255 for k in range(BLOCK * 8))
CLOSE = object()
START_TIME = datetime(2026, 11, 20, 10, 0, 0, tzinfo=timezone.utc)
_CONNECT = socket.create_connection


def header(announced=None, seconds=10, frames=250):
    announced = len(SYSTEM) + len(MEDIA) if announced is None else announced
    return oracle.block(19, struct.pack('!4I', announced, seconds, frames, len(SYSTEM)) + SYSTEM)


def data(first, last):
    return [oracle.block(20, MEDIA[k * BLOCK:(k + 1) * BLOCK]) for k in range(first, last)]


END = oracle.block(21)
SECOND_HEADER = oracle.block(19, struct.pack('!4I', 123456, 3, 35, len(SYSTEM)) + SYSTEM)
assert len(SECOND_HEADER) == 64
STATUS_FRAME = struct.pack('!4I', 16, 1, 1, 0)


def cases():
    """label -> (script, description). A script is a list of bytes (sent), floats (pause,
    seconds) and CLOSE (the device closes the connection)."""
    n = len(MEDIA) // BLOCK
    return {
        'complete': ([header()] + data(0, n) + [END], 'whole stream, end block'),
        'pause_5s': ([header()] + data(0, 3) + [5.0] + data(3, n) + [END], '5 s pause mid stream'),
        'pause_20s': ([header()] + data(0, 3) + [20.0] + data(3, n) + [END], '20 s pause mid stream'),
        'slow_blocks': ([header()] + [x for b in data(0, n) for x in (b, 1.5)] + [END], 'one block every 1.5 s'),
        'no_end_close': ([header()] + data(0, n) + [CLOSE], 'all data, no end block, device closes'),
        'no_end_silent': ([header()] + data(0, n) + [120.0], 'all data, no end block, connection left open'),
        'close_mid': ([header()] + data(0, 3) + [CLOSE], 'device closes after 3 of 8 blocks'),
        'announced_double': ([header(2 * (len(SYSTEM) + len(MEDIA)))] + data(0, n) + [END], 'announced size twice the real one'),
        'announced_half': ([header((len(SYSTEM) + len(MEDIA)) // 2)] + data(0, n) + [END], 'announced size half the real one'),
        'announced_zero': ([header(0)] + data(0, n) + [END], 'announced size 0'),
        'sd_file_short': ([header()] + data(0, 2) + [END], 'end block after 2 of 8 blocks (file ends before the request)'),
        'tiny_clip': ([header(len(SYSTEM) + 500), oracle.block(20, MEDIA[:500]), END], '500 data bytes then the end block'),
        'status_frame_mid': ([header()] + data(0, 3) + [STATUS_FRAME] + data(3, n) + [END], '16-byte status frame inside the stream'),
        'end_with_payload': ([header()] + data(0, n) + [oracle.block(21, b'\0\0\0\1')], 'end block carrying 4 bytes'),
        'header_only': ([header(), END], 'header then the end block'),
        # Production failure (H8c, 2026-11-29): every announced byte received, then a 64-byte
        # kind-19 block (8-byte block header + 16-byte prefix + 40-byte IMKH: a second header)
        # instead of the end block. Synthetic second header with another announced size.
        'second_header_then_silent': ([header()] + data(0, n) + [SECOND_HEADER, 120.0], 'all data, a second 64-byte header, then nothing'),
        'second_header_then_end': ([header()] + data(0, n) + [SECOND_HEADER, END], 'all data, a second 64-byte header, then the end block'),
        'second_header_then_close': ([header()] + data(0, n) + [SECOND_HEADER, CLOSE], 'all data, a second 64-byte header, then close'),
        'second_header_then_data': ([header()] + data(0, n) + [SECOND_HEADER] + data(0, 2) + [END],
                                    'all data, a second header, two more data blocks, end block'),
        'second_header_mid': ([header()] + data(0, 3) + [SECOND_HEADER] + data(3, n) + [END], 'a second 64-byte header after 3 of 8 blocks'),
    }


class ScriptDevice(oracle.FakeDevice):
    """FakeDevice whose START reply is a script; requests are timestamped."""
    def __init__(self, script):
        super().__init__(); self.script = script; self.t0 = None
        self.handlers.update({OPEN: lambda p, d: oracle.frame(0x29000000, 1), KEEPALIVE: lambda p, d: b''})

    def _serve(self, conn):
        state = {'login_step': 0}
        conn.settimeout(200)
        try:
            while True:
                head = oracle.exact(conn, 16)
                if head is None:
                    return
                size = struct.unpack_from('!I', head)[0]
                if not 16 <= size <= 1 << 24:
                    return
                packet = head + (oracle.exact(conn, size - 16) or b'')
                command = struct.unpack_from('!I', packet, 12)[0]
                with self.lock:
                    self.requests.append((time.monotonic(), command, packet))
                if command == oracle.LOGIN:
                    conn.sendall(self.login.reply(state['login_step'], packet)); state['login_step'] += 1; continue
                if command == START:
                    self.t0 = time.monotonic()
                    threading.Thread(target=self._play, args=(conn,), daemon=True).start(); continue
                handler = self.handlers.get(command)
                reply = handler(packet, self) if handler else self.default
                if reply is None:
                    return
                if reply:
                    conn.sendall(reply)
        except OSError:
            return

    def _play(self, conn):
        try:
            for item in self.script:
                if item is CLOSE:
                    conn.shutdown(socket.SHUT_RDWR); conn.close(); return
                if isinstance(item, float):
                    time.sleep(item)
                else:
                    conn.sendall(item)
        except OSError:
            pass

    def keepalives(self):
        with self.lock:
            return [round(t - self.t0, 2) for t, n, _ in self.requests if n == KEEPALIVE and self.t0 is not None]


NATIVE_TAIL = 3  # seconds of SD file after the event end, as the search reports (native_end)


def event_row():
    end = START_TIME + timedelta(seconds=10)
    return {'start': START_TIME.isoformat().replace('+00:00', 'Z'), 'end': end.isoformat().replace('+00:00', 'Z'),
            'native_end': (end + timedelta(seconds=NATIVE_TAIL)).isoformat().replace('+00:00', 'Z'),
            'channel': 1, 'native_size': len(SYSTEM) + len(MEDIA)}


def open_window(device):
    """(start, end) of the OPEN 0x30102 the side sent: two six-word times, as sent (camera local)."""
    opens = [p for _t, n, p in device.requests if n == OPEN]
    if not opens:
        return None
    tail = opens[0][32:]
    return [list(struct.unpack_from('!6I', tail, 4)), list(struct.unpack_from('!6I', tail, 28))]


def expected_bytes():
    return SYSTEM + MEDIA


def describe_file(path, expected):
    if not os.path.exists(path):
        return {'exists': False}
    content = open(path, 'rb').read()
    return {'exists': True, 'size': len(content), 'sha256': hashlib.sha256(content).hexdigest(), 'equals_stream': content == expected,
            'is_prefix_of_stream': expected.startswith(content)}


def run_native(script, expected):
    """Production native_recordings.download_raw against the bench device (no SDK)."""
    from localcamhub_app.cameras.hikvision import camera_native as native
    from localcamhub_app.cameras import native_recordings
    device = ScriptDevice(script)

    def connect(address, timeout=None, *args, **kwargs):
        if tuple(address) != (SYNTHETIC_HOST, 8000):
            raise AssertionError('Only the synthetic host is redirected to the bench.')
        return _CONNECT((oracle.LOOPBACK, device.port), timeout)
    folder = tempfile.mkdtemp(prefix='sdnative-'); target = os.path.join(folder, 'clip.native.part')
    row = {'host': SYNTHETIC_HOST, 'username': 'synthetic', 'password': 'synthetic-only'}
    result = {}; started = time.monotonic()
    try:
        with mock.patch.object(native.socket, 'create_connection', connect), \
                mock.patch.object(native_recordings, 'skew', lambda d: timedelta(0)):
            try:
                written = native_recordings.download_raw(row, event_row(), Path(target), 64 * 1024 ** 2)
                result.update(outcome='ok', returned=written)
            except Exception as error:  # the outcome is the measurement
                result.update(outcome='error', error_type=type(error).__name__, message=str(error))
                diag = getattr(error, 'download_diagnostic', None) or getattr(error, 'failure_metadata', None)
                if diag is None and getattr(error, '__cause__', None) is not None:
                    diag = getattr(error.__cause__, 'download_diagnostic', None)
                if diag:
                    result['diagnostic'] = {k: v for k, v in dict(diag).items() if k != 'seconds_since_login'}
        result['seconds'] = round(time.monotonic() - started, 1)
        result['file'] = describe_file(target, expected)
        result['keepalives'] = device.keepalives()
        result['commands'] = sorted({hex(n) for _, n, _ in device.requests})
        result['open_window'] = open_window(device)
    finally:
        device.close()
        if os.path.exists(target):
            os.remove(target)
        os.rmdir(folder)
    return result


class _PositionLog:
    """Proxy of the SDK library recording GetDownloadPos values (download_raw unchanged)."""
    def __init__(self, lib):
        self._lib = lib; self.positions = []; self.heartbeats = []

    def __getattr__(self, name):
        attribute = getattr(self._lib, name)
        if name == 'NET_DVR_GetDownloadPos':
            def position(handle):
                value = attribute(handle); self.positions.append(value); return value
            return position
        if name == 'NET_DVR_PlayBackControl_V40':
            def control(handle, code, *rest):
                value = attribute(handle, code, *rest)
                if code == 25:
                    self.heartbeats.append(value)
                return value
            return control
        return attribute


def run_sdk(sdk_dir, script, expected):
    from localcamhub_app.cameras import sd_recordings_sdk as sdk
    device = ScriptDevice(script)
    sdk.SDK_DIRECTORY = Path(sdk_dir)
    lib = sdk.library(); proxy = _PositionLog(lib)

    @contextmanager
    def bench_session(row):
        login = sdk.Login(); login.address = oracle.LOOPBACK.encode('ascii'); login.port = device.port
        login.username = b'synthetic'; login.password = b'synthetic-only'; login.utc = 0
        info = C.create_string_buffer(1024); uid = lib.NET_DVR_Login_V40(C.byref(login), info)
        if uid < 0:
            raise oracle.LoginUnavailable('Bench login refused by the original SDK (error %d).' % lib.NET_DVR_GetLastError())
        try:
            yield proxy, uid, 1, 1
        finally:
            lib.NET_DVR_Logout(uid)
    folder = tempfile.mkdtemp(prefix='sdsdk-'); raw = os.path.join(folder, 'clip.sdk.part')
    result = {}; started = time.monotonic()
    try:
        with mock.patch.object(sdk, 'session', bench_session), mock.patch.object(sdk, '_skew', lambda lib, uid: timedelta(0)):
            try:
                written = sdk.download_raw({'host': SYNTHETIC_HOST}, event_row(), raw, 64 * 1024 ** 2)
                result.update(outcome='ok', returned=written)
            except oracle.LoginUnavailable:
                raise
            except Exception as error:
                result.update(outcome='error', error_type=type(error).__name__, message=str(error), sdk_error=int(lib.NET_DVR_GetLastError()))
        result['seconds'] = round(time.monotonic() - started, 1)
        result['file'] = describe_file(raw, expected)
        positions = proxy.positions
        result['positions'] = {'count': len(positions), 'first': positions[:3], 'last': positions[-3:],
                               'distinct': sorted(set(positions))[:20]}
        result['heartbeat_results'] = sorted(set(proxy.heartbeats))
        result['keepalives'] = device.keepalives()
        result['commands'] = sorted({hex(n) for _, n, _ in device.requests})
        result['open_window'] = open_window(device)
    finally:
        device.close()
        if os.path.exists(raw):
            os.remove(raw)
        os.rmdir(folder)
    return result


def one(args):
    script, description = cases()[args.case]
    try:
        out = {'description': description, 'sdk': run_sdk(args.sdk_dir, script, expected_bytes()), 'native': run_native(script, expected_bytes())}
    except oracle.LoginUnavailable as error:
        out = {'login_unavailable': str(error)}
    sys.stdout.write('\nRESULT ' + json.dumps(out) + '\n'); sys.stdout.flush()
    os._exit(0)


def capture(args):
    names = args.only.split(',') if args.only else list(cases())
    path = Path(args.out)
    data = json.loads(path.read_text(encoding='utf-8')) if args.only and path.is_file() else {}
    rows = dict(data.get('cases', {}))
    for name in names:
        command = [sys.executable, str(Path(__file__).resolve()), 'one', '--sdk-dir', args.sdk_dir, '--case', name]
        try:
            done = subprocess.run(command, capture_output=True, text=True, timeout=900)
        except subprocess.TimeoutExpired:
            print('case %s timed out: fixture unchanged' % name); return 1
        marker = [line for line in done.stdout.splitlines() if line.startswith('RESULT ')]
        if not marker:
            print('case %s crashed (exit %s): fixture unchanged' % (name, done.returncode)); print(done.stderr[-2000:]); return 1
        result = json.loads(marker[-1][7:])
        if 'login_unavailable' in result:
            print('NOT CAPTURED:', result['login_unavailable']); return 2
        rows[name] = result
        s, n = result['sdk'], result['native']
        print('%-18s SDK %-5s %6s bytes | native %-5s %6s bytes' % (name, s['outcome'], s['file'].get('size'), n['outcome'], n['file'].get('size')), flush=True)
    out = {'loopback_peer_only': True, 'synthetic_only': True, 'no_camera_contacted': True, 'reference_sdk': 'HCNetSDK V6.1.9.4',
           'captured': time.strftime('%Y-%m-%d'), 'stream_bytes': len(expected_bytes()),
           'stream_sha256': hashlib.sha256(expected_bytes()).hexdigest(), 'cases': rows}
    temporary = path.with_name(path.name + '.partial')
    temporary.write_text(json.dumps(out, indent=1, sort_keys=True) + '\n', encoding='utf-8', newline='\n')
    os.replace(temporary, path); print('Written', path.name)
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split('\n')[0])
    sub = parser.add_subparsers(dest='mode', required=True)
    run = sub.add_parser('capture'); run.add_argument('--sdk-dir', required=True); run.add_argument('--out', default=str(FIXTURE))
    run.add_argument('--only')
    run = sub.add_parser('one'); run.add_argument('--sdk-dir', required=True); run.add_argument('--case', required=True, choices=sorted(cases()))
    args = parser.parse_args(argv)
    return {'capture': capture, 'one': one}[args.mode](args)


if __name__ == '__main__':
    raise SystemExit(main())
