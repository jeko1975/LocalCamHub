# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Owner-run original-SDK capture for the remaining maintenance/config/runtime FUNCTIONS.

NOT part of the runtime package and never imported by it. Uses tools/sdk_oracle.py:
the SDK logs in to a fake device on 127.0.0.1 (synthetic login) and every request is
answered with synthetic data. No camera or other host is ever contacted.

    python tools/fn_maintenance_sdk_capture.py capture --sdk-dir <folder with HCNetSDK.dll> [--only a,b]
    python tools/fn_maintenance_sdk_capture.py generate   # writes camera_native_fn_layouts.py
    python tools/fn_maintenance_sdk_capture.py compare

``capture`` runs every case below in its own child process (an SDK crash costs only that
case, recorded as ``SDK_process_crash``) and writes test_fn_maintenance_sdk_fixtures.json:
the synthetic inputs, every request (command, family, size, header bytes 30:32, tail), the
SDK results and error codes, and what the SDK wrote into its output structures (hex when
small, else sha256). Methods: argument scans until the SDK stops answering error 17,
one-byte perturbation, reply-size scans (error 6 below / 43 above the accepted size), index
patterns to learn where each reply byte lands (tools/maintenance_sdk_capture.infer), and
random synthetic bodies to check the learned map. Header bytes 8:12 (auth word) and 24:30
(client MAC) are bench-specific and never compared. Black-box only: no DLL code or data is
read; structure layouts follow the public documentation.

``compare`` replays the fixture against the native modules (the same checks as
test_native_fn_maintenance.py).

Destructive functions (upgrade, config upload, format, activation) are exercised ONLY here,
against the loopback fake peer; the native modules keep them behind ``_allow_destructive``.
"""
from __future__ import annotations
import argparse
import ctypes as C
import hashlib
import json
import os
from pathlib import Path
import random
import socket
import struct
import subprocess
import sys
import tempfile
import time

ROOT = Path(__file__).resolve().parents[1]
for _path in (ROOT, ROOT / 'tools'):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))
import sdk_oracle as oracle  # noqa: E402

FIXTURE = ROOT / 'tests' / 'fixtures' / 'test_fn_maintenance_sdk_fixtures.json'
I32, U32, U16, VP = oracle.I32, oracle.U32, oracle.U16, C.c_void_p
ACK = struct.pack('!4I', 16, 1, 1, 0)
OTHER = frozenset((oracle.LOGIN, oracle.LOGOUT))
HEX_LIMIT = 4096


def buf(size=65536, data=b'', fill=b'\0'):
    out = C.create_string_buffer(size)
    if fill != b'\0':
        C.memset(out, fill[0], size)
    if data:
        C.memmove(out, data, len(data))
    return out


def sha(data):
    return hashlib.sha256(bytes(data)).hexdigest()


def blob(data):
    data = bytes(data)
    return data.hex() if len(data) <= HEX_LIMIT else {'len': len(data), 'sha256': sha(data)}


def marker(size, seed=1):
    return bytes(((index * 7 + seed) & 0xFF) or 0x5A for index in range(size))


class Raw:
    """Handler result: send ``reply`` chunks, then record the raw bytes the SDK streams."""
    def __init__(self, reply, idle=1.0, after=None, limit=1 << 22, before=0):
        self.reply, self.idle, self.after, self.limit, self.before = reply, idle, after, limit, before


class Dialog:
    """Handler result: ``script(conn)`` drives the rest of the connection (device-initiated
    flows: the fake device asks for data, reads what the SDK streams, answers again)."""
    def __init__(self, script, timeout=2.0, linger=1.0):
        self.script, self.timeout, self.linger = script, timeout, linger


def recv_some(conn, idle=.6, limit=1 << 22):
    """Bytes the SDK sends until ``idle`` seconds pass without data."""
    data = bytearray(); conn.settimeout(idle)
    try:
        while len(data) < limit:
            chunk = conn.recv(65536)
            if not chunk:
                break
            data.extend(chunk)
    except OSError:
        pass
    return bytes(data)


class RawDevice(oracle.FakeDevice):
    """FakeDevice that can also record raw streams (config upload, firmware, files)."""
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs); self.raw = []

    @staticmethod
    def _send(conn, chunks):
        for chunk in (chunks if isinstance(chunks, list) else [chunks]):
            if chunk is None:
                return False
            if isinstance(chunk, (int, float)):
                time.sleep(chunk)
            elif chunk:
                conn.sendall(chunk)
        return True

    def _serve(self, conn):
        step = 0
        conn.settimeout(15)
        try:
            while True:
                head = oracle.exact(conn, 16)
                if head is None:
                    return
                size = struct.unpack_from('!I', head)[0]
                if not 16 <= size <= 16 * 1024 ** 2:
                    return
                packet = head + (oracle.exact(conn, size - 16) or b'')
                command = struct.unpack_from('!I', packet, 12)[0]
                with self.lock:
                    self.requests.append((time.monotonic(), command, packet))
                if command == oracle.LOGIN:
                    conn.sendall(self.login.reply(step, packet)); step += 1; continue
                handler = self.handlers.get(command)
                reply = handler(packet, self) if handler else self.default
                if reply is None:
                    return
                if isinstance(reply, Dialog):
                    conn.settimeout(reply.timeout)
                    try:
                        result = reply.script(conn)
                    except OSError as error:
                        result = {'error': str(error)}
                    with self.lock:
                        self.raw.append(('dialog', result))
                    time.sleep(reply.linger)
                    return
                if isinstance(reply, Raw):
                    early = bytearray()
                    if reply.before:
                        conn.settimeout(reply.before)
                        try:
                            while True:
                                chunk = conn.recv(65536)
                                if not chunk:
                                    break
                                early.extend(chunk)
                        except OSError:
                            pass
                        with self.lock:
                            self.raw.append(('before_reply', bytes(early)))
                    if not self._send(conn, reply.reply):
                        return
                    data = bytearray(); conn.settimeout(reply.idle)
                    try:
                        while len(data) < reply.limit:
                            chunk = conn.recv(65536)
                            if not chunk:
                                break
                            data.extend(chunk)
                    except OSError:
                        pass
                    with self.lock:
                        self.raw.append((command, bytes(data)))
                    if reply.after:
                        try:
                            self._send(conn, reply.after)
                        except OSError:
                            pass
                    time.sleep(1.0)
                    return
                if not self._send(conn, reply):
                    return
        except OSError:
            return
        finally:
            try:
                conn.close()
            except OSError:
                pass


def describe(packet):
    size, family, _auth, command = struct.unpack_from('!4I', packet)
    return {'command': command, 'family': family, 'size': size,
            'channel_be16': struct.unpack_from('!H', packet, 30)[0] if len(packet) >= 32 else None,
            'tail': blob(packet[32:])}


class Ctx:
    def __init__(self, sdk, device, uid, workdir):
        self.sdk, self.device, self.uid, self.workdir = sdk, device, uid, Path(workdir)

    def fn(self, name, args, res=I32):
        return self.sdk.fn(name, args, res)

    def requests(self, settle=.05):
        time.sleep(settle)
        return [describe(p) for p in self.device.take() if struct.unpack_from('!I', p, 12)[0] not in OTHER]

    def error(self):
        return self.sdk.last_error()

    def prime(self, value=12):
        """Leave a known last error (12) so that 'unchanged' can be told apart."""
        self.fn('NET_DVR_FindNextLog_V30', [I32, VP])(-1, buf(16))
        return self.error()


# ====================================================================== cases
CASES = {}


def case(function):
    CASES[function.__name__] = function
    return function


T1 = (2026, 5, 4, 10, 0, 0)
T2 = (2026, 5, 4, 11, 30, 15)


def nt(value):
    return buf(64, struct.pack('<6I', *value)) if value is not None else None


def tv50(value, iso=0, ms=0, hours=0, minutes=0):
    return struct.pack('<H5BBHbb', *value, iso, ms, hours, minutes)


def blocks(chunks):
    return lambda packet, device: list(chunks)


@case
def log_requests(x):
    """FindDVRLog/_V30/_V50 argument rules: request tails and local refusals."""
    f30 = x.fn('NET_DVR_FindDVRLog_V30', [I32, I32, U32, U32, VP, VP, I32])
    fold = x.fn('NET_DVR_FindDVRLog', [I32, I32, U32, U32, VP, VP])
    f50 = x.fn('NET_DVR_FindDVRLog_V50', [I32, VP])
    close = x.fn('NET_DVR_FindLogClose_V30', [I32]); close_old = x.fn('NET_DVR_FindLogClose', [I32])
    rows = []

    def run(api, function, closer, args, record):
        x.prime()
        handle = function(*args)
        error = None if handle >= 0 else x.error()
        record.update({'api': api, 'handle_ok': handle >= 0, 'error': error, 'requests': x.requests()})
        if handle >= 0:
            closer(handle)
        rows.append(record)

    times = [T1, T2, (0, 1, 1, 0, 0, 0), (1969, 12, 31, 23, 59, 59), (2024, 2, 29, 0, 0, 0), (2025, 2, 29, 0, 0, 0), (2100, 2, 29, 0, 0, 0),
             (2000, 2, 29, 0, 0, 0), (2026, 4, 31, 0, 0, 0), (2026, 1, 0, 0, 0, 0), (2026, 13, 1, 0, 0, 0), (2026, 5, 4, 24, 0, 0),
             (2026, 5, 4, 10, 60, 0), (2026, 5, 4, 10, 0, 60), (65535, 12, 31, 23, 59, 59), (0xFFFFFFFF, 12, 31, 23, 59, 59), None,
             (2026, 5, 4, 25, 0, 0), (2026, 5, 4, 99, 0, 0), (2026, 5, 4, 24, 59, 59), (2026, 0, 1, 0, 0, 0)]
    for mode in (0, 1, 2, 3, 4, -1):
        for major, minor in ((0, 0), (1, 0), (0, 1), (7, 0x51), (0xFFFF, 0xFFFF), (0x10000, 0xFFFFFFFF)):
            run('v30', f30, close, (x.uid, mode, major, minor, nt(T1), nt(T2), 0),
                {'mode': mode, 'major': major, 'minor': minor, 'start': T1, 'stop': T2, 'only_smart': 0})
    for start in times:
        for stop in (T2, (0xFFFFFFFF, 12, 31, 23, 59, 59)):
            for mode in (1, 2, 3):
                run('v30', f30, close, (x.uid, mode, 5, 6, nt(start), nt(stop), 0),
                    {'mode': mode, 'major': 5, 'minor': 6, 'start': start, 'stop': stop, 'only_smart': 0})
    run('v30', f30, close, (x.uid, 2, 0, 0, nt(T1), nt(T1), 0), {'mode': 2, 'major': 0, 'minor': 0, 'start': T1, 'stop': T1, 'only_smart': 0})
    run('v30', f30, close, (x.uid, 2, 0, 0, nt(T2), nt(T1), 0), {'mode': 2, 'major': 0, 'minor': 0, 'start': T2, 'stop': T1, 'only_smart': 0})
    run('v30', f30, close, (x.uid, 0, 0, 0, None, None, 0), {'mode': 0, 'major': 0, 'minor': 0, 'start': None, 'stop': None, 'only_smart': 0})
    run('v30', f30, close, (x.uid, 3, 1, 1, nt(T1), None, 0), {'mode': 3, 'major': 1, 'minor': 1, 'start': T1, 'stop': None, 'only_smart': 0})
    for smart in (1, 2, -1):
        run('v30', f30, close, (x.uid, 3, 1, 2, nt(T1), nt(T2), smart), {'mode': 3, 'major': 1, 'minor': 2, 'start': T1, 'stop': T2, 'only_smart': smart})
    for mode, major, minor in ((0, 3, 3), (1, 0, 0), (1, 7, 0), (2, 1, 1), (3, 0, 9), (3, 1, 0), (4, 1, 1), (-1, 1, 1)):
        run('old', fold, close_old, (x.uid, mode, major, minor, nt(T1), nt(T2)),
            {'mode': mode, 'major': major, 'minor': minor, 'start': T1, 'stop': T2, 'only_smart': 0})
    base = struct.pack('<3I', 3, 1, 2) + tv50(T1) + tv50(T2) + struct.pack('<I', 0) + bytes(128)
    conds = [base, struct.pack('<3I', 0, 5, 5) + tv50(T1) + tv50(T2) + struct.pack('<I', 0) + bytes(128),
             struct.pack('<3I', 2, 0, 0) + tv50(T1, 1, 500, 8, 0) + tv50(T2, 1, 999, -5, 30) + struct.pack('<I', 1) + bytes(128),
             struct.pack('<3I', 5, 0, 0) + tv50(T1) + tv50(T2) + struct.pack('<I', 0) + bytes(128)]
    for pos in range(12, 40):
        cond = bytearray(base); cond[pos] ^= 0x5A; conds.append(bytes(cond))
    for pos in (40, 100, 167):
        cond = bytearray(base); cond[pos] ^= 0xFF; conds.append(bytes(cond))
    for cond in conds:
        run('v50', f50, close, (x.uid, buf(1024, cond)), {'cond': cond.hex()})
    return {'rows': rows}


def v30_entry(rng, info_length=None):
    seconds = rng.choice((0, 1, 0x7FFFFFFF, 0xFFFFFFFF, rng.getrandbits(32), rng.getrandbits(31)))
    head = struct.pack('!3I', seconds, rng.getrandbits(32), rng.getrandbits(32)) + rng.randbytes(32) + rng.randbytes(4) + rng.randbytes(16) + rng.randbytes(4)
    if info_length is None:
        info_length = rng.choice((0, 1, rng.randrange(4401), 4400, 4401, rng.getrandbits(32)))
    return head + struct.pack('!6I', *(rng.getrandbits(32) for _ in range(5)), info_length) + rng.randbytes(4400)


def old_entry(rng):
    return struct.pack('!3I', rng.getrandbits(32), rng.getrandbits(32), rng.getrandbits(32)) + rng.randbytes(36) + rng.randbytes(20)


@case
def log_replies(x):
    """FindNextLog/_V30/_V50 outputs for random synthetic entries, and the end codes."""
    f30 = x.fn('NET_DVR_FindDVRLog_V30', [I32, I32, U32, U32, VP, VP, I32])
    fold = x.fn('NET_DVR_FindDVRLog', [I32, I32, U32, U32, VP, VP])
    f50 = x.fn('NET_DVR_FindDVRLog_V50', [I32, VP])
    apis = {'v30': (lambda: f30(x.uid, 0, 0, 0, None, None, 0), x.fn('NET_DVR_FindNextLog_V30', [I32, VP]), x.fn('NET_DVR_FindLogClose_V30', [I32]), 0x111000, 12072),
            'old': (lambda: fold(x.uid, 0, 0, 0, None, None), x.fn('NET_DVR_FindNextLog', [I32, VP]), x.fn('NET_DVR_FindLogClose', [I32]), 0x30e00, 100),
            'v50': (lambda: f50(x.uid, buf(1024, struct.pack('<3I', 0, 0, 0) + tv50(T1) + tv50(T2) + bytes(132))),
                    x.fn('NET_DVR_FindNextLog_V50', [I32, VP]), x.fn('NET_DVR_FindLogClose_V30', [I32]), 0x111000, 12188)}

    def run(api, chunks, limit=24):
        find, nxt, close, command, size = apis[api]
        x.device.handlers[command] = blocks(chunks)
        handle = find(); codes = []; outputs = []
        if handle < 0:
            return {'find_error': x.error()}
        deadline = time.monotonic() + 6
        while len(codes) < limit and time.monotonic() < deadline:
            out = buf(size + 64, fill=b'\xee')
            code = nxt(handle, out)
            if code == 1002:
                time.sleep(.05); continue
            codes.append(code)
            if code == 1000:
                outputs.append(out.raw)
            else:
                break
        again = nxt(handle, buf(size + 64)) if codes and codes[-1] != 1000 else None
        close(handle)
        x.device.take()
        return {'codes': codes, 'after_end': again, 'outputs': [blob(o) for o in outputs]}

    rng = random.Random('fn-logs-2026-11-27')
    result = {}
    for api in ('v30', 'v50', 'old'):
        entries = [old_entry(rng) if api == 'old' else v30_entry(rng) for _ in range(6)]
        data = struct.pack('!I', 1) + b''.join(entries)
        result[api] = {'entries': [e.hex() for e in entries], 'blocks': [[25, ''], [27, data.hex()], [26, '']],
                       **run(api, [ACK, oracle.block(25), oracle.block(27, data), oracle.block(26)])}
    entry = v30_entry(rng, 4)
    flows = {
        'w0_one': [ACK, oracle.block(25), oracle.block(27, struct.pack('!I', 0) + entry), oracle.block(26)],
        'w1_none': [ACK, oracle.block(25), oracle.block(27, struct.pack('!I', 1)), oracle.block(26)],
        'w1_w0': [ACK, oracle.block(25), oracle.block(27, struct.pack('!I', 1) + entry), oracle.block(27, struct.pack('!I', 0) + entry), oracle.block(26)],
        'w0_w1': [ACK, oracle.block(25), oracle.block(27, struct.pack('!I', 0) + entry), oracle.block(27, struct.pack('!I', 1) + entry), oracle.block(26)],
        'w0_w0': [ACK, oracle.block(25), oracle.block(27, struct.pack('!I', 0) + entry), oracle.block(27, struct.pack('!I', 0) + entry), oracle.block(26)],
        'w5_two': [ACK, oracle.block(25), oracle.block(27, struct.pack('!I', 5) + entry + entry), oracle.block(26)],
        'no_begin': [ACK, oracle.block(27, struct.pack('!I', 1) + entry), oracle.block(26)],
        'only_end': [ACK, oracle.block(26)],
        'begin_end': [ACK, oracle.block(25), oracle.block(26)],
        'empty_data': [ACK, oracle.block(25), oracle.block(27), oracle.block(26)],
        'trailing_part': [ACK, oracle.block(25), oracle.block(27, struct.pack('!I', 1) + entry + entry[:100]), oracle.block(26)],
        'status13': [oracle.frame(1, 13)], 'status0': [oracle.frame(1, 0)], 'status2': [oracle.frame(1, 2)],
    }
    result['flows'] = {'entry': entry.hex(), 'cases': {name: run('v30', chunks) for name, chunks in flows.items()}}
    for name in list(result['flows']['cases']):
        result['flows']['cases'][name].pop('outputs', None)
    return result


@case
def config_file(x):
    """GetConfigFile/_EX/_V30 and SetConfigFile/_EX."""
    v30 = x.fn('NET_DVR_GetConfigFile_V30', [I32, VP, U32, C.POINTER(U32)])
    ex = x.fn('NET_DVR_GetConfigFile_EX', [I32, VP, U32])
    to_file = x.fn('NET_DVR_GetConfigFile', [I32, C.c_char_p])
    set_ex = x.fn('NET_DVR_SetConfigFile_EX', [I32, VP, U32])
    from_file = x.fn('NET_DVR_SetConfigFile', [I32, C.c_char_p])
    rows = []
    for length, capacity in ((300, 300), (300, 299), (300, 301), (0, 16), (70000, 100000)):
        data = random.Random('cfg%d' % length).randbytes(length)
        x.device.handlers[0x20a00] = lambda p, d, data=data: oracle.frame(1, 1, data)
        for api in ('v30', 'ex'):
            out = buf(capacity + 16, fill=b'\xee'); returned = U32(0xAAAA)
            ok = v30(x.uid, out, capacity, C.byref(returned)) if api == 'v30' else ex(x.uid, out, capacity)
            rows.append({'api': api, 'reply_len': length, 'seed': 'cfg%d' % length, 'capacity': capacity, 'ok': bool(ok),
                         'error': None if ok else x.error(), 'returned': returned.value if api == 'v30' else None,
                         'output_prefix_sha256': sha(out.raw[:length]), 'untouched_after': out.raw[length:length + 16] == b'\xee' * 16,
                         'requests': x.requests()})
    statuses = []
    for label, reply in (('status0', oracle.frame(1, 0)), ('status2', oracle.frame(1, 2)), ('status3', oracle.frame(1, 3)),
                         ('status13', oracle.frame(1, 13)), ('returned7', oracle.frame(1, 1, b'xyz', 7)), ('close', None)):
        x.device.handlers[0x20a00] = lambda p, d, r=reply: r
        returned = U32(0)
        ok = v30(x.uid, buf(100), 100, C.byref(returned))
        statuses.append({'case': label, 'ok': bool(ok), 'error': None if ok else x.error(), 'returned': returned.value})
    x.device.take()
    data = random.Random('cfgfile').randbytes(5000)
    x.device.handlers[0x20a00] = lambda p, d: oracle.frame(1, 1, data)
    path = x.workdir / 'config.bin'
    ok = to_file(x.uid, str(path).encode('mbcs'))
    file_case = {'ok': bool(ok), 'written_equal': path.is_file() and path.read_bytes() == data, 'requests': x.requests()}
    ok = to_file(x.uid, str(x.workdir / 'missing' / 'c.bin').encode('mbcs'))
    file_case['missing_folder'] = {'ok': bool(ok), 'error': None if ok else x.error()}
    file_case['null_buffer'] = {'ok': bool(v30(x.uid, None, 100, C.byref(U32()))), 'error': x.error()}
    uploads = []
    for length in (32, 5000, 0):
        data = random.Random('up%d' % length).randbytes(length)
        x.device.raw.clear(); x.device.handlers[0x20a01] = lambda p, d: Raw([ACK], before=.5, idle=1.0)
        ok = set_ex(x.uid, C.create_string_buffer(data, max(length, 1)), length)
        error = None if ok else x.error(); time.sleep(1.4)
        uploads.append({'api': 'ex', 'length': length, 'seed': 'up%d' % length, 'ok': bool(ok), 'error': error, 'requests': x.requests(),
                        'raw': [{'command': c, 'stream': blob(r)} for c, r in x.device.raw]})
    for label, reply in (('status13', oracle.frame(1, 13)), ('status0', oracle.frame(1, 0))):
        x.device.handlers[0x20a01] = lambda p, d, r=reply: r
        ok = set_ex(x.uid, C.create_string_buffer(b'abcd', 4), 4)
        uploads.append({'api': 'ex', 'case': label, 'ok': bool(ok), 'error': None if ok else x.error(), 'requests': x.requests()})
    source = x.workdir / 'upload.bin'; source.write_bytes(random.Random('upfile').randbytes(3000))
    x.device.raw.clear(); x.device.handlers[0x20a01] = lambda p, d: Raw([ACK], before=.5, idle=1.0)
    ok = from_file(x.uid, str(source).encode('mbcs')); time.sleep(1.4)
    uploads.append({'api': 'file', 'seed': 'upfile', 'length': 3000, 'ok': bool(ok), 'requests': x.requests(),
                    'raw': [{'command': c, 'stream': blob(r)} for c, r in x.device.raw]})
    ok = from_file(x.uid, str(x.workdir / 'missing.bin').encode('mbcs'))
    uploads.append({'api': 'file', 'case': 'missing_file', 'ok': bool(ok), 'error': None if ok else x.error(), 'requests': x.requests()})
    return {'gets': rows, 'statuses': statuses, 'file': file_case, 'sets': uploads}


def size_scan(x, command, call, sizes, forms=('none', 'be32', 'be16')):
    """Error transitions of a GET-like call over reply body sizes (marker bodies)."""
    seen = []
    for form in forms:
        last = None
        for n in sizes:
            if form != 'none' and n < 4:
                continue
            body = bytearray(marker(n))
            if form == 'be32':
                struct.pack_into('!I', body, 0, n)
            if form == 'be16':
                struct.pack_into('!H', body, 0, n)
            x.device.handlers[command] = lambda p, d, b=bytes(body): oracle.frame(1, 1, b)
            ok, error = call()
            key = 'ok' if ok else error
            if key != last:
                seen.append([form, n, key]); last = key
            if not ok and error == 43:
                break
    x.device.take()
    return seen


def learn_view(x, command, call, size, out_size, word=None):
    """Index-pattern map of a reply body into the SDK output, plus random checks."""
    import maintenance_sdk_capture as mcap
    patterns = mcap.index_patterns(size, 'view%x' % command)
    if word == 'be32':
        patterns = [struct.pack('!I', size) + bytes(p[4:]) for p in patterns]
    outputs = []
    for pattern in patterns:
        x.device.handlers[command] = lambda p, d, b=bytes(pattern): oracle.frame(1, 1, b)
        ok, out = call()
        outputs.append(out[:out_size] if ok else None)
    segments, unmapped = (mcap.infer(patterns, outputs, out_size) if None not in outputs else (None, None))
    checks = []
    rng = random.Random('check%x' % command)
    for index in range(4):
        body = bytearray(rng.randbytes(size) if index < 3 else b'\xff' * size)
        if word == 'be32':
            struct.pack_into('!I', body, 0, size)
        x.device.handlers[command] = lambda p, d, b=bytes(body): oracle.frame(1, 1, b)
        ok, out = call()
        checks.append({'body': bytes(body).hex(), 'ok': ok, 'output': blob(out[:out_size]) if ok else None})
    x.device.take()
    return {'size': size, 'out_size': out_size, 'segments': segments, 'unmapped': unmapped, 'checks': checks}


def getter(x, name, args, values, out, okf=lambda r: bool(r)):
    function = x.fn(name, args)
    def call():
        C.memset(out, 0xEE, len(out))
        result = function(*values())
        ok = okf(result)
        return ok, (out.raw if ok else x.error())
    return call


@case
def device_views(x):
    """GetDVRWorkState, GetUpnpNatState, GetRtspConfig, GetDeviceStatus(1618), GetVideoEffect."""
    result = {}
    out = buf(65536)
    work = getter(x, 'NET_DVR_GetDVRWorkState', [I32, VP], lambda: (x.uid, out), out)
    result['work_state'] = {'requests': (work(), x.requests())[1], 'scan': size_scan(x, 0x40000, lambda: (lambda r: (r[0], r[1] if not r[0] else 0))(work()), range(0, 900, 4), ('none',)),
                            'view': learn_view(x, 0x40000, work, 796, 796)}
    upnp = getter(x, 'NET_DVR_GetUpnpNatState', [I32, VP], lambda: (x.uid, out), out)
    result['upnp_nat'] = {'requests': (upnp(), x.requests())[1], 'scan': size_scan(x, 0x11610d, lambda: (lambda r: (r[0], r[1] if not r[0] else 0))(upnp()), range(0, 1200, 4), ('none',)),
                          'view': learn_view(x, 0x11610d, upnp, 1112, 4000)}
    rtsp = getter(x, 'NET_DVR_GetRtspConfig', [I32, U32, VP, U32], lambda: (x.uid, 0, out, 65536), out)
    result['rtsp'] = {'requests': (rtsp(), x.requests())[1], 'scan': size_scan(x, 0x20c02, lambda: (lambda r: (r[0], r[1] if not r[0] else 0))(rtsp()), range(0, 70, 1)),
                      'view': learn_view(x, 0x20c02, rtsp, 60, 60, 'be32')}
    small = getter(x, 'NET_DVR_GetRtspConfig', [I32, U32, VP, U32], lambda: (x.uid, 0, out, 59), out)
    x.device.handlers[0x20c02] = lambda p, d: oracle.frame(1, 1, struct.pack('!I', 60) + bytes(56))
    result['rtsp']['capacity59'] = (lambda r: [r[0], r[1] if not r[0] else 0])(small())
    commands = {}
    for command in (0, 1, 2, 7, 0xFFFFFFFF):
        call = getter(x, 'NET_DVR_GetRtspConfig', [I32, U32, VP, U32], lambda c=command: (x.uid, c, out, 65536), out)
        call(); commands[str(command)] = x.requests()
    result['rtsp']['commands'] = commands
    states = buf(256)
    status = getter(x, 'NET_DVR_GetDeviceStatus', [I32, U32, U32, VP, U32, VP, VP, U32], lambda: (x.uid, 1618, 1, None, 0, states, out, 65536), out)
    result['device_status_1618'] = {'requests': (status(), x.requests())[1],
                                    'scan': size_scan(x, 0x1119b1, lambda: (lambda r: (r[0], r[1] if not r[0] else 0))(status()), range(0, 150, 1)),
                                    'view': learn_view(x, 0x1119b1, status, 140, 140, 'be32')}
    others = {}
    for command in (1617, 1619, 1, 3000, 6189):
        call = getter(x, 'NET_DVR_GetDeviceStatus', [I32, U32, U32, VP, U32, VP, VP, U32], lambda c=command: (x.uid, c, 1, None, 0, states, out, 65536), out)
        ok, value = call(); others[str(command)] = {'ok': ok, 'error': None if ok else value, 'requests': x.requests()}
    result['device_status_1618']['other_commands'] = others
    words = [U32(0) for _ in range(4)]
    effect = x.fn('NET_DVR_GetVideoEffect', [I32, I32] + [C.POINTER(U32)] * 4)
    table = {}
    for value in range(256):
        x.device.handlers[0x30007] = lambda p, d, v=value: oracle.frame(1, 1, bytes([v, (v + 1) & 255, (v + 2) & 255, (v + 3) & 255]))
        ok = effect(x.uid, 2, *[C.byref(w) for w in words])
        table[value] = [w.value for w in words] if ok else x.error()
    result['video_effect_get'] = {'requests': x.requests()[:1], 'table': table,
                                  'scan': size_scan(x, 0x30007, lambda: (lambda ok: (bool(ok), 0 if ok else x.error()))(effect(x.uid, 1, *[C.byref(w) for w in words])), range(0, 8), ('none',))}
    put = x.fn('NET_DVR_SetVideoEffect', [I32, I32, U32, U32, U32, U32])
    sent = {}
    for value in list(range(0, 300)) + [0xFFFF, 0xFFFFFFFF]:
        ok = put(x.uid, 3, value, 0, 0, 0)
        requests = x.requests(0)
        sent[value] = [bool(ok), requests[0]['tail'] if requests else None]
    positions = []
    for args in ((1, 2, 3, 4), (5, 6, 7, 8), (10, 9, 8, 7), (0, 0, 0, 0)):
        ok = put(x.uid, 1, *args); positions.append([list(args), bool(ok), x.requests()])
    result['video_effect_set'] = {'values': sent, 'positions': positions}
    return result


@case
def device_controls(x):
    """SetRtspConfig, CustomConfig, Start/StopManualRecord, RemoteControl, CommandDevice."""
    result = {}
    put = x.fn('NET_DVR_SetRtspConfig', [I32, U32, VP, U32])
    rows = []
    for size, length in ((0, 60), (59, 60), (60, 60), (61, 60), (60, 59), (60, 64)):
        abi = struct.pack('<IH', size, 554) + bytes(range(1, 55))
        x.prime(); ok = put(x.uid, 0, buf(256, abi), length)
        rows.append({'dwSize': size, 'length': length, 'ok': bool(ok), 'error': None if ok else x.error(), 'requests': x.requests()})
    patterns = []
    for seed in range(3):
        abi = struct.pack('<I', 60) + random.Random('rtsp%d' % seed).randbytes(56)
        ok = put(x.uid, 0, buf(256, abi), 60); patterns.append({'abi': abi.hex(), 'ok': bool(ok), 'requests': x.requests()})
    result['set_rtsp'] = {'scan': rows, 'patterns': patterns}
    custom = x.fn('NET_DVR_CustomConfig', [I32, U32, VP, U32, VP, U32])
    rows = []
    source = bytes(range(256)) * 8
    for command, length, reply in ((1, 16, ACK), (2, 4, ACK), (0x12345678, 8, ACK), (1, 0, ACK), (1, 1000, ACK),
                                   (3, 4, oracle.frame(1, 1, b'OUTPUT-BYTES')), (3, 4, oracle.frame(1, 13)), (3, 4, oracle.frame(1, 0))):
        x.device.handlers[0x215000] = lambda p, d, r=reply: r
        out = buf(4096, fill=b'\xee')
        ok = custom(x.uid, command, buf(4096, source), length, out, 4096)
        rows.append({'command': command, 'length': length, 'reply': reply.hex(), 'ok': bool(ok), 'error': None if ok else x.error(),
                     'output': out.raw[:16].hex(), 'requests': x.requests()})
    x.device.handlers[0x215000] = lambda p, d: oracle.frame(1, 1, b'OUTPUT-BYTES')
    out = buf(16); ok = custom(x.uid, 3, buf(16), 4, out, 4)
    rows.append({'case': 'small_output', 'ok': bool(ok), 'error': None if ok else x.error(), 'requests': x.requests()})
    x.device.handlers.pop(0x215000, None)
    result['custom_config'] = rows
    start = x.fn('NET_DVR_StartManualRecord', [I32, VP]); stop = x.fn('NET_DVR_StopManualRecord', [I32, VP])
    rows = []
    for channel, record_type, stream_id in ((1, 0, b''), (2, 7, b'stream-id-0001'), (64, 0xFFFFFFFF, b'x' * 32)):
        stream = struct.pack('<I', 72) + stream_id.ljust(32, b'\0') + struct.pack('<I', channel) + bytes(32)
        ok = start(x.uid, buf(256, stream + struct.pack('<I', record_type) + bytes(32)))
        rows.append({'api': 'start', 'channel': channel, 'record_type': record_type, 'stream_id': stream_id.hex(), 'ok': bool(ok), 'requests': x.requests()})
        ok = stop(x.uid, buf(256, stream))
        rows.append({'api': 'stop', 'channel': channel, 'stream_id': stream_id.hex(), 'ok': bool(ok), 'requests': x.requests()})
    for size in (0, 71, 73):
        stream = struct.pack('<I', size) + bytes(32) + struct.pack('<I', 1) + bytes(32)
        x.prime(); ok = start(x.uid, buf(256, stream + bytes(36)))
        rows.append({'api': 'start', 'dwSize': size, 'ok': bool(ok), 'error': None if ok else x.error(), 'requests': x.requests()})
    for pos in range(36, 108, 4):
        para = bytearray(struct.pack('<I', 72) + bytes(32) + struct.pack('<I', 1) + bytes(32) + struct.pack('<I', 0) + bytes(32))
        para[pos] ^= 0x5A
        ok = start(x.uid, buf(256, bytes(para)))
        rows.append({'api': 'start', 'perturb': pos, 'ok': bool(ok), 'requests': x.requests()})
    x.device.handlers[0x11601c] = lambda p, d: oracle.frame(1, 13)
    ok = start(x.uid, buf(256, struct.pack('<I', 72) + bytes(32) + struct.pack('<I', 1) + bytes(68)))
    rows.append({'api': 'start', 'case': 'status13', 'ok': bool(ok), 'error': None if ok else x.error(), 'requests': x.requests()})
    x.device.handlers.pop(0x11601c, None)
    result['manual_record'] = rows
    remote = x.fn('NET_DVR_RemoteControl', [I32, U32, VP, U32])
    rows = []
    for command in (3205, 3206, 3207, 3208, 1, 3423):
        for length in (0, 4, 8, 16, 32, 64, 128, 256, 1024):
            ok = remote(x.uid, command, buf(2048, struct.pack('<I', length)), length)
            error = None if ok else x.error(); requests = x.requests()
            if ok or error != 17 or requests:
                rows.append({'command': command, 'length': length, 'ok': bool(ok), 'error': error, 'requests': requests})
        rows.append({'command': command, 'scan_done': True})
    result['remote_control'] = rows
    device = x.fn('NET_DVR_CommandDevice', [I32, U32, VP, U32, VP, U32])
    rows = []
    for command, length in ((0, 0), (1, 4), (3, 64), (100, 64), (0x2000, 16)):
        x.prime(); ok = device(x.uid, command, buf(), length, buf(), length)
        rows.append({'command': command, 'length': length, 'ok': bool(ok), 'error': None if ok else x.error(), 'requests': x.requests()})
    # round 11 ter: the SDK never sets the last error here (primed 12 or 17 stays), whatever the user id,
    # the buffers or the command; every dwCommand 0..65535 with in 1024 / out 4096 bytes
    set17 = x.fn('NET_DVR_SetDevXmlLen', [I32, U32])
    for label, user, prime17, args_ in (('uid_bad', -1, False, None), ('uid_unknown', 77, False, None), ('null_buffers', None, False, (1, None, 0, None, 0)),
                                        ('primed_17', None, True, None)):
        if prime17:
            set17(-1, 1024)
        else:
            x.prime()
        primed = x.error()
        call_args = (x.uid if user is None else user,) + (args_ if args_ else (1, buf(1024), 1024, buf(4096), 4096))
        ok = device(*call_args)
        rows.append({'case': label, 'primed': primed, 'ok': bool(ok), 'error': x.error(), 'requests': x.requests()})
    outcomes = {}
    inp, outp = buf(1024), buf(4096)
    for command in range(65536):
        x.prime(); ok = device(x.uid, command, inp, 1024, outp, 4096)
        key = '%s/%s' % (bool(ok), x.error())
        outcomes[key] = outcomes.get(key, 0) + 1
    rows.append({'case': 'scan_0_65535', 'outcomes': outcomes, 'requests': x.requests()})
    result['command_device'] = rows
    return result


@case
def tests_and_polling(x):
    """Start/GetProgress/StopEmailTest, Start/StopNetworkFlowTest, Start/StopGetDevState."""
    result = {}
    start = x.fn('NET_DVR_StartEmailTest', [I32]); progress = x.fn('NET_DVR_GetEmailTestProgress', [I32, C.POINTER(U32)]); stop = x.fn('NET_DVR_StopEmailTest', [I32])
    rows = []
    cases = {'ack': [ACK], 'b1': [ACK, oracle.block(1)], 'b2': [ACK, oracle.block(2)], 'b5_payload': [ACK, oracle.block(5, b'wxyz')],
             'b1_b3': [ACK, oracle.block(1), .3, oracle.block(3)], 'b0': [ACK, oracle.block(0)], 'close': [ACK, None],
             'partial': [ACK, struct.pack('!I', 7)], 'frame': [ACK, oracle.frame(1, 1, struct.pack('!I', 2))],
             'status13': [oracle.frame(1, 13)], 'status0': [oracle.frame(1, 0)], 'reply_body': [oracle.frame(1, 1, b'abcd')]}
    for label, chunks in cases.items():
        x.device.handlers[0x111081] = lambda p, d, c=chunks: list(c) + ([2] if c[-1] is not None else [])
        handle = start(x.uid); error = None if handle >= 0 else x.error()
        states = []
        for _ in range(4):
            state = U32(0xAA); ok = progress(handle, C.byref(state)); states.append([bool(ok), state.value if ok else x.error()]); time.sleep(.25)
        rows.append({'case': label, 'handle_ok': handle >= 0, 'error': error, 'states': states, 'stop': bool(stop(handle)), 'requests': x.requests()})
    x.prime(); rows.append({'case': 'progress_bad_handle', 'ok': bool(progress(77, C.byref(U32()))), 'error': x.error()})
    result['email'] = rows
    callback_type = C.WINFUNCTYPE(None, I32, VP, VP)
    seen = []
    keep = callback_type(lambda handle, info, user: seen.append(C.string_at(info, 32).hex() if info else None))
    flow = x.fn('NET_DVR_StartNetworkFlowTest', [I32, VP, callback_type, VP]); flow_stop = x.fn('NET_DVR_StopNetworkFlowTest', [I32])
    rows = []
    pattern = bytes(range(1, 65))
    for label, chunks in (('ack', [ACK]), ('block27_28', [ACK, oracle.block(27, pattern[:20])]), ('block27_64', [ACK, oracle.block(27, pattern[:56])]),
                          ('kind1', [ACK, oracle.block(1, pattern[:20])]), ('two', [ACK, oracle.block(27, pattern[:20]), oracle.block(9, pattern[20:40])]),
                          ('short16', [ACK, oracle.block(27, pattern[:8])]), ('header_only', [ACK, oracle.block(27)]), ('status13', [oracle.frame(1, 13)])):
        seen.clear()
        x.device.handlers[0x111145] = lambda p, d, c=chunks: list(c) + [1.5]
        handle = flow(x.uid, buf(64, struct.pack('<IiI', 20, 1, 500)), keep, None); error = None if handle >= 0 else x.error()
        time.sleep(1.0)
        rows.append({'case': label, 'handle_ok': handle >= 0, 'error': error, 'callbacks': list(seen),
                     'stop': bool(flow_stop(handle)) if handle >= 0 else None, 'requests': x.requests()})
    x.device.handlers.pop(0x111145, None)
    for label, param in (('size0', struct.pack('<IiI', 0, 1, 500)), ('size99', struct.pack('<IiI', 99, 1, 500)),
                         ('perturb', struct.pack('<IiI', 20, 7, 123) + b'\x11' * 8), ('negative_card', struct.pack('<IiI', 20, -1, 0xFFFFFFFF))):
        handle = flow(x.uid, buf(64, param), keep, None)
        rows.append({'case': label, 'param': param.hex(), 'handle_ok': handle >= 0, 'requests': x.requests()})
        if handle >= 0:
            flow_stop(handle)
    handle = flow(x.uid, buf(64, struct.pack('<IiI', 20, 1, 1)), C.cast(None, callback_type), None)
    rows.append({'case': 'null_callback', 'handle_ok': handle >= 0, 'error': None if handle >= 0 else x.error(), 'requests': x.requests()})
    if handle >= 0:
        flow_stop(handle)
    handle = flow(x.uid, None, keep, None)
    rows.append({'case': 'null_param', 'handle_ok': handle >= 0, 'error': None if handle >= 0 else x.error(), 'requests': x.requests()})
    result['flow'] = rows
    state_type = C.WINFUNCTYPE(I32, VP, I32, VP)
    states = []
    state_keep = state_type(lambda user, uid, work: (states.append((uid, C.string_at(work, 16).hex() if work else None)), 1)[1])

    class Check(C.Structure):
        _fields_ = [('dwTimeout', U32), ('fnStateCB', state_type), ('pUserData', VP), ('byRes', C.c_ubyte * 60)]
    start_state = x.fn('NET_DVR_StartGetDevState', [C.POINTER(Check)]); stop_state = x.fn('NET_DVR_StopGetDevState', [I32])
    rows = []
    for timeout, wait in ((1000, 3.4), (0, 1.5), (500, 1.8)):
        states.clear(); check = Check(); check.dwTimeout = timeout; check.fnStateCB = state_keep
        handle = start_state(C.byref(check)); error = None if handle >= 0 else x.error()
        time.sleep(wait); requests = x.requests()
        rows.append({'timeout_ms': timeout, 'wait_s': wait, 'handle_ok': handle >= 0, 'error': error, 'callbacks': len(states),
                     'first_callback': states[0] if states else None, 'requests': requests[:3], 'request_count': len(requests),
                     'stop': bool(stop_state(handle)) if handle >= 0 else None, 'structure_size': C.sizeof(Check)})
    result['dev_state'] = rows
    return result


@case
def upgrade(x):
    """Upgrade/_V40/_V50/AdapterUpgrade request sequences, streams and state words."""
    firmware = random.Random('firmware').randbytes(5000)
    path = x.workdir / 'firmware.bin'; path.write_bytes(firmware)
    up40 = x.fn('NET_DVR_Upgrade_V40', [I32, U32, C.c_char_p, VP, U32]); up = x.fn('NET_DVR_Upgrade', [I32, C.c_char_p])
    adapter = x.fn('NET_DVR_AdapterUpgrade', [I32, C.c_char_p])
    close = x.fn('NET_DVR_CloseUpgradeHandle', [I32])
    state = x.fn('NET_DVR_GetUpgradeState', [I32]); progress = x.fn('NET_DVR_GetUpgradeProgress', [I32]); step = x.fn('NET_DVR_GetUpgradeStep', [I32, C.POINTER(I32)])

    def poll(handle, count=6, gap=.25):
        seq = []
        for _ in range(count):
            sub = I32(-9); seq.append([state(handle), progress(handle), step(handle, C.byref(sub)), sub.value]); time.sleep(gap)
        return seq

    rows = []
    for kind in (None, 0, 1, 2, 3, 4, 5, 6, 7, 100):
        x.device.raw.clear(); x.device.handlers.clear()
        after = [] if kind is None else [oracle.block(kind)]
        x.device.handlers[0x30b01] = lambda p, d, a=after: Raw([ACK], before=.5, idle=.6, after=a)
        handle = up40(x.uid, 1, str(path).encode('mbcs'), None, 0); error = None if handle >= 0 else x.error()
        seq = poll(handle)
        rows.append({'api': 'Upgrade_V40', 'type': 1, 'end_block_kind': kind, 'handle_ok': handle >= 0, 'error': error, 'states': seq,
                     'close': bool(close(handle)), 'requests': x.requests(), 'raw': [{'command': c, 'stream': blob(r)} for c, r in x.device.raw]})
    x.device.raw.clear(); x.device.handlers.clear()
    x.device.handlers[0x30b01] = lambda p, d: Raw([ACK], before=.5, idle=.6)
    handle = adapter(x.uid, str(path).encode('mbcs'))
    rows.append({'api': 'AdapterUpgrade', 'handle_ok': handle >= 0, 'states': poll(handle, 2), 'close': bool(close(handle)), 'requests': x.requests(),
                 'raw': [{'command': c, 'stream': blob(r)} for c, r in x.device.raw]})
    x.device.handlers.clear(); x.device.handlers[0x30b01] = lambda p, d: oracle.frame(1, 13)
    handle = up40(x.uid, 1, str(path).encode('mbcs'), None, 0)
    rows.append({'api': 'Upgrade_V40', 'type': 1, 'case': 'status13', 'handle_ok': handle >= 0, 'error': None if handle >= 0 else x.error(), 'requests': x.requests()})
    for label, handlers in (('legacy_fallback', {0x11124c: lambda p, d: oracle.frame(1, 13), 0x30b00: lambda p, d: Raw([ACK], before=.5, idle=.6, after=[oracle.block(1)])}),
                            ('new_path_ack', {}), ('new_path_124d_13', {0x11124d: lambda p, d: oracle.frame(1, 13)}),
                            ('124c_body', {0x11124c: lambda p, d: oracle.frame(1, 1, bytes(64))})):
        x.device.raw.clear(); x.device.handlers.clear(); x.device.handlers.update(handlers)
        started = time.monotonic(); handle = up(x.uid, str(path).encode('mbcs')); error = None if handle >= 0 else x.error()
        elapsed = round(time.monotonic() - started, 1)
        rows.append({'api': 'Upgrade', 'case': label, 'handle_ok': handle >= 0, 'error': error, 'elapsed_s': elapsed, 'states': poll(handle, 4),
                     'close': bool(close(handle)) if handle >= 0 else None, 'requests': x.requests(),
                     'raw': [{'command': c, 'stream': blob(r)} for c, r in x.device.raw]})
    x.device.handlers.clear()
    for upgrade_type in (0, 2, 3, 4, 5):
        x.prime(); handle = up40(x.uid, upgrade_type, str(path).encode('mbcs'), None, 0); error = None if handle >= 0 else x.error()
        rows.append({'api': 'Upgrade_V40', 'type': upgrade_type, 'handle_ok': handle >= 0, 'error': error, 'requests': x.requests(1.0)})
        if handle >= 0:
            close(handle)
    x.prime(); handle = up(x.uid, str(x.workdir / 'missing.bin').encode('mbcs'))
    rows.append({'api': 'Upgrade', 'case': 'missing_file', 'handle_ok': handle >= 0, 'error': None if handle >= 0 else x.error()})
    return {'firmware_seed': 'firmware', 'firmware_length': len(firmware), 'rows': rows}


@case
def files(x):
    """UploadFile_V40 types, UploadFile, upload stream/state, StartDownload types and state."""
    data = random.Random('upload').randbytes(3000)
    name = 'up.bin'
    path = x.workdir / name; path.write_bytes(data)
    up40 = x.fn('NET_DVR_UploadFile_V40', [I32, U32, VP, U32, C.c_char_p, VP, U32]); close = x.fn('NET_DVR_UploadClose', [I32])
    state = x.fn('NET_DVR_GetUploadState', [I32, C.POINTER(U32)]); result_fn = x.fn('NET_DVR_GetUploadResult', [I32, VP, U32])
    types = []
    for upload_type in range(0, 80):
        x.device.raw.clear(); x.device.handlers.clear()
        x.device.default = None  # every request: record then close
        x.prime(); handle = up40(x.uid, upload_type, buf(64, struct.pack('<I', 1)), 4, str(path).encode('mbcs'), buf(), 65536)
        error = None if handle >= 0 else x.error(); requests = x.requests(.2)
        if handle >= 0 or error != 17 or requests:
            types.append({'type': upload_type, 'handle_ok': handle >= 0, 'error': error, 'requests': requests[:1]})
        if handle >= 0:
            close(handle)
    x.device.default = ACK
    streams = []
    for label, after in (('ack', []), ('b1', [oracle.block(1)]), ('b2', [oracle.block(2)]), ('b1_payload', [oracle.block(1, b'RESULT-PAYLOAD')])):
        x.device.raw.clear(); x.device.handlers.clear()
        x.device.handlers[0x111961] = lambda p, d, a=after: Raw([ACK], before=.5, idle=.8, after=a)
        handle = up40(x.uid, 3, None, 0, str(path).encode('mbcs'), buf(), 65536)
        seq = []
        for _ in range(7):
            value = U32(0xAA); seq.append([state(handle, C.byref(value)), value.value]); time.sleep(.25)
        out = buf(64, fill=b'\xee'); ok = result_fn(handle, out, 64)
        streams.append({'case': label, 'handle_ok': handle >= 0, 'states': seq, 'result': [bool(ok), None if ok else x.error(), out.raw[:16].hex()],
                        'close': bool(close(handle)), 'requests': x.requests(), 'raw': [{'command': c, 'stream': blob(r)} for c, r in x.device.raw]})
    long_name = x.workdir / ('n' * 70 + '.bin'); long_name.write_bytes(b'Q' * 10)
    names = []
    for upload_type, target in ((3, long_name), (3, path), (22, long_name)):
        x.device.handlers.clear(); handle = up40(x.uid, upload_type, buf(64, struct.pack('<I', 1)), 4, str(target).encode('mbcs'), buf(), 65536)
        names.append({'type': upload_type, 'file_name': target.name, 'requests': x.requests(.2)[:1]})
        if handle >= 0:
            close(handle)
    old = []
    upload_old = x.fn('NET_DVR_UploadFile', [I32, U32, C.c_char_p])
    for upload_type in range(0, 40):
        x.prime(); handle = upload_old(x.uid, upload_type, str(path).encode('mbcs')); error = None if handle >= 0 else x.error()
        requests = x.requests(.2)
        if handle >= 0 or error != 17 or requests:
            old.append({'type': upload_type, 'handle_ok': handle >= 0, 'error': error, 'requests': requests[:1]})
        if handle >= 0:
            close(handle)
    download = x.fn('NET_DVR_StartDownload', [I32, U32, VP, U32, C.c_char_p]); stop = x.fn('NET_DVR_StopDownload', [I32])
    dstate = x.fn('NET_DVR_GetDownloadState', [I32, C.POINTER(U32)])
    target = x.workdir / 'download.bin'
    dtypes = []
    x.device.default = None
    for download_type in range(1, 70):
        x.prime(); handle = download(x.uid, download_type, buf(64, struct.pack('<I', 7)), 4, str(target).encode('mbcs'))
        error = None if handle >= 0 else x.error(); requests = x.requests(.2)
        if handle >= 0 or error != 17 or requests:
            dtypes.append({'type': download_type, 'handle_ok': handle >= 0, 'error': error, 'requests': requests[:1]})
        if handle >= 0:
            stop(handle)
    x.device.default = ACK
    payload = bytes(range(256)) * 8
    dflows = []
    for label, chunks in (('ack', [ACK, 2]), ('status13', [oracle.frame(1, 13)]), ('reply_body', [oracle.frame(1, 1, payload)]),
                          ('ack_len_raw', [ACK, struct.pack('!I', len(payload)), payload, 2])):
        x.device.handlers[0x11628b] = lambda p, d, c=chunks: list(c)
        handle = download(x.uid, 1, None, 0, str(target).encode('mbcs')); error = None if handle >= 0 else x.error()
        seq = []
        for _ in range(5):
            value = U32(0xAA); seq.append([dstate(handle, C.byref(value)), value.value]); time.sleep(.25)
        dflows.append({'case': label, 'handle_ok': handle >= 0, 'error': error, 'states': seq, 'stop': bool(stop(handle)) if handle >= 0 else None,
                       'file_bytes': target.stat().st_size if target.exists() else None, 'requests': x.requests()})
    return {'upload_seed': 'upload', 'upload_length': len(data), 'upload_name': name, 'upload_types': types, 'upload_streams': streams,
            'upload_names': names, 'upload_old_types': old, 'download_types': dtypes, 'download_flows': dflows}


class StdConfig(C.Structure):
    _fields_ = [('lpCondBuffer', VP), ('dwCondSize', U32), ('lpInBuffer', VP), ('dwInSize', U32), ('lpOutBuffer', VP), ('dwOutSize', U32),
                ('lpStatusBuffer', VP), ('dwStatusSize', U32), ('lpXmlBuffer', VP), ('dwXmlSize', U32), ('byDataType', C.c_ubyte), ('byRes', C.c_ubyte * 23)]


class StdControl(C.Structure):
    _fields_ = [('lpCondBuffer', VP), ('dwCondSize', U32), ('lpStatusBuffer', VP), ('dwStatusSize', U32), ('lpXmlBuffer', VP), ('dwXmlSize', U32),
                ('byDataType', C.c_ubyte), ('byRes', C.c_ubyte * 55)]


class StdAbility(C.Structure):
    _fields_ = [('lpCondBuffer', VP), ('dwCondSize', U32), ('lpOutBuffer', VP), ('dwOutSize', U32), ('lpStatusBuffer', VP), ('dwStatusSize', U32),
                ('dwRetSize', U32), ('byRes', C.c_ubyte * 32)]


XML = b'<?xml version="1.0" encoding="UTF-8"?><Synthetic version="2.0"><value>1</value></Synthetic>'


def tunnel(payload):
    return oracle.frame(1, 1, struct.pack('<3I', 12 + len(payload), 0, 1) + payload)


@case
def std(x):
    """Get/SetSTDConfig, STDControl, GetSTDAbility: call shape and XML data type."""
    keep = []

    def b(size, data=b'', fill=b'\0'):
        out = buf(size, data, fill); keep.append(out); return out

    get = x.fn('NET_DVR_GetSTDConfig', [I32, U32, C.POINTER(StdConfig)]); put = x.fn('NET_DVR_SetSTDConfig', [I32, U32, C.POINTER(StdConfig)])
    control = x.fn('NET_DVR_STDControl', [I32, U32, C.POINTER(StdControl)]); ability = x.fn('NET_DVR_GetSTDAbility', [I32, U32, C.POINTER(StdAbility)])
    result = {'sizes': {'NET_DVR_STD_CONFIG': C.sizeof(StdConfig), 'NET_DVR_STD_CONTROL': C.sizeof(StdControl), 'NET_DVR_STD_ABILITY': C.sizeof(StdAbility)}}

    def config(channel=1, cond=4, data_type=1, xml_size=4096, out_size=4096, in_data=b'', xml_data=b''):
        s = StdConfig()
        if cond:
            s.lpCondBuffer = C.cast(b(64, struct.pack('<I', channel)), VP); s.dwCondSize = cond
        s.lpOutBuffer = C.cast(b(max(out_size, 16), fill=b'\xee'), VP); s.dwOutSize = out_size
        s.lpStatusBuffer = C.cast(b(4096, fill=b'\xee'), VP); s.dwStatusSize = 4096
        if in_data:
            s.lpInBuffer = C.cast(b(len(in_data) + 16, in_data), VP); s.dwInSize = len(in_data)
        xml_buffer = b(max(xml_size, 16), xml_data, b'\xee' if not xml_data else b'\0')
        s.lpXmlBuffer = C.cast(xml_buffer, VP); s.dwXmlSize = xml_size; s.byDataType = data_type
        return s, xml_buffer

    rows = []
    x.device.handlers[0x117000] = lambda p, d: tunnel(XML)
    for command in (3728, 3727, 3295, 9309, 3285, 6200, 1):
        for channel in (1, 2):
            s, xml_buffer = config(channel)
            ok = get(x.uid, command, C.byref(s))
            rows.append({'api': 'get', 'command': command, 'channel': channel, 'data_type': 1, 'ok': bool(ok), 'error': None if ok else x.error(),
                         'xml_out': xml_buffer.raw[:len(XML) + 2].hex() if ok else None, 'requests': x.requests()})
    for data_type in (0, 2):
        s, xml_buffer = config(1, data_type=data_type)
        ok = get(x.uid, 3728, C.byref(s)); rows.append({'api': 'get', 'command': 3728, 'channel': 1, 'data_type': data_type, 'ok': bool(ok),
                                                       'error': None if ok else x.error(), 'requests': x.requests()})
    s, _ = config(1, xml_size=10); ok = get(x.uid, 3728, C.byref(s))
    rows.append({'api': 'get', 'command': 3728, 'case': 'xml_buffer_10', 'ok': bool(ok), 'error': None if ok else x.error(), 'requests': x.requests()})
    for label, reply in (('status13', oracle.frame(1, 13)), ('empty', oracle.frame(1, 1)), ('close', None)):
        x.device.handlers[0x117000] = lambda p, d, r=reply: r
        s, _ = config(1); ok = get(x.uid, 3728, C.byref(s))
        rows.append({'api': 'get', 'command': 3728, 'case': label, 'ok': bool(ok), 'error': None if ok else x.error(), 'requests': x.requests()})
    x.device.handlers[0x117001] = lambda p, d: tunnel(b'<ResponseStatus><statusCode>1</statusCode></ResponseStatus>')
    for command, xml_data, xml_size in ((3729, XML, len(XML)), (3729, XML, 4096), (3296, XML, len(XML))):
        s, _ = config(1, xml_size=xml_size, xml_data=xml_data); ok = put(x.uid, command, C.byref(s))
        rows.append({'api': 'set', 'command': command, 'xml_size': xml_size, 'data_type': 1, 'ok': bool(ok), 'error': None if ok else x.error(), 'requests': x.requests()})
    s, _ = config(1, data_type=0, in_data=struct.pack('<I', 284) + bytes(280)); ok = put(x.uid, 3729, C.byref(s))
    rows.append({'api': 'set', 'command': 3729, 'data_type': 0, 'ok': bool(ok), 'error': None if ok else x.error(), 'requests': x.requests()})
    for command in (3727, 3297, 9309, 1):
        a = StdAbility(); a.lpCondBuffer = C.cast(b(64, struct.pack('<I', 1)), VP); a.dwCondSize = 4
        out = b(4096, fill=b'\xee'); a.lpOutBuffer = C.cast(out, VP); a.dwOutSize = 4096
        a.lpStatusBuffer = C.cast(b(4096), VP); a.dwStatusSize = 4096
        x.device.handlers[0x117000] = lambda p, d: tunnel(XML)
        ok = ability(x.uid, command, C.byref(a))
        rows.append({'api': 'ability', 'command': command, 'ok': bool(ok), 'error': None if ok else x.error(), 'ret_size': a.dwRetSize,
                     'out': out.raw[:len(XML) + 2].hex() if ok else None, 'requests': x.requests()})
    for command in (3424, 3630, 4002, 1):
        c = StdControl(); c.lpCondBuffer = C.cast(b(64, struct.pack('<I', 1)), VP); c.dwCondSize = 4
        c.lpStatusBuffer = C.cast(b(4096), VP); c.dwStatusSize = 4096; c.lpXmlBuffer = C.cast(b(4096, XML), VP); c.dwXmlSize = len(XML); c.byDataType = 1
        ok = control(x.uid, command, C.byref(c))
        rows.append({'api': 'control', 'command': command, 'ok': bool(ok), 'error': None if ok else x.error(), 'requests': x.requests()})
    result['rows'] = rows
    return result



@case
def std_channels(x):
    """Channel placement of every dwCommand answered by the STD scan (journal of std_scan)."""
    journal = Path(os.environ.get('FN_STD_JOURNAL', Path(tempfile.gettempdir()) / 'fn_std_scan.jsonl'))
    commands = sorted({json.loads(line)['command'] for line in journal.read_text(encoding='utf-8').splitlines()
                       if json.loads(line).get('hits') and 'crash' not in json.loads(line)['hits']})
    x.device.handlers[0x117000] = lambda p, d: tunnel(XML)
    x.device.handlers[0x117001] = lambda p, d: tunnel(b'')
    keep = []
    get = x.fn('NET_DVR_GetSTDConfig', [I32, U32, C.POINTER(StdConfig)])
    control = x.fn('NET_DVR_STDControl', [I32, U32, C.POINTER(StdControl)])
    table = {}
    for command in commands:
        lines = {}
        for channel in (1, 2, 37):
            cond = buf(64, struct.pack('<I', channel)); xml = buf(4096, XML); out = buf(4096); status = buf(4096); keep[:] = [cond, xml, out, status]
            s = StdConfig(); s.lpCondBuffer = C.cast(cond, VP); s.dwCondSize = 4; s.lpOutBuffer = C.cast(out, VP); s.dwOutSize = 4096
            s.lpStatusBuffer = C.cast(status, VP); s.dwStatusSize = 4096; s.lpXmlBuffer = C.cast(xml, VP); s.dwXmlSize = 4096; s.byDataType = 1
            ok = get(x.uid, command, C.byref(s)); requests = x.requests(0)
            if not requests:
                c = StdControl(); c.lpCondBuffer = C.cast(cond, VP); c.dwCondSize = 4; c.lpStatusBuffer = C.cast(status, VP); c.dwStatusSize = 4096
                c.lpXmlBuffer = C.cast(xml, VP); c.dwXmlSize = len(XML); c.byDataType = 1
                control(x.uid, command, C.byref(c)); requests = x.requests(0)
            lines[channel] = [{'command': r['command'], 'family': r['family'], 'channel_be16': r['channel_be16'], 'tail': r['tail']} for r in requests]
        table[str(command)] = lines
    no_condition = {}
    for command in commands[:40]:
        out = buf(4096); xml = buf(4096); status = buf(4096); keep[:] = [out, xml, status]
        s = StdConfig(); s.lpOutBuffer = C.cast(out, VP); s.dwOutSize = 4096; s.lpStatusBuffer = C.cast(status, VP); s.dwStatusSize = 4096
        s.lpXmlBuffer = C.cast(xml, VP); s.dwXmlSize = 4096; s.byDataType = 1
        ok = get(x.uid, command, C.byref(s)); no_condition[str(command)] = {'ok': bool(ok), 'error': None if ok else x.error(), 'requests': len(x.requests(0))}
    return {'table': table, 'without_condition': no_condition}


def std_scan_worker(args):
    """Child: scan dwCommand values of one STD function, journal each hit, resume after a crash."""
    journal = Path(args.journal)
    done = set()
    if journal.is_file():
        for line in journal.read_text(encoding='utf-8').splitlines():
            item = json.loads(line); done.add(item['command'])
    start = max(done) + 1 if done else args.scan_from
    bench_args = argparse.Namespace(sdk_dir=args.sdk_dir)
    oracle.FakeDevice = RawDevice
    with tempfile.TemporaryDirectory() as workdir, oracle.bench(bench_args) as (sdk, device, uid):
        x = Ctx(sdk, device, uid, workdir)
        device.handlers[0x117000] = lambda p, d: tunnel(XML)
        device.handlers[0x117001] = lambda p, d: tunnel(b'')
        keep = [buf(64, struct.pack('<I', 1)), buf(65536), buf(4096), buf(65536, XML)]
        get = x.fn('NET_DVR_GetSTDConfig', [I32, U32, C.POINTER(StdConfig)]); ability = x.fn('NET_DVR_GetSTDAbility', [I32, U32, C.POINTER(StdAbility)])
        put = x.fn('NET_DVR_SetSTDConfig', [I32, U32, C.POINTER(StdConfig)]); control = x.fn('NET_DVR_STDControl', [I32, U32, C.POINTER(StdControl)])
        with journal.open('a', encoding='utf-8') as out:
            for command in range(start, args.scan_to):
                out.write(json.dumps({'command': command, 'started': True}) + '\n'); out.flush()
                hits = {}
                for name, function, structure in (('get', get, StdConfig), ('set', put, StdConfig), ('control', control, StdControl), ('ability', ability, StdAbility)):
                    s = structure()
                    s.lpCondBuffer = C.cast(keep[0], VP); s.dwCondSize = 4
                    s.lpStatusBuffer = C.cast(keep[2], VP); s.dwStatusSize = 4096
                    if structure is StdAbility:
                        s.lpOutBuffer = C.cast(keep[1], VP); s.dwOutSize = 65536
                    else:
                        s.lpXmlBuffer = C.cast(keep[3], VP); s.dwXmlSize = len(XML); s.byDataType = 1
                        if structure is StdConfig:
                            s.lpOutBuffer = C.cast(keep[1], VP); s.dwOutSize = 65536
                    ok = function(uid, command, C.byref(s)); error = None if ok else sdk.last_error()
                    requests = [describe(p) for p in device.take() if struct.unpack_from('!I', p, 12)[0] not in OTHER]
                    if ok or error != 17 or requests:
                        hits[name] = {'ok': bool(ok), 'error': error, 'requests': requests}
                out.write(json.dumps({'command': command, 'hits': hits}) + '\n'); out.flush()
    return 0


def std_scan(args):
    """Parent: run the STD scan, restarting after a crash and skipping the crashing value."""
    journal = Path(args.journal or (Path(tempfile.gettempdir()) / 'fn_std_scan.jsonl'))
    crashed = []
    for _ in range(200):
        command = [sys.executable, '-W', 'ignore', __file__, 'std-scan-worker', '--sdk-dir', args.sdk_dir, '--journal', str(journal),
                   '--scan-from', str(args.scan_from), '--scan-to', str(args.scan_to)]
        process = subprocess.run(command, capture_output=True, text=True)
        lines = journal.read_text(encoding='utf-8').splitlines() if journal.is_file() else []
        last = json.loads(lines[-1]) if lines else None
        if process.returncode == 0:
            break
        if not (last and last.get('started')):
            # Not a crash inside a scanned value (e.g. the bench login was refused).
            raise SystemExit('std_scan not captured: %s' % process.stderr[-300:].strip())
        crashed.append(last['command'])
        with journal.open('a', encoding='utf-8') as out:
            out.write(json.dumps({'command': last['command'], 'hits': {'crash': True}}) + '\n')
    table = {}
    for line in journal.read_text(encoding='utf-8').splitlines():
        item = json.loads(line)
        if 'hits' in item and item['hits']:
            table[str(item['command'])] = item['hits']
    return {'scan_from': args.scan_from, 'scan_to': args.scan_to, 'crashed': crashed, 'table': table}


@case
def sadp_and_activate(x):
    """GetSadpInfoList reply sizes, UpdateSadpInfo, ActivateDevice request."""
    result = {}
    listing = x.fn('NET_DVR_GetSadpInfoList', [I32, VP])
    out = buf(1 << 21)
    rows = []
    for count in (0, 1, 2):
        for extra in range(0, 1200, 4):
            body = struct.pack('!I', count) + bytes(extra)
            x.device.handlers[0x1110e6] = lambda p, d, b=body: oracle.frame(1, 1, b)
            ok = listing(x.uid, out)
            if ok:
                rows.append({'count_word': count, 'extra': extra, 'ok': True})
    for size in (0, 2, 4, 6, 8):
        body = bytes(size)
        x.device.handlers[0x1110e6] = lambda p, d, b=body: oracle.frame(1, 1, b)
        ok = listing(x.uid, out); rows.append({'body_len': size, 'ok': bool(ok), 'error': None if ok else x.error()})
    result['sadp_list'] = {'requests': x.requests()[:1], 'rows': rows}
    update = x.fn('NET_DVR_UpdateSadpInfo', [I32, VP, VP])
    rows = []
    for size in (0, 4, 16, 64):
        x.prime(); ok = update(x.uid, buf(4096, struct.pack('<I', size)), buf(4096, struct.pack('<I', size)))
        rows.append({'dwSize': size, 'ok': bool(ok), 'error': None if ok else x.error(), 'requests': x.requests()})
    result['sadp_update'] = rows
    activate = x.fn('NET_DVR_ActivateDevice', [C.c_char_p, U16, VP])
    rows = []
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import padding
    challenge = b'0123456789abcdef'

    def first(packet, device):
        for start in range(32, len(packet) - 2):
            if packet[start] != 0x30:
                continue
            try:
                key = serialization.load_der_public_key(packet[start:])
            except ValueError:
                continue
            return oracle.frame(1, 1, key.encrypt(challenge, padding.PKCS1v15()))
        return ACK

    for label, handler, password in (('ack', None, b'Synthetic-Only1'), ('challenge', first, b'Synthetic-Only1'), ('challenge_long', first, b'Synthetic-Only-Password-1'),
                                     ('status13', lambda p, d: oracle.frame(1, 13), b'Synthetic-Only1')):
        x.device.handlers.clear()
        if handler:
            x.device.handlers[0x117100] = handler
        config = struct.pack('<I', 128) + password.ljust(16, b'\0')[:16] + bytes(108)
        ok = activate(b'127.0.0.1', x.device.port, buf(1024, config)); error = None if ok else x.error()
        time.sleep(.05)
        packets = [p for p in x.device.take() if struct.unpack_from('!I', p, 12)[0] not in OTHER]
        requests = [dict(describe(p), auth_word=struct.unpack_from('!I', p, 8)[0], header16_24=p[16:24].hex()) for p in packets]
        for item in requests:
            tail = bytes.fromhex(item['tail']) if isinstance(item['tail'], str) else b''
            if tail.startswith(b'\x30\x81'):
                item['tail'] = {'rsa_public_key_der': True, 'len': len(tail)}
        rows.append({'case': label, 'password': password.decode(), 'ok': bool(ok), 'error': error, 'requests': requests})
    for size in (0, 127, 129):
        x.prime(); ok = activate(b'127.0.0.1', x.device.port, buf(1024, struct.pack('<I', size)))
        rows.append({'case': 'dwSize %d' % size, 'ok': bool(ok), 'error': None if ok else x.error(), 'requests': x.requests()})
    result['activate'] = {'challenge': challenge.decode(), 'rows': rows}
    return result


@case
def format_and_alarm(x):
    """FormatDisk_V50 argument scan, GetFormatProgress after FormatDisk, Get/SetAlarmSubscribe."""
    result = {}
    fmt = x.fn('NET_DVR_FormatDisk', [I32, I32]); progress = x.fn('NET_DVR_GetFormatProgress', [I32, C.POINTER(I32), C.POINTER(I32), C.POINTER(I32)])
    close = x.fn('NET_DVR_CloseFormatHandle', [I32])
    rows = []
    for label, chunks in (('ack', [ACK]), ('ack_frame', [ACK, oracle.frame(1, 1, struct.pack('!3I', 1, 50, 0))]),
                          ('ack_words', [ACK, struct.pack('!3I', 1, 50, 0)]), ('ack_blocks', [ACK, oracle.block(1, struct.pack('!3I', 1, 50, 0))]),
                          ('status13', [oracle.frame(1, 13)])):
        x.device.handlers[0x30c00] = lambda p, d, c=chunks: list(c) + [1.5]
        handle = fmt(x.uid, 0); error = None if handle >= 0 else x.error()
        seq = []
        for _ in range(4):
            a, b, c = I32(-7), I32(-7), I32(-7); ok = progress(handle, C.byref(a), C.byref(b), C.byref(c)); seq.append([bool(ok), a.value, b.value, c.value]); time.sleep(.3)
        rows.append({'case': label, 'handle_ok': handle >= 0, 'error': error, 'progress': seq, 'close': bool(close(handle)) if handle >= 0 else None,
                     'requests': x.requests()})
    result['format_progress'] = rows

    class Setup(C.Structure):
        _fields_ = [('dwSize', U32), ('byLevel', C.c_ubyte), ('byAlarmInfoType', C.c_ubyte), ('byRetAlarmTypeV40', C.c_ubyte), ('byRetDevInfoVersion', C.c_ubyte),
                    ('byRetVQDAlarmType', C.c_ubyte), ('byFaceAlarmDetection', C.c_ubyte), ('bySupport', C.c_ubyte), ('byBrokenNetHttp', C.c_ubyte),
                    ('wTaskNo', U16), ('byDeployType', C.c_ubyte), ('bySubScription', C.c_ubyte), ('byRes1', C.c_ubyte * 2), ('byAlarmTypeURL', C.c_ubyte),
                    ('byCustomCtrl', C.c_ubyte)]
    setup = x.fn('NET_DVR_SetupAlarmChan_V41', [I32, C.POINTER(Setup)]); close_alarm = x.fn('NET_DVR_CloseAlarmChan_V30', [I32])
    get = x.fn('NET_DVR_GetAlarmSubscribe', [I32, VP, U32]); put = x.fn('NET_DVR_SetAlarmSubscribe', [I32, VP, U32])
    rows = []
    xml = b'<SubscribeEvent version="2.0"><eventMode>all</eventMode></SubscribeEvent>'
    for subscription in (0, 1):
        s = Setup(); s.dwSize = C.sizeof(Setup); s.bySubScription = subscription
        handle = setup(x.uid, C.byref(s)); setup_requests = x.requests()
        ok = get(handle, buf(4096), 4096); get_row = {'ok': bool(ok), 'error': None if ok else x.error(), 'requests': x.requests()}
        ok = put(handle, buf(4096, xml), len(xml)); put_row = {'ok': bool(ok), 'error': None if ok else x.error(), 'requests': x.requests()}
        rows.append({'bySubScription': subscription, 'handle_ok': handle >= 0, 'setup_requests': setup_requests, 'get': get_row, 'set': put_row})
        if handle >= 0:
            close_alarm(handle)
    x.prime(); rows.append({'case': 'bad_handle', 'ok': bool(get(77, buf(64), 64)), 'error': x.error()})
    result['alarm_subscribe'] = {'setup_size': C.sizeof(Setup), 'rows': rows}
    return result


@case
def format_v50(x):
    """FormatDisk_V50(lUserID, NET_DVR_FORMAT_HDD*): byte map of the structure into the 0x30c00 tail.

    The second argument is the structure pointer: a nonzero value passed there as a 'disk
    number' is dereferenced (access violations at value + 4 in the exploration run); NULL -> 17.
    """
    v50 = x.fn('NET_DVR_FormatDisk_V50', [I32, VP]); close = x.fn('NET_DVR_CloseFormatHandle', [I32])
    x.device.handlers[0x30c00] = lambda p, d: [ACK, .5]
    rows = []
    x.prime(); handle = v50(x.uid, None)
    rows.append({'case': 'null', 'handle_ok': handle >= 0, 'error': x.error(), 'requests': x.requests()})
    structures = [('zero', bytes(64))]
    for position in range(0, 64):
        body = bytearray(64); body[position] = 0x05; structures.append(('byte%d' % position, bytes(body)))
    for value in (1, 2, 33, 0xFF, 0x100, 0xFFFF, 0x10000, 0xFFFFFFFF):
        structures.append(('disk%d' % value, struct.pack('<II', 0, value) + bytes(56)))
    for seed in range(3):
        structures.append(('random%d' % seed, random.Random('format%d' % seed).randbytes(64)))
    for label, body in structures:
        handle = v50(x.uid, buf(4096, body)); error = None if handle >= 0 else x.error()
        rows.append({'case': label, 'structure': body.hex(), 'handle_ok': handle >= 0, 'error': error, 'requests': x.requests(.1)})
        if handle >= 0:
            close(handle)
    return {'rows': rows}


@case
def format_flow(x):
    """FormatDisk / FormatDisk_V50 progress stream: blocks after the ACK read by GetFormatProgress."""
    fmt = x.fn('NET_DVR_FormatDisk', [I32, I32]); v50 = x.fn('NET_DVR_FormatDisk_V50', [I32, VP])
    progress = x.fn('NET_DVR_GetFormatProgress', [I32, C.POINTER(I32), C.POINTER(I32), C.POINTER(I32)])
    close = x.fn('NET_DVR_CloseFormatHandle', [I32])
    P = struct.pack
    scripts = {'ack_only': [ACK, 1.2], 'close': [ACK, .2, None]}
    for kind in list(range(0, 33)) + [1000, 1002]:
        scripts['kind%d' % kind] = [ACK, oracle.block(kind, P('!3I', 0, 50, 0)), 1.2]
    scripts.update({
        'k28_disk3_pos70_extra': [ACK, oracle.block(28, P('!3I', 3, 70, 9)), 1.2],
        'k28_8': [ACK, oracle.block(28, P('!2I', 3, 70)), 1.2],
        'k28_16': [ACK, oracle.block(28, P('!4I', 3, 70, 9, 11)), 1.2],
        'k28_4': [ACK, oracle.block(28, P('!I', 3)), 1.2],
        'k28_0': [ACK, oracle.block(28), 1.2],
        'k28_le': [ACK, oracle.block(28, P('<2I', 3, 70)), 1.2],
        'k28_all_disks': [ACK, oracle.block(28, P('!2I', 0xFFFFFFFF, 250)), 1.2],
        'sequence': [ACK, oracle.block(28, P('!2I', 1, 10)), .4, oracle.block(28, P('!2I', 2, 60)), .4, oracle.block(29), 1.0],
        'k29_payload': [ACK, oracle.block(29, P('!3I', 5, 33, 7)), 1.2],
        'k29_then_k28': [ACK, oracle.block(29), .3, oracle.block(28, P('!2I', 1, 10)), 1.0],
        'k28_then_close': [ACK, oracle.block(28, P('!2I', 1, 10)), .3, None],
        'status13': [oracle.frame(1, 13)],
    })

    def poll(handle):
        seq = []
        for _ in range(4):
            a, b, c = I32(-7), I32(-7), I32(-7); ok = progress(handle, C.byref(a), C.byref(b), C.byref(c)); seq.append([bool(ok), a.value, b.value, c.value]); time.sleep(.3)
        return seq

    rows = []
    for label, chunks in scripts.items():
        x.device.handlers[0x30c00] = lambda p, d, c=chunks: list(c)
        handle = fmt(x.uid, 0); error = None if handle >= 0 else x.error()
        seq = poll(handle)
        rows.append({'case': label, 'script': [c.hex() if isinstance(c, bytes) else c for c in chunks], 'handle_ok': handle >= 0, 'error': error,
                     'progress': seq, 'close': bool(close(handle)) if handle >= 0 else None, 'requests': x.requests()})
    x.device.handlers[0x30c00] = lambda p, d: [ACK, oracle.block(28, P('!2I', 2, 40)), .3, oracle.block(29), 1.0]
    handle = v50(x.uid, buf(4096, struct.pack('<II', 0, 2) + bytes(56)))
    seq = poll(handle)
    rows.append({'case': 'v50_sequence', 'handle_ok': handle >= 0, 'progress': seq, 'close': bool(close(handle)) if handle >= 0 else None, 'requests': x.requests()})
    x.prime(); a = I32(); ok = progress(77, C.byref(a), C.byref(a), C.byref(a))
    rows.append({'case': 'bad_handle', 'ok': bool(ok), 'error': x.error()})
    return {'rows': rows}


DOWNLOAD_DATA = bytes((index * 13 + 7) & 255 for index in range(3000))


@case
def download_flow(x):
    """StartDownload/GetDownloadState/StopDownload data flow (type 1, wire 0x11628b).

    Not run here: an empty start reply followed by a data block (the SDK divides by the total
    size; the process ended with STATUS_INTEGER_DIVIDE_BY_ZERO in the exploration run).
    """
    download = x.fn('NET_DVR_StartDownload', [I32, U32, VP, U32, C.c_char_p]); stop = x.fn('NET_DVR_StopDownload', [I32])
    dstate = x.fn('NET_DVR_GetDownloadState', [I32, C.POINTER(U32)])
    data = DOWNLOAD_DATA
    pieces = [oracle.block(20, data[i:i + 1024]) for i in range(0, len(data), 1024)]
    head = oracle.frame(1, 1, struct.pack('!I', len(data)))
    scripts = {'size_only': [head, 1.2], 'data_no_end': [head] + pieces + [1.2], 'data_le_size': [oracle.frame(1, 1, struct.pack('<I', len(data)))] + pieces + [1.2],
               'size_twice': [oracle.frame(1, 1, struct.pack('!II', len(data), len(data)))] + pieces + [1.2],
               'short_total': [oracle.frame(1, 1, struct.pack('!I', 2000))] + pieces + [1.2], 'long_total': [oracle.frame(1, 1, struct.pack('!I', 6000))] + pieces + [1.2],
               'long_total_close': [oracle.frame(1, 1, struct.pack('!I', 6000))] + pieces + [.3, None], 'close_after_data': [head] + pieces + [.3, None],
               'empty_data_block': [head, oracle.block(20)] + pieces + [1.2], 'other_kind_first': [head, oracle.block(3)] + pieces + [1.2],
               'ack_then_kind19': [ACK, oracle.block(19, struct.pack('!I', len(data)))] + pieces + [1.2],
               'rounding_7': [oracle.frame(1, 1, struct.pack('!I', 7)), oracle.block(20, b'ab'), 1.2],
               'body_512': [oracle.frame(1, 1, struct.pack('!I', len(data)) + bytes(508))] + pieces + [oracle.block(21), 1.2],
               'body_1024': [oracle.frame(1, 1, struct.pack('!I', len(data)) + bytes(1020))], 'status13': [oracle.frame(1, 13)],
               'status0': [oracle.frame(1, 0)]}
    for kind in (0, 1, 2, 3, 5, 19, 21, 22, 23, 24, 25, 26, 27, 1000, 1003):
        scripts['end%d' % kind] = [head] + pieces + [oracle.block(kind), 1.2]
    scripts['end26_then_21'] = [head] + pieces + [oracle.block(26), .2, oracle.block(21), 1.2]
    scripts['end21_payload'] = [head] + pieces + [oracle.block(21, b'tail'), 1.2]
    rows = []
    for label, chunks in scripts.items():
        target = x.workdir / ('download_%s.bin' % label)
        x.device.handlers[0x11628b] = lambda p, d, c=chunks: list(c)
        handle = download(x.uid, 1, None, 0, str(target).encode('mbcs')); error = None if handle >= 0 else x.error()
        seq = []
        for _ in range(5):
            value = U32(0xAA); seq.append([dstate(handle, C.byref(value)), value.value]); time.sleep(.3)
        stopped = bool(stop(handle)) if handle >= 0 else None
        written = target.read_bytes() if target.exists() else None
        rows.append({'case': label, 'script': [c.hex() if isinstance(c, bytes) else c for c in chunks], 'handle_ok': handle >= 0, 'error': error,
                     'states': seq, 'stop': stopped, 'file': None if written is None else {'len': len(written), 'sha256': sha(written)},
                     'requests': x.requests()})
    x.prime(); value = U32(); rows.append({'case': 'bad_handle', 'state': dstate(77, C.byref(value)), 'error': x.error()})
    return {'data_sha256': sha(data), 'data_len': len(data), 'rows': rows}


@case
def download_type_flows(x):
    """The type-1 data flow (BE32 total, type-20 blocks, end 21/22) replayed on every StartDownload type."""
    from localcamhub_app.cameras.hikvision.camera_native_fn_layouts import DOWNLOAD_TYPES
    download = x.fn('NET_DVR_StartDownload', [I32, U32, VP, U32, C.c_char_p]); stop = x.fn('NET_DVR_StopDownload', [I32])
    dstate = x.fn('NET_DVR_GetDownloadState', [I32, C.POINTER(U32)])
    data = DOWNLOAD_DATA
    pieces = [oracle.block(20, data[i:i + 1024]) for i in range(0, len(data), 1024)]
    head = oracle.frame(1, 1, struct.pack('!I', len(data)))
    rows = []
    for download_type, (command, _form) in sorted(DOWNLOAD_TYPES.items()):
        for end in (21, 22):
            target = x.workdir / ('type%d_%d.bin' % (download_type, end))
            x.device.handlers.clear(); x.device.handlers[command] = lambda p, d, e=end: [head] + pieces + [oracle.block(e), 1.0]
            handle = download(x.uid, download_type, buf(64, struct.pack('<I', 7)), 4, str(target).encode('mbcs'))
            error = None if handle >= 0 else x.error()
            seq = []
            for _ in range(3):
                time.sleep(.3); value = U32(0xAA); seq.append([dstate(handle, C.byref(value)), value.value])
            stopped = bool(stop(handle)) if handle >= 0 else None
            written = target.read_bytes() if target.exists() else None
            rows.append({'type': download_type, 'end': end, 'handle_ok': handle >= 0, 'error': error, 'states': seq, 'stop': stopped,
                         'file': None if written is None else {'len': len(written), 'sha256': sha(written)}, 'requests': x.requests()[:2]})
    return {'data_sha256': sha(data), 'rows': rows}


# dwCommand values for which NET_DVR_RemoteControl answered differently from 17 in a full scan
# 0..65535 (input 1024 bytes, first DWORD 1024, device default ACK; exploration 2026-11-27).
REMOTE_CONTROL_HITS = (1750, 1782, 2043, 3213, 3223, 3230, 3402, 4175, 5087, 5088, 6106, 6138, 6139, 6213, 6371, 6372,
                       7000, 9016, 9019, 9032, 9044, 9075, 9205, 20004, 20005, 23000)


@case
def remote_control_maps(x):
    """NET_DVR_RemoteControl: per command the accepted input lengths, the wire command and the
    byte map input structure -> request tail (index patterns, checked on random/0xFF bodies),
    and the result of a few reply shapes. Loopback only; the commands' meaning is unknown."""
    remote = x.fn('NET_DVR_RemoteControl', [I32, U32, VP, U32])

    def call(command, body, length):
        x.prime(); ok = remote(x.uid, command, buf(4096, body), length); error = None if ok else x.error()
        return bool(ok), error, x.requests(.01)

    rows = []
    for command in REMOTE_CONTROL_HITS:
        row = {'command': command}
        lengths = {}
        for length in list(range(0, 1025, 4)) + [2, 6, 1023, 1026, 2048]:
            ok, error, requests = call(command, struct.pack('<I', length) if length >= 4 else b'', length)
            lengths[length] = [ok, error, len(requests)]
        row['lengths'] = lengths
        accepted = sorted(n for n, (ok, _e, _r) in lengths.items() if ok)
        row['size0_at_1024'] = list(call(command, b'', 1024)[:2])
        if not accepted:
            rows.append(row); continue
        row['min_length'] = accepted[0]
        # learn on one accepted length: the only one for fixed-size commands, else 1024
        size = accepted[0] if len(accepted) == 1 else 1024
        row['learn_length'] = size
        row['dwsize_zero_accepted'] = call(command, bytes(size), size)[0]
        ok, error, requests = call(command, struct.pack('<I', size) if size >= 4 else b'', size)
        row['request'] = requests[0] if requests else None
        if requests:
            keep = b'' if row['dwsize_zero_accepted'] else struct.pack('<I', size)

            def run(body, command=command, size=size):
                ok, _error, requests = call(command, bytes(body), size)
                return bytes.fromhex(requests[0]['tail']) if ok and len(requests) == 1 and isinstance(requests[0]['tail'], str) else None

            import maintenance_sdk_capture as mcap
            patterns = mcap.index_patterns(size, 'remote%d' % command, keep)
            outputs = [run(p) for p in patterns]
            if all(out is not None for out in outputs) and len({len(out) for out in outputs}) == 1:
                out_size = len(outputs[0])
                segments, unmapped = mcap.infer(patterns, outputs, out_size)
                checks = []
                rng = random.Random('remote-check%d' % command)
                for body in (keep + bytes(size - len(keep)), keep + b'\xff' * (size - len(keep)), keep + rng.randbytes(size - len(keep)),
                             keep + rng.randbytes(size - len(keep))):
                    ok, _error, requests = call(command, body, size)
                    single = ok and len(requests) == 1 and isinstance(requests[0]['tail'], str)
                    checks.append({'body': body.hex(), 'tail': requests[0]['tail'] if single else None,
                                   'family': requests[0]['family'] if single else None, 'channel_be16': requests[0]['channel_be16'] if single else None})
                # does the SDK read the structure beyond the declared length? (random buffer, length 0 when accepted)
                beyond = None
                if accepted[0] == 0 and size > 0:
                    body = rng.randbytes(size)
                    ok, _error, requests = call(command, body, 0)
                    beyond = {'body': body.hex(), 'ok': ok, 'tail': requests[0]['tail'] if ok and len(requests) == 1 else None}
                row['map'] = {'size': size, 'out_size': out_size, 'segments': segments, 'unmapped': unmapped, 'checks': checks, 'length0': beyond}
            else:
                row['map'] = {'result': 'pattern_rejected'}
            replies = {}
            body = struct.pack('<I', size) + bytes(size - 4) if size >= 4 else b''
            for label, reply in (('status13', oracle.frame(1, 13)), ('status0', oracle.frame(1, 0)), ('status2', oracle.frame(1, 2)),
                                 ('body', oracle.frame(1, 1, b'\0' * 8)), ('close', None)):
                x.device.handlers[row['request']['command']] = lambda p, d, r=reply: r
                replies[label] = list(call(command, body, size)[:2])
            x.device.handlers.pop(row['request']['command'], None)
            row['replies'] = replies
        rows.append(row)
    return {'rows': rows}


@case
def upload_send(x):
    """UploadSend(lUploadHandle, NET_DVR_SEND_PARAM_IN*, out*) on UploadFile_V40 handles and
    GetUploadResult(handle, out, size): raw bytes streamed after the start ACK, byte map of the
    parameter structure, the result buffer threshold and content."""
    from localcamhub_app.cameras.hikvision.camera_native_fn_layouts import UPLOAD_TYPES
    up40 = x.fn('NET_DVR_UploadFile_V40', [I32, U32, VP, U32, C.c_char_p, VP, U32]); close = x.fn('NET_DVR_UploadClose', [I32])
    send = x.fn('NET_DVR_UploadSend', [I32, VP, VP]); result_fn = x.fn('NET_DVR_GetUploadResult', [I32, VP, U32])
    state = x.fn('NET_DVR_GetUploadState', [I32, C.POINTER(U32)])
    path = x.workdir / 'up.bin'; path.write_bytes(random.Random('upload').randbytes(3000))
    payload = random.Random('upload-send').randbytes(1000)
    data = buf(4096, payload)

    def session(upload_type, params, after=None, result_sizes=()):
        command = UPLOAD_TYPES[upload_type][0]
        x.device.handlers.clear(); x.device.raw.clear()
        x.device.handlers[command] = lambda p, d: Raw([ACK], idle=1.2, after=after or [])
        handle = up40(x.uid, upload_type, buf(64, struct.pack('<I', 1)), 4, str(path).encode('mbcs'), buf(4096), 4096)
        row = {'type': upload_type, 'handle_ok': handle >= 0}
        if handle < 0:
            row['error'] = x.error(); return row
        sends = []
        for param in params:
            x.prime(); ok = send(handle, buf(4096, param), buf(4096, fill=b'\xee')); sends.append([bool(ok), None if ok else x.error()])
        time.sleep(1.6)
        value = U32(0xAA); row['state'] = [state(handle, C.byref(value)), value.value]
        results = []
        for size in result_sizes:
            out = buf(8192, fill=b'\xee'); x.prime(); ok = result_fn(handle, out, size)
            results.append({'size': size, 'ok': bool(ok), 'error': None if ok else x.error(), 'out': blob(out.raw[:max(size, 64) + 64]) if ok else None})
        close(handle)
        row.update(sends=sends, results=results, raw=[{'command': c, 'stream': blob(r)} for c, r in x.device.raw])
        x.requests(.1)
        return row

    def param(length=len(payload), extra=b''):
        body = bytearray(512)
        struct.pack_into('<Q', body, 0, C.addressof(data)); struct.pack_into('<I', body, 8, length)
        body[12:12 + len(extra)] = extra
        return bytes(body)

    rows = []
    for upload_type in sorted(UPLOAD_TYPES):
        rows.append(session(upload_type, [param()]))
    result = {'payload_seed': 'upload-send', 'payload_length': len(payload), 'types': rows}
    perturb = []
    for offset in range(12, 128, 4):
        extra = bytearray(offset - 12 + 4); extra[-4:] = struct.pack('<I', 0x11223344)
        perturb.append({'offset': offset, 'row': session(7, [param(extra=bytes(extra))])})
    result['perturb_type7'] = perturb
    result['lengths_type7'] = [session(7, [param(length=n)]) for n in (0, 1, 100, 1000)]
    result['two_sends_type7'] = session(7, [param(), param(length=500)])
    result['result_sizes'] = session(3, [], after=[oracle.block(1, b'RESULT-PAYLOAD')],
                                     result_sizes=list(range(0, 1100, 4)) + list(range(380, 390)) + list(range(494, 502)) + [4096])
    result['result_after_b2'] = session(3, [], after=[oracle.block(2)], result_sizes=[384, 500])
    result['result_no_end'] = session(3, [], result_sizes=[384, 500])
    return result


@case
def upload_legacy(x):
    """Legacy NET_DVR_UploadFile(lUserID, dwType, sFileName): local result per type for several
    file contents, then type 25 (the only one that sends) with scripted replies and end blocks."""
    up = x.fn('NET_DVR_UploadFile', [I32, U32, C.c_char_p]); close = x.fn('NET_DVR_UploadClose', [I32])
    state = x.fn('NET_DVR_GetUploadState', [I32, C.POINTER(U32)])
    contents = {'random': random.Random('upload').randbytes(3000), 'xml': b'<?xml version="1.0" encoding="UTF-8"?><a>1</a>',
                'jpeg': b'\xff\xd8\xff\xe0' + bytes(100) + b'\xff\xd9', 'empty': b''}
    local = {}
    x.device.default = None
    for label, data in contents.items():
        path = x.workdir / ('legacy_%s.bin' % label); path.write_bytes(data)
        results = {}
        for upload_type in range(0, 64):
            x.prime(); handle = up(x.uid, upload_type, str(path).encode('mbcs')); error = None if handle >= 0 else x.error()
            requests = x.requests(.03)
            if handle >= 0:
                close(handle)
            results[upload_type] = [handle >= 0, error, [r['command'] for r in requests]]
        local[label] = results
    x.device.default = ACK
    path = x.workdir / 'legacy_random.bin'
    x.prime(); result = {'local': local, 'missing_file': [up(x.uid, 25, b'C:\\missing\\nothing.bin'), x.error()]}
    flows = []
    for label, chunks in (('ack', [ACK]), ('ack_b1', [ACK, .2, oracle.block(1)]), ('ack_b2', [ACK, .2, oracle.block(2)]),
                          ('ack_b1_payload', [ACK, .2, oracle.block(1, b'RESULT')]), ('status13', [oracle.frame(1, 13)]), ('status0', [oracle.frame(1, 0)]),
                          ('close', None)):
        x.device.raw.clear()
        x.device.handlers[0x11619f] = (lambda p, d, c=chunks: Raw(list(c), idle=.8)) if chunks is not None else (lambda p, d: None)
        x.prime(); handle = up(x.uid, 25, str(path).encode('mbcs')); error = None if handle >= 0 else x.error()
        time.sleep(1.4)
        value = U32(0xAA); states = [state(handle, C.byref(value)), value.value] if handle >= 0 else None
        flows.append({'case': label, 'handle_ok': handle >= 0, 'error': error, 'state': states, 'requests': x.requests(.05),
                      'raw': [{'command': c, 'stream': blob(r)} for c, r in x.device.raw]})
        if handle >= 0:
            close(handle)
    x.device.handlers.pop(0x11619f, None)
    result['type25'] = flows
    return result


@case
def runtime_settings(x):
    """SetDevXmlLen(lUserID, length) and its effect on the four STD functions; SetSDKSecretKey
    forms with a login; IsSupport. The last error is primed with 12 before every call."""
    setlen = x.fn('NET_DVR_SetDevXmlLen', [I32, U32])
    std_get = x.fn('NET_DVR_GetSTDConfig', [I32, U32, C.POINTER(StdConfig)]); std_set = x.fn('NET_DVR_SetSTDConfig', [I32, U32, C.POINTER(StdConfig)])
    std_control = x.fn('NET_DVR_STDControl', [I32, U32, C.POINTER(StdControl)]); std_ability = x.fn('NET_DVR_GetSTDAbility', [I32, U32, C.POINTER(StdAbility)])
    x.device.handlers[0x117000] = lambda p, d: tunnel(b'<a>x</a>')
    x.device.handlers[0x117001] = lambda p, d: ACK

    def std_calls():
        out = {}
        keep = [buf(64, struct.pack('<I', 1)), buf(4096), buf(65536, fill=b'\xee'), buf(4096, XML), buf(65536)]
        s = StdConfig(); s.lpCondBuffer = C.cast(keep[0], VP); s.dwCondSize = 4; s.lpStatusBuffer = C.cast(keep[1], VP); s.dwStatusSize = 4096
        s.lpXmlBuffer = C.cast(keep[2], VP); s.dwXmlSize = 65536; s.byDataType = 1
        x.prime(); ok = std_get(x.uid, 3728, C.byref(s)); out['get'] = [bool(ok), None if ok else x.error(), len(x.requests(.05))]
        s = StdConfig(); s.lpCondBuffer = C.cast(keep[0], VP); s.dwCondSize = 4; s.lpStatusBuffer = C.cast(keep[1], VP); s.dwStatusSize = 4096
        s.lpXmlBuffer = C.cast(keep[3], VP); s.dwXmlSize = len(XML); s.byDataType = 1; s.lpOutBuffer = C.cast(keep[4], VP); s.dwOutSize = 65536
        x.prime(); ok = std_set(x.uid, 3729, C.byref(s)); out['set'] = [bool(ok), None if ok else x.error(), len(x.requests(.05))]
        c = StdControl(); c.lpCondBuffer = C.cast(keep[0], VP); c.dwCondSize = 4; c.lpStatusBuffer = C.cast(keep[1], VP); c.dwStatusSize = 4096
        c.lpXmlBuffer = C.cast(keep[3], VP); c.dwXmlSize = len(XML); c.byDataType = 1
        x.prime(); ok = std_control(x.uid, 5227, C.byref(c)); out['control'] = [bool(ok), None if ok else x.error(), len(x.requests(.05))]
        a = StdAbility(); a.lpCondBuffer = C.cast(keep[0], VP); a.dwCondSize = 4; a.lpOutBuffer = C.cast(keep[4], VP); a.dwOutSize = 65536
        a.lpStatusBuffer = C.cast(keep[1], VP); a.dwStatusSize = 4096
        x.prime(); ok = std_ability(x.uid, 2073, C.byref(a)); out['ability'] = [bool(ok), None if ok else x.error(), len(x.requests(.05))]
        return out

    result = {'before': std_calls()}
    rows = []
    for length in (0, 1, 1024, 65535, 65536, 65537, 131072, 524288, 524289, 1 << 20, 0x7FFFFFFF, 0xFFFFFFFF, 1024):
        x.prime(); ok = setlen(x.uid, length); error = x.error()
        rows.append({'length': length, 'ok': bool(ok), 'error_after': error, 'std': std_calls()})
    for user in (77, -1):
        x.prime(); ok = setlen(user, 1024); rows.append({'user': user, 'ok': bool(ok), 'error_after': x.error()})
    result['dev_xml_len'] = rows
    keys = []
    key_fn = x.fn('NET_DVR_SetSDKSecretKey', [I32, VP])
    for key_type, key in [(t, b'abcdefgh') for t in (-2, -1, 0, 1, 2, 3, 100)] + [(0, None), (0, b''), (0, b'k' * 16), (0, b'k' * 256)]:
        x.prime(); ok = key_fn(key_type, None if key is None else buf(1024, key)); keys.append({'type': key_type, 'key_length': None if key is None else len(key),
                                                                                              'ok': bool(ok), 'error_after': x.error()})
    result['secret_key'] = {'rows': keys, 'requests': len(x.requests(.1))}
    x.prime(); result['is_support'] = [x.fn('NET_DVR_IsSupport', [], U32)(), x.error()]
    x.device.handlers.pop(0x117000, None); x.device.handlers.pop(0x117001, None)
    return result


@case
def start_upgrade(x):
    """StartUpgrade(lUserID, struct*, out*, outLen): dwSize scan, structure -> request map, replies,
    what follows the ACK, and the StopUpgrade / GetUpgradeState forms tried on its handle."""
    start = x.fn('NET_DVR_StartUpgrade', [I32, VP, VP, U32]); stop = x.fn('NET_DVR_StopUpgrade', [I32])
    state = x.fn('NET_DVR_GetUpgradeState', [I32]); progress = x.fn('NET_DVR_GetUpgradeProgress', [I32])
    result = {}
    x.device.default = ACK

    def run(body):
        body = struct.pack('<I', 56) + bytes(body)[4:]  # dwSize must stay 56 (else 6)
        handle = start(x.uid, buf(4096, body), buf(4096), 4096); requests = []
        for _ in range(20):
            requests += x.requests(.05)
            if requests:
                break
        if handle >= 0:
            stop(handle)
        return bytes.fromhex(requests[0]['tail']) if handle >= 0 and len(requests) == 1 else None
    result['map'] = learn_map(run, 56, 56, 'startupgrade', extra=())
    accepted = []
    for size in range(0, 4100, 4):
        x.prime(); handle = start(x.uid, buf(8192, struct.pack('<I', size)), buf(4096), 4096)
        error = None if handle >= 0 else x.error(); requests = x.requests(.02)
        if handle >= 0 or error not in (6, 17) or requests:
            accepted.append({'size': size, 'handle_ok': handle >= 0, 'error': error, 'requests': len(requests)})
        if handle >= 0:
            stop(handle)
    result['sizes'] = accepted
    x.prime(); result['null'] = [start(x.uid, None, None, 0), x.error()]

    x.prime(); handle = start(x.uid, buf(64, struct.pack('<I', 56)), buf(4096), 4096)
    result['request'] = x.requests(.1)
    result['handle_calls'] = {'handle_ok': handle >= 0, 'state': state(handle), 'state_error': x.error(), 'progress': progress(handle)}
    x.prime(); result['handle_calls']['stop'] = [stop(handle), x.error()]
    x.prime(); result['handle_calls']['stop_again'] = [stop(handle), x.error()]
    x.prime(); result['stop_bad'] = [stop(77), x.error()]
    replies = {}
    body56 = struct.pack('<I', 56) + bytes(52)
    for label, reply in (('status13', oracle.frame(1, 13)), ('status0', oracle.frame(1, 0)), ('status2', oracle.frame(1, 2)), ('status23', oracle.frame(1, 23)),
                         ('body', oracle.frame(1, 1, b'\0' * 8)), ('close', None)):
        x.device.handlers[0x1119cb] = lambda p, d, r=reply: r
        x.prime(); handle = start(x.uid, buf(64, body56), buf(4096), 4096)
        replies[label] = {'handle_ok': handle >= 0, 'error': None if handle >= 0 else x.error()}
        if handle >= 0:
            stop(handle)
        x.requests(.1)
    x.device.raw.clear()
    x.device.handlers[0x1119cb] = lambda p, d: Raw([ACK], idle=1.0)  # a block after the ACK crashed the SDK (exploration)
    handle = start(x.uid, buf(64, body56), buf(4096, fill=b'\xee'), 4096); time.sleep(1.5)
    replies['after_ack'] = {'handle_ok': handle >= 0, 'stream': [blob(r) for _c, r in x.device.raw], 'state': state(handle), 'progress': progress(handle)}
    x.device.handlers.pop(0x1119cb, None); x.requests(.1)
    result['replies'] = replies
    # StopUpgrade(lUserID, struct*): same 56-byte structure (dwSize 56 and a nonzero DWORD at 4
    # are needed, else 17 locally); NULL crashed the SDK (exploration), not called here.
    stop2 = x.fn('NET_DVR_StopUpgrade', [I32, VP])
    rows = []
    for label, body in (('size0', bytes(56)), ('word4_zero', struct.pack('<I', 56) + bytes(52)), ('word4_one', struct.pack('<IIII', 56, 1, 0, 0) + bytes(40)),
                        ('words_marker', struct.pack('<14I', 56, *range(0x01020304, 0x01020304 + 13)))):
        x.prime(); ok = stop2(x.uid, buf(64, body)); rows.append({'case': label, 'body': body.hex(), 'ok': bool(ok), 'error': x.error(), 'requests': x.requests(.2)})
    statuses = {}
    one = struct.pack('<IIII', 56, 1, 0, 0) + bytes(40)
    for status in list(range(0, 64)) + [100, 1000]:
        x.device.handlers[0x1119cb] = lambda p, d, s=status: oracle.frame(1, s)
        x.prime(); ok = stop2(x.uid, buf(64, one)); statuses[status] = None if ok else x.error(); x.requests(.02)
    bodies = {}
    for n in (4, 8, 56, 64, 1024, 65536):
        x.device.handlers[0x1119cb] = lambda p, d, n=n: oracle.frame(1, 1, struct.pack('!I', n) + bytes(n - 4))
        x.prime(); ok = stop2(x.uid, buf(64, one)); bodies[n] = None if ok else x.error(); x.requests(.02)
    x.device.handlers.pop(0x1119cb, None)
    result['stop_upgrade'] = {'rows': rows, 'header_only_status_errors': statuses, 'status1_body_errors': bodies}
    return result


class CapabilityLogin(oracle.SyntheticLogin):
    """Synthetic login whose second reply body has some bytes patched (capability probes)."""
    def __init__(self, patch):
        super().__init__(); self.patch = dict(patch)

    def reply(self, step, packet):
        out = super().reply(step, packet)
        if step == 0:
            return out
        body = bytearray(out[16:])
        for offset, value in self.patch.items():
            body[offset] = value
        return out[:16] + bytes(body)


SUBSCRIBE_XML = b'<?xml version="1.0" encoding="UTF-8"?><SubscribeEvent version="2.0"><eventMode>list</eventMode></SubscribeEvent>'


@case
def alarm_subscribe(x):
    """Get/SetAlarmSubscribe: 23 locally unless login-info byte 102 has bit 0x10 (found by a
    byte-by-byte 0xFF scan of the login body, then a bit scan). With it the SDK sends the ISAPI
    request on the ARMED connection (after the 0x111020 ACK) and waits for an alarm-channel block:
    kind 166 whose payload BE32 at offset 8 is not 1 ends the call with that value as error."""
    class Setup(C.Structure):
        _fields_ = [('dwSize', U32), ('byLevel', C.c_ubyte), ('byAlarmInfoType', C.c_ubyte), ('byRetAlarmTypeV40', C.c_ubyte),
                    ('byRetDevInfoVersion', C.c_ubyte), ('byRetVQDAlarmType', C.c_ubyte), ('byFaceAlarmDetection', C.c_ubyte), ('bySupport', C.c_ubyte),
                    ('byBrokenNetHttp', C.c_ubyte), ('wTaskNo', U16), ('byDeployType', C.c_ubyte), ('bySubScription', C.c_ubyte), ('byRes1', C.c_ubyte * 2),
                    ('byAlarmTypeURL', C.c_ubyte), ('byCustomCtrl', C.c_ubyte)]
    setup = x.fn('NET_DVR_SetupAlarmChan_V41', [I32, C.POINTER(Setup)]); close = x.fn('NET_DVR_CloseAlarmChan_V30', [I32])
    get = x.fn('NET_DVR_GetAlarmSubscribe', [I32, VP, U32]); put = x.fn('NET_DVR_SetAlarmSubscribe', [I32, VP, U32])
    rows = []
    plans = {'payload_status0': oracle.block(166, bytes(12)), 'payload_status7': oracle.block(166, struct.pack('!3I', 0, 0, 7)),
             'payload_status_marker': oracle.block(166, struct.pack('!3I', 0x11111111, 0x22222222, 0x33333333) + SUBSCRIBE_XML),
             'payload_status1': oracle.block(166, oracle.frame(1, 1, struct.pack('<3I', 12 + len(SUBSCRIBE_XML), 0, 1) + SUBSCRIBE_XML)),
             'frame_tunnel': tunnel(SUBSCRIBE_XML), 'kind165': oracle.block(165, struct.pack('!3I', 0, 0, 7))}
    for value in (0, 0x10, 0xEF):
        for api in ('get', 'set_len0', 'set_len70'):
            for label, reply in (plans.items() if (value, api) == (0x10, 'get') else [('payload_status7', plans['payload_status7'])]):
                seen = []

                def script(conn, reply=reply):
                    conn.sendall(ACK); conn.settimeout(8)
                    head = oracle.exact(conn, 16)
                    if head is None:
                        return None
                    packet = head + (oracle.exact(conn, struct.unpack_from('!I', head)[0] - 16) or b'')
                    seen.append(describe(packet)); conn.sendall(reply); recv_some(conn, 1.5)
                    return True
                device = RawDevice(login=CapabilityLogin({102: value}))
                device.handlers[0x111020] = lambda p, d, s=script: Dialog(s, timeout=10, linger=.2)
                try:
                    with x.sdk.login(device) as uid:
                        s = Setup(); s.dwSize = C.sizeof(Setup); s.bySubScription = 1
                        handle = setup(uid, C.byref(s)); time.sleep(.3)
                        x.prime(); started = time.time()
                        if api == 'get':
                            ok = get(handle, buf(8192, fill=b'\xee'), 8192)
                        else:
                            length = 0 if api == 'set_len0' else 70
                            ok = put(handle, buf(4096, SUBSCRIBE_XML), length)
                        error = None if ok else x.error(); seconds = round(time.time() - started, 1)
                        if handle >= 0:
                            close(handle)
                finally:
                    device.close()
                rows.append({'byte102': value, 'api': api, 'reply': label, 'ok': bool(ok), 'error': error, 'slow': seconds > 4,
                             'armed_connection_request': seen[0] if seen else None})
    return {'rows': rows}


@case
def handle_probes(x):
    """DownloadControl / GetDownloadStateInfo on a StartDownload handle; argument probes of
    StartDownloadFile, StartUploadFile and StartUpgrade (zero and pointer-filled structures);
    StopUpgrade on a bad handle. Calls that crashed the SDK in exploration are not made: NULL
    output of DownloadControl, a small integer as StartDownloadFile's second argument."""
    keep = []
    download = x.fn('NET_DVR_StartDownload', [I32, U32, VP, U32, C.c_char_p]); stop = x.fn('NET_DVR_StopDownload', [I32])
    info = x.fn('NET_DVR_GetDownloadStateInfo', [I32, VP]); control = x.fn('NET_DVR_DownloadControl', [I32, U32, VP, U32, VP, U32])
    data = DOWNLOAD_DATA
    x.device.handlers[0x11628b] = lambda p, d: [oracle.frame(1, 1, struct.pack('!I', len(data))), oracle.block(20, data[:1024]), 3.0]
    handle = download(x.uid, 1, None, 0, str(x.workdir / 'probe.bin').encode('mbcs')); time.sleep(.5); x.requests()
    result = {'download_handle_ok': handle >= 0}
    rows = []
    for size in (0, 4, 16, 64, 256):
        out = buf(4096, struct.pack('<I', size) if size else b'', fill=b'\xee')
        x.prime(); ok = info(handle, out); rows.append({'dwSize': size, 'ok': bool(ok), 'error': x.error(), 'out_head': out.raw[:16].hex()})
    x.prime(); ok = info(77, buf(256)); rows.append({'bad_handle': True, 'ok': bool(ok), 'error': x.error()})
    result['state_info'] = rows
    rows = []
    out = buf(256)
    for kind, value, length in [(k, 1, 4) for k in range(0, 12)] + [(1, 100, 2), (1, 100, 8), (1, 0, 4), (0xFFFFFFFF, 1, 4)]:
        x.prime(); ok = control(handle, kind, buf(64, struct.pack('<I', value)), length, out, 256)
        rows.append({'kind': kind, 'value': value, 'length': length, 'ok': bool(ok), 'error': None if ok else x.error(), 'requests': x.requests()})
    x.prime(); ok = control(77, 1, buf(64, struct.pack('<I', 1)), 4, out, 256); rows.append({'bad_handle': True, 'ok': bool(ok), 'error': x.error()})
    result['control'] = rows
    stop(handle); x.requests()
    path = x.workdir / 'f.bin'; path.write_bytes(random.Random('firmware').randbytes(5000))
    name = C.create_string_buffer(str(path).encode('mbcs'), 1024); keep.append(name)
    rows = []
    x.device.default = None
    for function in ('NET_DVR_StartDownloadFile', 'NET_DVR_StartUploadFile', 'NET_DVR_StartUpgrade'):
        fn = x.fn(function, [I32, VP, VP, U32])
        for label, size, pointers in (('null', None, False), ('zero', 0, False), ('size64', 64, False), ('size1024', 1024, False),
                                      ('pointers', 0, True), ('size64_pointers', 64, True), ('size1024_pointers', 1024, True)):
            if size is None:
                structure = None
            else:
                body = bytearray(2048)
                if pointers:
                    for offset in range(8 if size else 0, 2048, 8):
                        struct.pack_into('<Q', body, offset, C.addressof(name))
                struct.pack_into('<I', body, 0, size) if size else None
                structure = buf(4096, bytes(body)); keep.append(structure)
            x.prime(); value = fn(x.uid, structure, buf(4096), 4096)
            rows.append({'function': function, 'case': label, 'handle': value, 'error': x.error(), 'requests': x.requests(.2)})
    x.device.default = ACK
    result['start_probes'] = rows
    stop_upgrade = x.fn('NET_DVR_StopUpgrade', [I32])
    x.prime(); result['stop_upgrade_bad_handle'] = [stop_upgrade(77), x.error()]
    return result


WORKSTATE_V40 = 490264
WORKSTATE_WIRE = 2048
DEV_STATE_CB = C.WINFUNCTYPE(I32, VP, I32, VP)


class DevStateCheck(C.Structure):
    _fields_ = [('dwTimeout', U32), ('fnStateCB', DEV_STATE_CB), ('pUserData', VP), ('byRes', C.c_ubyte * 60)]


# ---------------------------------------------------------------- StartDownloadFile / StartUploadFile
FILE_DOWNLOAD, FILE_UPLOAD, FILE_STRUCT = 0x11124a, 0x111249, 416
FILE_DATA_SEED, FILE_DATA_LEN = 'file-transfer', 5000


def file_data():
    return random.Random(FILE_DATA_SEED).randbytes(FILE_DATA_LEN)


def file_contents():
    """Upload file contents by label (rebuilt by the tests from the same expressions)."""
    out = {'random5000': file_data(), 'incrementing3000': bytes(k & 255 for k in range(3000)), 'zeros100': bytes(100), 'empty': b''}
    out.update({'incrementing%d' % n: bytes(k & 255 for k in range(n)) for n in (16, 22, 23, 25, 27, 28, 44)})
    return out


def file_struct(mode, number=3, extra=0, path=b'', size=FILE_STRUCT, check=1):
    """dwSize (LE32), byte 4 mode, byte 5 check, byte 6 file number, byte 7 extra, path at 8."""
    body = bytearray(4096); struct.pack_into('<I', body, 0, size); body[4:8] = bytes([mode, check, number, extra])
    body[8:8 + len(path)] = path
    return buf(4096, bytes(body))


def render_file_script(items, data):
    """Symbolic device script -> RawDevice chunks: ['frame', status, body_hex, returned],
    ['data', start, end, step] (kind-20 blocks of ``step`` bytes), ['block', kind, payload_hex],
    ['zeros', kind, size, count], ['ack'], ['sleep', s], ['close']."""
    out = []
    for item in items:
        tag = item[0]
        if tag == 'frame':
            out.append(struct.pack('!4I', 16 + len(bytes.fromhex(item[2])), 1, item[1], item[3]) + bytes.fromhex(item[2]))
        elif tag == 'ack':
            out.append(ACK)
        elif tag == 'data':
            out += [oracle.block(20, data[i:min(i + item[3], item[2])]) for i in range(item[1], item[2], item[3])]
        elif tag == 'block':
            out.append(oracle.block(item[1], bytes.fromhex(item[2])))
        elif tag == 'zeros':
            out += [oracle.block(item[1], bytes(item[2]))] * item[3]
        elif tag == 'sleep':
            out.append(float(item[1]))
        elif tag == 'close':
            out.append(None)
    return out


def file_total_body(total, length=32, fill=0):
    body = bytearray(bytes([fill]) * length)
    if length >= 32:
        struct.pack_into('!I', body, 28, total)
    return body.hex()


@case
def file_transfer(x):
    """NET_DVR_StartDownloadFile / StartUploadFile (lUserID, structure*, out, out size) and their
    Get*FileProgress / Get*FileState / Stop*File, plus CloseUploadHandle.

    The 416-byte structure was found through the SDK's ISAPI login mode (byLoginMode 1 against
    a loopback HTTP fake): there a 0x01-filled 416-byte structure answered 35 instead of 17;
    one-byte perturbation then gave the checked bytes 4 and 5, and the path at offset 8. The
    measurements below use the private login. Device scripts are symbolic (render_file_script)
    so the tests can replay them; the big-transfer runs (32-bit progress arithmetic) record
    only their parameters."""
    sdn = x.fn('NET_DVR_StartDownloadFile', [I32, VP, VP, U32]); stopd = x.fn('NET_DVR_StopDownloadFile', [I32])
    dprog = x.fn('NET_DVR_GetDownloadFileProgress', [I32]); dstate = x.fn('NET_DVR_GetDownloadFileState', [I32])
    sup = x.fn('NET_DVR_StartUploadFile', [I32, VP, VP, U32]); stopu = x.fn('NET_DVR_StopUploadFile', [I32])
    uprog = x.fn('NET_DVR_GetUploadFileProgress', [I32]); ustate = x.fn('NET_DVR_GetUploadFileState', [I32])
    closeu = x.fn('NET_DVR_CloseUploadHandle', [I32])
    target, source = x.workdir / 'file_download.bin', x.workdir / 'file_upload.bin'
    dpath, upath = str(target).encode('mbcs'), str(source).encode('mbcs')
    data = file_data(); source.write_bytes(data)
    x.device.handlers.clear(); x.device.default = ACK
    result = {'data_seed': FILE_DATA_SEED, 'data_len': FILE_DATA_LEN, 'data_sha256': sha(data)}

    # -- local checks (device default ACK)
    def start(function, structure):
        x.prime(); handle = function(x.uid, structure, buf(4096), 4096); error = None if handle >= 0 else x.error()
        requests = x.requests(.2)
        if handle >= 0:
            (stopd if function is sdn else stopu)(handle); x.requests(.05)
        return {'ok': handle >= 0, 'error': error, 'requests': len(requests)}
    rows = []
    for name, function, path in (('download', sdn, dpath), ('upload', sup, upath)):
        for size in (0, 4, 412, 415, 416, 417, 420, 1024):
            rows.append(dict(fn=name, dwSize=size, **start(function, file_struct(1, path=path, size=size))))
        for mode in range(5):
            for check in range(3):
                rows.append(dict(fn=name, mode=mode, check=check, **start(function, file_struct(mode, path=path, check=check))))
        rows.append(dict(fn=name, mode=1, path='empty', **start(function, file_struct(1))))
        rows.append(dict(fn=name, mode=1, path='missing_folder', **start(function, file_struct(1, path=str(x.workdir / 'no' / 'x.bin').encode('mbcs')))))
    rows.append(dict(fn='upload', mode=1, path='missing_file', **start(sup, file_struct(1, path=str(x.workdir / 'missing.bin').encode('mbcs')))))
    rows.append(dict(fn='download', mode=2, path='empty', **start(sdn, file_struct(2))))
    rows.append(dict(fn='download', mode=2, path='missing_folder', **start(sdn, file_struct(2, path=str(x.workdir / 'no' / 'x.bin').encode('mbcs')))))
    result['local'] = rows

    # -- request tails
    tails = {'download': [], 'upload': []}
    for number in (0, 1, 7, 0x5a, 255):
        for extra in (0, 0x33):
            x.prime(); handle = sdn(x.uid, file_struct(1, number, extra, dpath), buf(4096), 4096)
            requests = x.requests(.2)
            if handle >= 0:
                stopd(handle); x.requests(.05)
            tails['download'].append({'number': number, 'extra': extra, 'ok': handle >= 0, 'request': requests[0] if requests else None})
    for label, content in file_contents().items():
        for number, extra in ((0, 0), (3, 0x10), (255, 255)):
            source.write_bytes(content)
            x.prime(); handle = sup(x.uid, file_struct(1, number, extra, upath), buf(4096), 4096)
            requests = x.requests(.2)
            if handle >= 0:
                stopu(handle); x.requests(.05)
            tails['upload'].append({'content': label, 'length': len(content), 'sha256': sha(content), 'number': number, 'extra': extra,
                                    'ok': handle >= 0, 'request': requests[0] if requests else None})
    source.write_bytes(data)
    result['tails'] = tails

    # -- download: start replies and flows
    def download_run(items, mode=1, wait=.8):
        if target.exists():
            target.unlink()
        chunks = render_file_script(items, data)
        x.device.handlers[FILE_DOWNLOAD] = lambda p, d, c=chunks: list(c)
        x.prime(); handle = sdn(x.uid, file_struct(mode, 3, 0, dpath), buf(4096), 4096); error = None if handle >= 0 else x.error()
        time.sleep(wait); values = [dprog(handle), dstate(handle)]
        stop = None
        if handle >= 0:
            stop = [bool(stopd(handle)), x.error()]
        after = [dprog(handle), x.error(), dstate(handle), x.error(), bool(stopd(handle)), x.error()]
        written = target.read_bytes() if target.exists() else None
        x.requests(.05)
        return {'script': items, 'mode': mode, 'ok': handle >= 0, 'error': error, 'values': values, 'stop': stop, 'after_stop': after,
                'file': None if written is None else {'len': len(written), 'sha256': sha(written)}}
    end = [['block', 5, ''], ['sleep', .5]]
    head = ['frame', 1, file_total_body(len(data)), 0]
    replies = {}
    for n in (0, 1, 4, 8, 28, 31, 32, 33, 36, 64):
        replies['body%d' % n] = download_run([['frame', 1, bytes(n).hex(), 0], ['data', 0, 1024, 1024]] + end)
    for status in (0, 2, 3, 13, 23):
        replies['status%d' % status] = download_run([['frame', status, '', 0]])
    replies['close'] = download_run([['close']])
    replies['returned_word'] = download_run([['frame', 1, '', 9], ['data', 0, 1024, 1024]] + end)
    result['download_replies'] = replies
    flows = {'data_end5': [head, ['data', 0, 5000, 1024]] + end, 'data_no_end': [head, ['data', 0, 5000, 1024], ['sleep', 1.5]],
             'data_close': [head, ['data', 0, 5000, 1024], ['sleep', .3], ['close']], 'half': [head, ['data', 0, 2048, 1024], ['sleep', 1.0]],
             'end5_first': [head, ['block', 5, ''], ['data', 0, 5000, 1024], ['sleep', .5]], 'ack_data_end5': [['ack'], ['data', 0, 5000, 1024]] + end,
             'empty_block': [head, ['block', 20, ''], ['data', 0, 2048, 1024], ['sleep', 1.0]],
             'small_blocks': [head, ['data', 0, 5000, 7]] + end, 'one_block': [head, ['data', 0, 5000, 5000]] + end,
             'fill_ff': [['frame', 1, file_total_body(len(data), fill=0xff), 0], ['data', 0, 2048, 1024], ['sleep', 1.0]],
             'total_be_at0': [['frame', 1, struct.pack('!I', len(data)).hex(), 0], ['data', 0, 2048, 1024], ['sleep', 1.0]],
             'total_le_at28': [['frame', 1, (bytes(28) + struct.pack('<I', len(data))).hex(), 0], ['data', 0, 2048, 1024], ['sleep', 1.0]],
             'end5_payload': [head, ['data', 0, 5000, 1024], ['block', 5, '7461696c'], ['sleep', .5]]}
    for kind in (0, 1, 2, 3, 4, 6, 19, 21, 22, 25, 1000):
        flows['kind%d_after_data' % kind] = [head, ['data', 0, 2048, 1024], ['block', kind, ''], ['data', 2048, 5000, 1024]] + end
        flows['kind%d_first' % kind] = [head, ['block', kind, '00000001'], ['data', 0, 2048, 1024], ['sleep', 1.0]]
    for total in (0, 1, 3, 1000, 2048, 2049, 4096, 0x80000000, 0xFFFFFFFF):
        flows['total%d' % total] = [['frame', 1, file_total_body(total), 0], ['data', 0, 2048, 1024], ['sleep', 1.0]]
    result['download_flows'] = {label: download_run(items) for label, items in flows.items()}
    result['download_mode2'] = {'end5': download_run([head, ['data', 0, 2048, 1024]] + end, mode=2),
                                'close': download_run([head, ['data', 0, 2048, 1024], ['sleep', .2], ['close']], mode=2)}
    # 32-bit progress arithmetic: large zero-filled transfers (parameters only)
    big = {}
    for label, total, size, count in (('wrap_46MB', 50_000_000, 4 << 20, 11), ('no_wrap_42MB', 50_000_000, 4 << 20, 10),
                                      ('signed_25MB_total1', 1, 4 << 20, 6)):
        items = [['frame', 1, file_total_body(total), 0], ['zeros', 20, size, count], ['sleep', 4.0]]
        row = download_run(items, wait=4.5)
        big[label] = {'total': total, 'block': size, 'count': count, 'received': size * count, 'values': row['values'],
                      'file_len': row['file']['len'] if row['file'] else None}
    result['download_big'] = big

    # -- upload: start replies and the device-driven chunk flow
    def upload_replies(items):
        source.write_bytes(data)
        chunks = render_file_script(items, data)
        x.device.handlers[FILE_UPLOAD] = lambda p, d, c=chunks: list(c) + [.5]
        x.prime(); handle = sup(x.uid, file_struct(1, 3, 0, upath), buf(4096), 4096); error = None if handle >= 0 else x.error()
        time.sleep(.3); values = [uprog(handle), ustate(handle)]
        stop = [bool(stopu(handle)), x.error()] if handle >= 0 else None
        x.requests(.05)
        return {'script': items, 'ok': handle >= 0, 'error': error, 'values': values, 'stop': stop}
    replies = {}
    for n in (1, 4, 32):
        replies['body%d' % n] = upload_replies([['frame', 1, bytes(n).hex(), 0]])
    for status in (0, 2, 3, 13, 23):
        replies['status%d' % status] = upload_replies([['frame', status, '', 0]])
    replies['close'] = upload_replies([['close']])
    replies['returned_word'] = upload_replies([['frame', 1, '', 9]])
    result['upload_replies'] = replies

    def upload_run(label, script, finish='stop'):
        content = file_contents()[label] if isinstance(label, str) else label
        source.write_bytes(content)
        seen = {'stream': bytearray(), 'steps': []}; holder = {'h': -1}

        def dialog(conn):
            conn.sendall(ACK); time.sleep(.3)
            for item in render_file_script(script, data):
                if isinstance(item, float):
                    time.sleep(item); continue
                conn.sendall(item)
                got = recv_some(conn, .4); seen['stream'] += got
                seen['steps'].append([len(got), uprog(holder['h']), ustate(holder['h'])])
            return True
        x.device.handlers[FILE_UPLOAD] = lambda p, d: Dialog(dialog, timeout=10, linger=.3)
        x.prime(); handle = sup(x.uid, file_struct(1, 3, 0, upath), buf(4096), 4096); holder['h'] = handle
        error = None if handle >= 0 else x.error()
        time.sleep(.5 * len(script) + 1.2)
        final = [uprog(handle), ustate(handle)]
        if finish == 'close':
            stop = [bool(closeu(handle)), x.error()]
        else:
            stop = [bool(stopu(handle)), x.error()] if handle >= 0 else None
        after = [uprog(handle), x.error(), ustate(handle), x.error(), bool(stopu(handle)), x.error()]
        x.requests(.05)
        stream, chunks, offset = bytes(seen['stream']), [], 0
        while offset + 4 <= len(stream):
            size = struct.unpack_from('!I', stream, offset)[0]
            if size < 4 or offset + size > len(stream):
                break
            chunks.append(size); offset += size
        return {'content': label if isinstance(label, str) else None, 'script': script, 'ok': handle >= 0, 'error': error,
                'steps': seen['steps'], 'final': final, 'stop': stop, 'after_stop': after, 'chunks': chunks, 'rest': len(stream) - offset,
                'stream': {'len': len(stream), 'sha256': sha(stream)}}
    b3, b5 = ['block', 3, ''], ['block', 5, '']
    uflows = {'chunks_5000': ('random5000', [b3] * 7 + [b5]), 'chunks_1024': ('incrementing3000', [b3] * 4 + [b5]),
              'small_10': ('zeros100', [b3, b3]), 'empty_file': ('empty', [b3, b3]), 'fail4': ('random5000', [b3, ['block', 4, '']]),
              'end5_early': ('random5000', [b3, b5, b3]), 'end5_payload': ('random5000', [b3, ['block', 5, '00000001']]),
              'payload4': ('random5000', [['block', 3, '00000800'], b3]), 'payload8': ('random5000', [['block', 3, '0000080000000064'], b3]),
              'payload16': ('random5000', [['block', 3, '00000001000008000000006400000007'], b3]),
              'close_after_one': ('random5000', [b3])}
    for kind in (0, 1, 2, 6, 20, 21):
        uflows['kind%d_first' % kind] = ('random5000', [['block', kind, ''], b3])
    result['upload_flows'] = {name: upload_run(label, script) for name, (label, script) in uflows.items()}
    result['upload_close_handle'] = upload_run('random5000', [b3], finish='close')

    # 32-bit upload progress: a 45,000,000-byte zero file, 43,000 chunk requests
    source.unlink()
    with open(source, 'wb') as handle_file:
        handle_file.truncate(45_000_000)
    count = {'n': 0}

    def bulk(conn):
        conn.sendall(ACK)
        import threading
        done = threading.Event()

        def drain():
            conn.settimeout(5)
            try:
                while count['n'] < 43000 * 1028:
                    chunk = conn.recv(1 << 20)
                    if not chunk:
                        break
                    count['n'] += len(chunk)
            except OSError:
                pass
            done.set()
        threading.Thread(target=drain, daemon=True).start()
        for index in range(0, 43000, 1000):
            conn.sendall(oracle.block(3) * 1000)
        done.wait(60); time.sleep(1.0)
        return True
    x.device.handlers[FILE_UPLOAD] = lambda p, d: Dialog(bulk, timeout=70, linger=4.0)
    handle = sup(x.uid, file_struct(1, 3, 0, upath), buf(4096), 4096)
    started = time.time()
    while count['n'] < 43000 * 1028 and time.time() - started < 60:
        time.sleep(.5)
    time.sleep(.5)
    result['upload_big'] = {'size': 45_000_000, 'requests': 43000, 'received': count['n'], 'values': [uprog(handle), ustate(handle)]}
    stopu(handle); x.requests(.1); source.unlink(); source.write_bytes(data)

    # -- handles: bad handle, CloseUploadHandle on other handle kinds (PicUpload only for its handle)
    bad = {}
    for name, function in (('GetDownloadFileProgress', dprog), ('GetDownloadFileState', dstate), ('StopDownloadFile', stopd),
                           ('GetUploadFileProgress', uprog), ('GetUploadFileState', ustate), ('StopUploadFile', stopu), ('CloseUploadHandle', closeu)):
        x.prime(); value = function(77); bad[name] = [value, x.error()]
    result['bad_handle'] = bad
    closes = {}
    x.device.handlers[FILE_UPLOAD] = lambda p, d: [ACK, 2.0]
    handle = sup(x.uid, file_struct(1, 3, 0, upath), buf(4096), 4096)
    x.prime(); closes['start_upload_file_live'] = [bool(closeu(handle)), x.error()]
    stopu(handle); x.prime(); closes['start_upload_file_stopped'] = [bool(closeu(handle)), x.error()]
    picture = x.workdir / 'picture.jpg'; picture.write_bytes(b'\xff\xd8\xff\xe0' + bytes(200) + b'\xff\xd9')
    pic = x.fn('NET_DVR_PicUpload', [I32, C.c_char_p, VP])
    x.prime(); handle = pic(x.uid, str(picture).encode('mbcs'), buf(4096, struct.pack('<I', 80)))
    time.sleep(.3)
    closes['pic_upload'] = {'handle_ok': handle >= 0, 'first': [bool(closeu(handle)), x.error()], 'second': [bool(closeu(handle)), x.error()],
                            'requests': [item['command'] for item in x.requests(.2)]}
    result['close_upload_handle'] = closes
    x.device.handlers.clear()
    return result


@case
def log_timing(x):
    """How long FindNextLog_V30 waits for a slow device: the ACK, then a pause of D seconds before
    the first data block, or between two data blocks, then the end block; FindNextLog_V30 polled
    every 50 ms for up to D + 20 s. Also an empty search (ACK then end at once) and whether the
    SDK repeats the request. Found: a reply never delayed is the base case."""
    find = x.fn('NET_DVR_FindDVRLog_V30', [I32, I32, U32, U32, VP, VP, I32]); nxt = x.fn('NET_DVR_FindNextLog_V30', [I32, VP])
    close = x.fn('NET_DVR_FindLogClose_V30', [I32])
    entry = bytes(4492)

    def data(count):
        return oracle.block(27, struct.pack('!I', 1) + entry * count)

    def run(label, chunks, budget):
        x.device.handlers.clear(); x.device.handlers[0x111000] = blocks(chunks)
        x.prime(); handle = find(x.uid, 0, 0, 0, None, None, 0)
        if handle < 0:
            return {'case': label, 'find_error': x.error()}
        started = time.monotonic(); codes, timeline = [], []
        while time.monotonic() - started < budget:
            code = nxt(handle, buf(12072 + 64))
            if not timeline or timeline[-1][1] != code:
                timeline.append([round(time.monotonic() - started, 1), code])
            if code == 1002:
                time.sleep(.05); continue
            codes.append(code)
            if code != 1000:
                break
        close(handle)
        return {'case': label, 'entries': codes.count(1000), 'final': codes[-1] if codes else None, 'timeline': timeline[:12],
                'requests': [r['command'] for r in x.requests(.1)]}
    rows = [run('no_delay', [ACK, data(2), oracle.block(26)], 10)]
    for delay in (5, 8, 10, 15, 20, 30):
        rows.append(run('after_ack_%d' % delay, [ACK, float(delay), data(2), oracle.block(26)], delay + 20))
        rows.append(run('between_blocks_%d' % delay, [ACK, data(1), float(delay), data(1), oracle.block(26)], delay + 20))
    rows.append(run('empty', [ACK, oracle.block(26)], 10))
    rows.append(run('begin_end', [ACK, oracle.block(25), oracle.block(26)], 10))
    x.device.handlers.clear()
    return {'rows': rows}


class Held:
    """Dialog that sends ``chunks`` and then records what the SDK sends and when it closes."""
    def __init__(self, chunks):
        self.chunks, self.events, self.opened = chunks, {}, None

    def script(self, conn):
        for chunk in self.chunks:
            conn.sendall(chunk)
        self.opened = time.monotonic(); data = bytearray(); conn.settimeout(6)
        try:
            while True:
                piece = conn.recv(65536)
                if not piece:
                    self.events['eof_at'] = time.monotonic(); break
                data.extend(piece)
        except OSError:
            self.events['timeout'] = True
        self.events['bytes_after'] = len(data)
        return True


@case
def stop_contracts(x):
    """Stop/Close functions of the maintenance family: results of the first and second call,
    on a bad handle, and on the device side whether the SDK sends anything after the start
    and when it closes the connection (relative to the call)."""
    rows = {}
    data = random.Random('stop').randbytes(3000)
    path = x.workdir / 'stop_src.bin'; path.write_bytes(data)
    target = x.workdir / 'stop_dst.bin'

    def measure(name, command, chunks, start, stop, after=None):
        held = Held(chunks)
        x.device.handlers.clear(); x.device.handlers[command] = lambda p, d: Dialog(held.script, timeout=8, linger=.1)
        x.prime(); handle = start(); start_error = None if handle >= 0 else x.error()
        time.sleep(1.0)
        held_before = 'eof_at' not in held.events
        called = time.monotonic(); first = [bool(stop(handle)), x.error()]
        time.sleep(1.5)
        second = [bool(stop(handle)), x.error()]
        extra = after(handle) if after else None
        x.prime(); bad = [bool(stop(77)), x.error()]
        eof = held.events.get('eof_at')
        rows[name] = {'handle_ok': handle >= 0, 'start_error': start_error, 'connection_held_until_call': held_before,
                      'closed_by_sdk_after_call_s': None if eof is None else round(eof - called, 1), 'bytes_after_start': held.events.get('bytes_after'),
                      'first': first, 'second': second, 'after_stop': extra, 'bad_handle': bad, 'requests': [r['command'] for r in x.requests(.1)]}
    download = x.fn('NET_DVR_StartDownload', [I32, U32, VP, U32, C.c_char_p]); stop_download = x.fn('NET_DVR_StopDownload', [I32])
    dstate = x.fn('NET_DVR_GetDownloadState', [I32, C.POINTER(U32)])
    from localcamhub_app.cameras.hikvision.camera_native_fn_layouts import DOWNLOAD_TYPES, UPLOAD_TYPES

    def state_after(handle):
        value = U32(0xAA); return [dstate(handle, C.byref(value)), x.error()]
    measure('StopDownload', DOWNLOAD_TYPES[1][0], [oracle.frame(1, 1, struct.pack('!I', len(data))), oracle.block(20, data[:1024])],
            lambda: download(x.uid, 1, None, 0, str(target).encode('mbcs')), stop_download, state_after)
    up40 = x.fn('NET_DVR_UploadFile_V40', [I32, U32, VP, U32, C.c_char_p, VP, U32]); upload_close = x.fn('NET_DVR_UploadClose', [I32])
    ustate = x.fn('NET_DVR_GetUploadState', [I32, C.POINTER(U32)])
    measure('UploadClose', UPLOAD_TYPES[3][0], [ACK], lambda: up40(x.uid, 3, buf(64, struct.pack('<I', 1)), 4, str(path).encode('mbcs'), buf(4096), 4096),
            upload_close, lambda h: [ustate(h, C.byref(U32(0xAA))), x.error()])
    fmt = x.fn('NET_DVR_FormatDisk', [I32, I32]); close_format = x.fn('NET_DVR_CloseFormatHandle', [I32])
    progress = x.fn('NET_DVR_GetFormatProgress', [I32, C.POINTER(I32), C.POINTER(I32), C.POINTER(I32)])
    measure('CloseFormatHandle', 0x30c00, [ACK], lambda: fmt(x.uid, 0), close_format,
            lambda h: [progress(h, C.byref(I32()), C.byref(I32()), C.byref(I32())), x.error()])
    email = x.fn('NET_DVR_StartEmailTest', [I32]); stop_email = x.fn('NET_DVR_StopEmailTest', [I32])
    eprog = x.fn('NET_DVR_GetEmailTestProgress', [I32, C.POINTER(U32)])
    email_command = 0x111081
    measure('StopEmailTest', email_command, [ACK], lambda: email(x.uid), stop_email, lambda h: [eprog(h, C.byref(U32(0xAA))), x.error()])
    sdn = x.fn('NET_DVR_StartDownloadFile', [I32, VP, VP, U32]); stopd = x.fn('NET_DVR_StopDownloadFile', [I32])
    measure('StopDownloadFile', FILE_DOWNLOAD, [oracle.frame(1, 1, bytes(32)), oracle.block(20, data[:1024])],
            lambda: sdn(x.uid, file_struct(1, 3, 0, str(target).encode('mbcs')), buf(4096), 4096), stopd)
    sup = x.fn('NET_DVR_StartUploadFile', [I32, VP, VP, U32]); stopu = x.fn('NET_DVR_StopUploadFile', [I32])
    measure('StopUploadFile', FILE_UPLOAD, [ACK], lambda: sup(x.uid, file_struct(1, 3, 0, str(path).encode('mbcs')), buf(4096), 4096), stopu)
    x.device.handlers.clear()
    return {'rows': rows}


def learn_map(run, size, out_size, seed, extra=()):
    """Index patterns -> segments (tools/maintenance_sdk_capture.infer), then checks on zero,
    0xFF, random and ``extra`` bodies (outputs as hex, or sha256 when large)."""
    import maintenance_sdk_capture as mcap
    patterns = mcap.index_patterns(size, seed)
    outputs = [run(p) for p in patterns]
    if any(out is None for out in outputs):
        return {'result': 'pattern_rejected'}
    segments, unmapped = mcap.infer(patterns, [o[:out_size] for o in outputs], out_size)
    checks = []
    rng = random.Random(seed + '-check')
    for body in [bytes(size), b'\xff' * size, rng.randbytes(size), rng.randbytes(size)] + list(extra):
        out = run(body)
        checks.append({'body': body.hex(), 'output': None if out is None else blob(out[:out_size])})
    return {'size': size, 'out_size': out_size, 'segments': segments, 'unmapped': unmapped, 'checks': checks}


@case
def dev_state(x):
    """StartGetDevState callback structure NET_DVR_WORKSTATE_V40 from the 0x111070 reply body."""
    seen = []
    callback = DEV_STATE_CB(lambda user, uid, work: (seen.append(C.string_at(work, WORKSTATE_V40) if work else None), 1)[1])
    start = x.fn('NET_DVR_StartGetDevState', [C.POINTER(DevStateCheck)]); stop = x.fn('NET_DVR_StopGetDevState', [I32])

    def run(body):
        x.device.handlers[0x111070] = lambda p, d, b=bytes(body): oracle.frame(1, 1, b)
        seen.clear()
        check = DevStateCheck(); check.dwTimeout = 300; check.fnStateCB = callback
        handle = start(C.byref(check))
        for _ in range(40):
            time.sleep(.1)
            if seen:
                break
        time.sleep(.1); stop(handle); x.requests()
        return seen[0] if seen else 'no_callback'

    def output(body):
        out = run(body)
        return None if out == 'no_callback' else out

    result = {'map': learn_map(output, WORKSTATE_WIRE, WORKSTATE_V40, 'workstate')}
    sizes = {}
    for n in (0, 4, 300, 564, 568, 572, 11704, 11712, 16384):
        out = run(marker(n))
        sizes[str(n)] = {'body': marker(n).hex() if n <= 600 else {'marker': n},
                         'output': 'no_callback' if out == 'no_callback' else ('null_pointer' if out is None else sha(out))}
    result['sizes'] = sizes
    for label, reply in (('status13', oracle.frame(1, 13)), ('ack', ACK), ('close', None)):
        x.device.handlers[0x111070] = lambda p, d, r=reply: r
        seen.clear(); check = DevStateCheck(); check.dwTimeout = 300; check.fnStateCB = callback
        handle = start(C.byref(check)); time.sleep(1.0); stop(handle); x.requests()
        result[label] = [None if item is None else sha(item) for item in seen[:2]]
    return result


@case
def upgrade_v50(x):
    """Upgrade_V50(lUserID, NET_DVR_UPGRADE_PARAM*): field offsets and the request sequence."""
    firmware = random.Random('firmware').randbytes(5000)
    path = x.workdir / 'firmware.bin'; path.write_bytes(firmware)
    name = C.create_string_buffer(str(path).encode('mbcs'))
    v50 = x.fn('NET_DVR_Upgrade_V50', [I32, VP]); v40 = x.fn('NET_DVR_Upgrade_V40', [I32, U32, C.c_char_p, VP, U32])
    close = x.fn('NET_DVR_CloseUpgradeHandle', [I32]); state = x.fn('NET_DVR_GetUpgradeState', [I32]); progress = x.fn('NET_DVR_GetUpgradeProgress', [I32])

    def handlers():
        x.device.handlers.clear(); x.device.raw.clear()
        x.device.handlers[0x11124c] = lambda p, d: oracle.frame(1, 13)
        for command in (0x30b00, 0x30b01):
            x.device.handlers[command] = lambda p, d: Raw([ACK], before=.4, idle=.5, after=[oracle.block(1)])

    rows = []
    x.prime(); handle = v50(x.uid, None); rows.append({'case': 'null', 'handle_ok': handle >= 0, 'error': x.error()})
    for upgrade_type in (0, 1, 2, 3):
        for position in (8, 16, 24):
            handlers()
            body = bytearray(656); struct.pack_into('<I', body, 0, upgrade_type); struct.pack_into('<Q', body, position, C.addressof(name))
            keep = buf(1024, bytes(body))
            x.prime(); handle = v50(x.uid, keep); error = None if handle >= 0 else x.error()
            time.sleep(1.6); states = [state(handle), progress(handle)] if handle >= 0 else None
            rows.append({'api': 'v50', 'type': upgrade_type, 'name_offset': position, 'handle_ok': handle >= 0, 'error': error, 'states': states,
                         'requests': x.requests(.3), 'raw': [{'command': c, 'stream': blob(r)} for c, r in x.device.raw]})
            if handle >= 0:
                close(handle)
    for upgrade_type in (0, 1):
        handlers()
        handle = v40(x.uid, upgrade_type, str(path).encode('mbcs'), None, 0); time.sleep(1.6)
        rows.append({'api': 'v40', 'type': upgrade_type, 'handle_ok': handle >= 0, 'states': [state(handle), progress(handle)] if handle >= 0 else None,
                     'requests': x.requests(.3), 'raw': [{'command': c, 'stream': blob(r)} for c, r in x.device.raw]})
        if handle >= 0:
            close(handle)
    return {'firmware_seed': 'firmware', 'firmware_length': len(firmware), 'rows': rows}


HARD_EXIT = {'upgrade_newer'}  # cases whose SDK calls may never return: the child exits without cleanup
CASE_TIMEOUT = {'upgrade_newer': 240}


@case
def upgrade_newer(x):
    """Newer upgrade form after an acknowledged 0x11124c (0x11124d): what the SDK streams per device block.

    In the exploration run NET_DVR_Upgrade did not always return on this form: each call runs in
    a daemon thread joined with a timeout, and the child process exits without SDK cleanup.
    """
    import threading
    firmware = random.Random('firmware').randbytes(5000)
    path = x.workdir / 'firmware.bin'; path.write_bytes(firmware)
    up = x.fn('NET_DVR_Upgrade', [I32, C.c_char_p]); state = x.fn('NET_DVR_GetUpgradeState', [I32]); progress = x.fn('NET_DVR_GetUpgradeProgress', [I32])
    P = struct.pack
    plans = {'one_block': [oracle.block(0)], 'three_blocks': [oracle.block(0)] * 3, 'block_then_kind1': [oracle.block(0), oracle.block(1)],
             'block_then_kind2': [oracle.block(0), oracle.block(2)], 'block_offset1024': [oracle.block(0), oracle.block(0, P('!I', 1024))],
             'six_blocks': [oracle.block(0)] * 6}
    newer = []
    for label, plan in plans.items():
        def script(conn, plan=plan):
            conn.sendall(ACK); got = []
            for item in plan:
                time.sleep(.1); conn.sendall(item); got.append(recv_some(conn, .5))
            return [g.hex() if len(g) <= 64 else {'len': len(g), 'sha256': sha(g), 'head': g[:8].hex()} for g in got]
        x.device.handlers.clear(); x.device.raw.clear()
        x.device.handlers[0x113028] = lambda p, d: ACK; x.device.handlers[0x11124c] = lambda p, d: ACK
        x.device.handlers[0x11124d] = lambda p, d, s=script: Dialog(s, timeout=3.0, linger=.5)
        box = {}
        thread = threading.Thread(target=lambda: box.setdefault('handle', up(x.uid, str(path).encode('mbcs'))), daemon=True)
        thread.start(); thread.join(12)
        handle = box.get('handle')
        time.sleep(.5)
        states = [state(handle), progress(handle)] if handle is not None and handle >= 0 else None
        newer.append({'case': label, 'returned': handle is not None, 'handle_ok': handle is not None and handle >= 0, 'states': states,
                      'requests': x.requests(), 'dialog': [r for c, r in x.device.raw]})
        if handle is None:
            break  # the SDK is stuck inside NET_DVR_Upgrade: later calls would queue behind it
    chunks = [{'index': i, 'sha256': sha(struct.pack('!I', 1028) + firmware[40 + 1024 * i:40 + 1024 * (i + 1)])} for i in range(5)]
    return {'firmware_seed': 'firmware', 'firmware_length': len(firmware), 'newer_form': newer, 'expected_chunks': chunks}


SADP_LIST_OUT = 12 + 956


@case
def sadp_maps(x):
    """GetSadpInfoList entry map and UpdateSadpInfo tail map (loopback, synthetic)."""
    listing = x.fn('NET_DVR_GetSadpInfoList', [I32, VP])

    def run_list(entry, count=1, extra=b''):
        body = struct.pack('!I', count) + bytes(entry) + extra
        x.device.handlers[0x1110e6] = lambda p, d, b=body: oracle.frame(1, 1, b)
        out = buf(1 << 21, fill=b'\xee'); ok = listing(x.uid, out); x.requests()
        return out.raw[:SADP_LIST_OUT * 2] if ok else None

    result = {'list': learn_map(lambda e: run_list(e), 256, SADP_LIST_OUT, 'sadp')}
    two = run_list(bytes(range(256)), 2, bytes(reversed(range(256))))
    result['list_two'] = {'entries': [bytes(range(256)).hex(), bytes(reversed(range(256))).hex()], 'output': None if two is None else blob(two[:12 + 2 * 956])}
    update = x.fn('NET_DVR_UpdateSadpInfo', [I32, VP, VP])

    def run_update(second, first=b''):
        ok = update(x.uid, buf(4096, first), buf(4096, bytes(second))); requests = x.requests()
        return bytes.fromhex(requests[0]['tail']) if ok and len(requests) == 1 else None

    result['update'] = learn_map(run_update, 1024, 360, 'sadpupd')
    result['update_request'] = None
    update(x.uid, buf(4096), buf(4096)); requests = x.requests()
    if requests:
        result['update_request'] = {key: requests[0][key] for key in ('command', 'family', 'size', 'channel_be16')}
    passwords = []
    for n in (0, 1, 2, 3, 11, 12, 13, 16, 32, 100):
        secret = bytes(65 + i % 26 for i in range(n))
        tail = run_update(bytes(1024), secret)
        passwords.append({'length': n, 'tail_head': tail[:136].hex() if tail else None, 'rest_zero': bool(tail) and not any(tail[136:])})
    second = random.Random('sadp-combined').randbytes(1024)
    combined = run_update(second, b'Synthetic12')
    result['update_password'] = passwords
    result['update_combined'] = {'first': b'Synthetic12'.hex(), 'second': second.hex(), 'tail': combined.hex() if combined else None}
    return result


STD_REPLY_CASES = ('ack', 'empty_ok', 'status0', 'status2', 'status3', 'status4', 'status13', 'status23', 'close', 'rs1', 'rs4', 'rs6', 'text', 'bad_descriptor')


def _response_status(code, sub='ok'):
    return ('<?xml version="1.0" encoding="UTF-8"?><ResponseStatus version="2.0"><statusCode>%d</statusCode>'
            '<subStatusCode>%s</subStatusCode></ResponseStatus>' % (code, sub)).encode()


@case
def std_write_replies(x):
    """SetSTDConfig (3729) / STDControl (5227) result for each reply shape (XML data type)."""
    replies = {'ack': ACK, 'empty_ok': oracle.frame(1, 1), 'status0': oracle.frame(1, 0), 'status2': oracle.frame(1, 2), 'status3': oracle.frame(1, 3),
               'status4': oracle.frame(1, 4), 'status13': oracle.frame(1, 13), 'status23': oracle.frame(1, 23), 'close': None,
               'rs1': tunnel(_response_status(1)), 'rs4': tunnel(_response_status(4, 'invalidOperation')), 'rs6': tunnel(_response_status(6, 'badParameters')),
               'text': tunnel(b'hello'), 'bad_descriptor': oracle.frame(1, 1, b'\x05\0\0\0' + bytes(8))}
    rows = []
    for api, command in (('set', 3729), ('control', 5227)):
        for label in STD_REPLY_CASES:
            reply = replies[label]
            x.device.handlers[0x117001] = lambda p, d, r=reply: r
            keep = [buf(64, struct.pack('<I', 1)), buf(4096, fill=b'\xee'), buf(4096, XML), buf(4096)]
            if api == 'set':
                s = StdConfig(); fn = x.fn('NET_DVR_SetSTDConfig', [I32, U32, C.POINTER(StdConfig)]); s.lpOutBuffer = C.cast(keep[3], VP); s.dwOutSize = 4096
            else:
                s = StdControl(); fn = x.fn('NET_DVR_STDControl', [I32, U32, C.POINTER(StdControl)])
            s.lpCondBuffer = C.cast(keep[0], VP); s.dwCondSize = 4; s.lpStatusBuffer = C.cast(keep[1], VP); s.dwStatusSize = 4096
            s.lpXmlBuffer = C.cast(keep[2], VP); s.dwXmlSize = len(XML); s.byDataType = 1
            x.prime(); ok = fn(x.uid, command, C.byref(s)); error = None if ok else x.error()
            rows.append({'api': api, 'command': command, 'reply': label, 'reply_hex': None if reply is None else reply.hex(), 'ok': bool(ok), 'error': error,
                         'status_written': keep[1].raw[:8] != b'\xee' * 8, 'requests': len(x.requests())})
    return {'rows': rows}


# ====================================================================== local (no login)

def local(args):
    """Runtime functions without login or socket: return values and last errors."""
    sdk = oracle.Sdk.load(args.sdk_dir)
    rows = []

    def record(name, call, *, kind='bool'):
        sdk.fn('NET_DVR_FindNextLog_V30', [I32, VP], I32)(-1, buf(16))
        primed = sdk.last_error()
        try:
            value = call()
        except OSError as fault:
            rows.append({'name': name, 'fault': str(fault)}); return
        rows.append({'name': name, 'return': value if not isinstance(value, bytes) else value.hex(), 'error_after': sdk.last_error(), 'primed': primed})

    def model_code():
        module, error = U32(0xAA), U32(0xBB)
        result = sdk.fn('NET_DVR_GetLastErrorModelCode', [C.POINTER(U32), C.POINTER(U32)], I32)(C.byref(module), C.byref(error))
        return [result, module.value, error.value]
    record('GetLastErrorModelCode', model_code)
    record('GetLastErrorModelCode_null', lambda: sdk.fn('NET_DVR_GetLastErrorModelCode', [VP, VP], I32)(None, None))
    for args_ in ((0, 0, 0, 0, 0), (1, 0, 1, 0, 0), (3, 1, 1, 0, 0), (5, 0, 0, 0, 0), (6, 0, 1, 0, 0), (0xFFFFFFFF, 2, 1, 0, 0)):
        record('SetLogPrintAction%s' % (args_,), lambda a=args_: sdk.fn('NET_DVR_SetLogPrintAction', [U32, U32, I32, I32, I32], I32)(*a))
    for value in (0, 1, 1024, 0xFFFFFFFF):
        record('SetDevXmlLen(%d)' % value, lambda v=value: sdk.fn('NET_DVR_SetDevXmlLen', [U32], I32)(v))
    record('SetSDKSecretKey(-1,null)', lambda: sdk.fn('NET_DVR_SetSDKSecretKey', [I32, VP], I32)(-1, None))
    record('SetSDKSecretKey(0,"abc")', lambda: sdk.fn('NET_DVR_SetSDKSecretKey', [I32, C.c_char_p], I32)(0, b'abcdefgh'))
    record('SetSimAbilityPath(null,null)', lambda: sdk.fn('NET_DVR_SetSimAbilityPath', [VP, VP], I32)(None, None))
    record('SetSimAbilityPath(missing)', lambda: sdk.fn('NET_DVR_SetSimAbilityPath', [C.c_char_p, C.c_char_p], I32)(b'C:\\missing\\sim.xml', b'C:\\missing\\'))
    record('IsSupport', lambda: sdk.fn('NET_DVR_IsSupport', [], U32)())
    path = buf(256, fill=b'\xee')
    record('GetOverlayFontPath', lambda: [sdk.fn('NET_DVR_GetOverlayFontPath', [VP], I32)(path), path.raw[:16].hex()])
    record('SetOverlayFontPath(null)', lambda: sdk.fn('NET_DVR_SetOverlayFontPath', [VP], I32)(None))
    record('SetOverlayFontPath("x")', lambda: sdk.fn('NET_DVR_SetOverlayFontPath', [C.c_char_p], I32)(b'C:\\missing\\font.ttf'))
    record('GetOverlayFontPath_after', lambda: [sdk.fn('NET_DVR_GetOverlayFontPath', [VP], I32)(path), path.raw[:24]])
    for show in (0, 1, 2, 99):
        record('SetShowMode(%d)' % show, lambda s=show: sdk.fn('NET_DVR_SetShowMode', [U32, U32], I32)(s, 0x00FF00FF))
    record('SetDVRMessage(0,null)', lambda: sdk.fn('NET_DVR_SetDVRMessage', [U32, VP], I32)(0, None))
    record('SetDVRMessage(1024,null)', lambda: sdk.fn('NET_DVR_SetDVRMessage', [U32, VP], I32)(1024, None))
    record('ReleaseSDKMemPool(null)', lambda: sdk.fn('NET_DVR_ReleaseSDKMemPool', [VP], I32)(None))
    record('LoadAllCom', lambda: sdk.fn('NET_DVR_LoadAllCom', [], I32)())
    record('LoadAdditionalLib(0,null)', lambda: sdk.fn('NET_DVR_LoadAdditionalLib', [U32, VP], I32)(0, None))
    for row in rows:
        if isinstance(row.get('return'), list):
            row['return'] = [item.hex() if isinstance(item, bytes) else item for item in row['return']]
    sdk.cleanup()
    # IsSupport is gated by NET_DVR_Init like the other runtime calls (round 11 ter): after Cleanup
    record('IsSupport_after_cleanup', lambda: sdk.fn('NET_DVR_IsSupport', [], U32)())
    return {'rows': rows}


# ====================================================================== generate

LAYOUTS = ROOT / 'localcamhub_app/cameras/hikvision/camera_native_fn_layouts.py'
VIEW_SOURCES = {'work_state': ('NET_DVR_GetDVRWorkState', 0x40000), 'upnp_nat': ('NET_DVR_GetUpnpNatState', 0x11610d),
                'rtsp': ('NET_DVR_GetRtspConfig', 0x20c02), 'device_status_1618': ('NET_DVR_GetDeviceStatus', 0x1119b1)}
UNTOUCHED = 0xEE  # output buffers were pre-filled with 0xEE: constant 0xEE = byte not written by the SDK


def _std_template(texts):
    """(method, path template) from the request lines for channels 1, 2 and 37, or None."""
    a, b, c = texts['1'], texts['2'], texts['37']
    if a == b == c:
        return a.split(' ', 1)[0], a.split(' ', 1)[1].replace('{', '{{').replace('}', '}}')
    prefix = 0
    while prefix < min(len(b), len(c)) and b[prefix] == c[prefix]:
        prefix += 1
    while prefix and b[prefix - 1].isdigit():
        prefix -= 1
    for value, text in (('2', b), ('37', c), ('1', a)):
        if not text.startswith(value, prefix):
            return None
    suffix = b[prefix + 1:]
    template = b[:prefix].replace('{', '{{').replace('}', '}}') + '{channel}' + suffix.replace('{', '{{').replace('}', '}}')
    for value, text in (('1', a), ('2', b), ('37', c)):
        if template.format(channel=value) != text:
            return None
    method, path = template.split(' ', 1)
    return method, path


UPLOAD_NAME = b'up.bin'
UPLOAD_SIZE = 3000
TRANSFER_INPUT = {'upload': 1, 'download': 7}


def transfer_tail(form, name, size, value):
    """Rebuild a transfer request tail of a classified form (see generate)."""
    if form == 'none':
        return b''
    if form == 'size':
        return struct.pack('!I', size)
    if form == 'name36_size':
        return name[:36].ljust(36, b'\0') + struct.pack('!I', size)
    if form == 'name64_size':
        return name[:64].ljust(64, b'\0') + struct.pack('!I', size)
    if form == 'size_name64':
        return struct.pack('!I', size) + name[:64].ljust(64, b'\0')
    if form == 'input4':
        return struct.pack('<I', value)
    if form == 'input_be32':
        return struct.pack('!I', value)
    if form == 'input_be32_size':
        return struct.pack('!II', value, size)
    if form == 'h72_size_name64':
        return struct.pack('!HHI', 72, 0, size) + name[:64].ljust(64, b'\0')
    raise ValueError(form)


TRANSFER_FORMS = ('none', 'size', 'name36_size', 'name64_size', 'size_name64', 'input4', 'input_be32', 'input_be32_size', 'h72_size_name64')


def classify_transfers(rows, kind):
    table = {}
    for row in rows:
        if len(row['requests']) != 1:
            continue
        request = row['requests'][0]
        tail = bytes.fromhex(request['tail']) if isinstance(request['tail'], str) else None
        if tail is None or request['family'] != FAMILY_WORD or request['channel_be16'] != 0:
            continue
        for form in TRANSFER_FORMS:
            if transfer_tail(form, UPLOAD_NAME, UPLOAD_SIZE, TRANSFER_INPUT[kind]) == tail:
                table[row['type']] = (request['command'], form); break
    return table


FAMILY_WORD = 0x63000000


def std_rule(row, api, channel, xml=b''):
    """The native STD request rule (camera_native_fn_std.request), for the generator check."""
    from localcamhub_app.cameras.hikvision import camera_native_stdxml as stdxml
    method, template, header, family_one, family_other = row
    line = ('%s %s\r\n' % (method, template.format(channel=channel))).encode('ascii')
    tail = b'\0' * 8 + stdxml._block(line) + (stdxml._block(xml) if api in ('set', 'control') and xml else b'')
    word = 0x117000 if api in ('get', 'ability') else 0x117001
    return word, family_one if channel == 1 else family_other, channel if header else 0, tail


def explain_float_fields(segments):
    """Four consecutive unmapped ('x') output bytes -> candidate ('f1000': LE float32 of the BE32
    at the same body offset / 1000). The candidate is kept only if every check body of the view
    reproduces the SDK output (verified by the caller). Returns (segments, bytes replaced)."""
    out, replaced, index = [], 0, 0
    while index < len(segments):
        run = segments[index:index + 4]
        if len(run) == 4 and all(item[2] == 'x' and item[1] == 1 for item in run) and \
                [item[0] for item in run] == list(range(run[0][0], run[0][0] + 4)):
            out.append((run[0][0], 4, 'f1000', run[0][0], 1)); replaced += 4; index += 4
            continue
        out.append(segments[index]); index += 1
    return out, replaced


def remote_control_table(rows):
    """REMOTE_CONTROL entries whose map reproduces every check tail byte for byte."""
    from localcamhub_app.cameras.hikvision import camera_native_fn_common as common
    table = {}
    for row in rows:
        command = row['command']
        lengths = row.get('lengths', {})
        if row.get('request') is None:
            if lengths and all(ok and count == 0 for ok, _error, count in lengths.values()):
                table[command] = 'local'
            continue
        learned = row.get('map') or {}
        if learned.get('unmapped') != 0 or 'segments' not in learned or not learned['checks']:
            continue
        segments = [tuple(item) for item in learned['segments']]
        if any(item[2] not in ('w', 'c', 'v4', 'v6') for item in segments):
            continue
        if not all(check['tail'] is not None and
                   common.apply_segments(segments, bytes.fromhex(check['body']), learned['out_size']).hex() == check['tail']
                   for check in learned['checks']):
            continue
        request = row['request']
        # family must be constant; the header channel is constant or the LE16 at one input offset
        # (the same offset for every check structure: zero, 0xFF and two random ones)
        if any(check.get('family') != request['family'] for check in learned['checks']):
            continue
        bodies = [(bytes.fromhex(check['body']), check.get('channel_be16')) for check in learned['checks']]
        if all(value == request['channel_be16'] for _body, value in bodies):
            channel = request['channel_be16']
        else:
            offsets = [k for k in range(len(bodies[0][0]) - 1) if all(struct.unpack_from('<H', body, k)[0] == value for body, value in bodies)]
            if len(offsets) != 1:
                continue
            channel = ('le16', offsets[0])
        table[command] = {'wire': request['command'], 'family': request['family'], 'channel': channel,
                          'length': row['learn_length'], 'dwsize': not row['dwsize_zero_accepted'], 'tail': learned['out_size'],
                          'segments': segments, 'replies': {label: value[1] for label, value in sorted(row['replies'].items())}}
    return table


def checked_map(learned):
    """Segments of a learn_map() result when every check body reproduces the SDK output."""
    from localcamhub_app.cameras.hikvision import camera_native_fn_common as common
    if not learned or learned.get('unmapped') != 0 or not learned.get('segments'):
        return None
    segments = [tuple(item) for item in learned['segments']]
    keep = [item for item in segments if item[2] == 'c' and item[3] == UNTOUCHED]
    written = [item for item in segments if item not in keep]
    for check in learned['checks']:
        if check['output'] is None:
            return None
        built = bytearray(common.apply_segments(written, bytes.fromhex(check['body']), learned['out_size']))
        for start, length, _kind, _value, _step in keep:
            built[start:start + length] = bytes([UNTOUCHED]) * length
        expected = check['output']
        if (sha(built) != expected['sha256']) if isinstance(expected, dict) else (built.hex() != expected):
            return None
    return {'body': learned['size'], 'out': learned['out_size'], 'segments': written, 'untouched': [(item[0], item[1]) for item in keep]}


def generate(args):
    data = json.loads(Path(args.fixtures).read_text(encoding='utf-8'))['cases']
    from localcamhub_app.cameras.hikvision import camera_native_fn_common as config
    views = {}
    for name, (function, command) in VIEW_SOURCES.items():
        view = data['device_views'][name]['view']
        segments = [tuple(item) for item in view['segments'] or ()]
        segments, unexplained = explain_float_fields(segments)
        if view['unmapped'] != unexplained or not segments:
            continue
        keep = [item for item in segments if item[2] == 'c' and item[3] == UNTOUCHED]
        written = [item for item in segments if item not in keep]
        good = True
        for check in view['checks']:
            if not check['ok']:
                good = False; break
            built = bytearray(config.apply_segments(written, bytes.fromhex(check['body']), view['out_size']))
            for start, length, _kind, _value, _step in keep:
                built[start:start + length] = bytes([UNTOUCHED]) * length
            expected = check['output']
            good = good and (sha(built) == expected['sha256'] if isinstance(expected, dict) else built.hex() == expected)
        if good:
            views[name] = {'function': function, 'command': command, 'body': view['size'], 'out': view['out_size'],
                           'segments': written, 'untouched': [(item[0], item[1]) for item in keep]}
    std = {}
    for command, lines in sorted(data['std_channels']['table'].items(), key=lambda item: int(item[0])):
        if not all(len(lines[key]) == 1 for key in ('1', '2', '37')):
            continue
        texts = {key: bytes.fromhex(lines[key][0]['tail'])[20:].split(b'\r\n')[0].decode('ascii') for key in ('1', '2', '37')}
        form = _std_template(texts)
        if form is None:
            continue
        scan = data['std_scan']['table'].get(command, {})
        header = [lines[key][0]['channel_be16'] for key in ('1', '2', '37')]
        families = [lines[key][0]['family'] for key in ('1', '2', '37')]
        if header not in ([0, 0, 0], [1, 2, 37]) or families[1] != families[2]:
            continue
        row = (form[0], form[1], header == [1, 2, 37], families[0], families[1])
        # Keep only the functions whose request the native rule rebuilds byte for byte.
        apis = []
        for name, hit in sorted(scan.items()):
            if not isinstance(hit, dict) or len(hit.get('requests', [])) != 1:
                continue
            request = hit['requests'][0]
            expected = std_rule(row, name, 1, XML if name in ('set', 'control') else b'')
            if (request['command'], request['family'], request['channel_be16']) == expected[:3] and \
                    isinstance(request['tail'], str) and request['tail'] == expected[3].hex() or \
                    isinstance(request['tail'], dict) and request['tail']['sha256'] == sha(expected[3]) and \
                    (request['command'], request['family'], request['channel_be16']) == expected[:3]:
                apis.append(name)
        channel_api = lines['1'][0]['command'] == 0x117000 and 'get' or 'control'
        consistent = all((lines[key][0]['command'], lines[key][0]['family'], lines[key][0]['channel_be16']) ==
                         std_rule(row, channel_api, int(key), XML if channel_api == 'control' else b'')[:3] and
                         lines[key][0]['tail'] == std_rule(row, channel_api, int(key), XML if channel_api == 'control' else b'')[3].hex()
                         for key in ('1', '2', '37'))
        if not apis or not consistent:
            continue
        std[int(command)] = row + (tuple(apis),)
    out = ['# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception',
           '"""GENERATED by tools/fn_maintenance_sdk_capture.py generate from test_fn_maintenance_sdk_fixtures.json.',
           '',
           'VIEWS: reply body -> SDK output structure, learned from index patterns on the loopback bench and',
           'checked on random and all-0xFF bodies (segments as in camera_native_fn_common.apply_segments;',
           '``untouched`` = output bytes the SDK did not write). STD: dwCommand -> (method, ISAPI path template,',
           'channel in header bytes 30:32, family word for channel 1, family word for other channels, the STD',
           'functions that sent a request), measured with conditions 1, 2 and 37. Do not edit by hand.',
           '"""', '', 'VIEWS = {']
    for name, view in sorted(views.items()):
        out.append('    %r: %r,' % (name, view))
    out += ['}', '', 'STD = {']
    for command, row in sorted(std.items()):
        out.append('    %d: %r,' % (command, row))
    out += ['}', '']
    uploads = classify_transfers(data['files']['upload_types'], 'upload')
    downloads = classify_transfers(data['files']['download_types'], 'download')
    out += ['# UploadFile_V40 type -> (wire command, tail form); measured with the file name up.bin, 3,000 bytes',
            '# and an input buffer whose first DWORD is 1 (see tools/fn_maintenance_sdk_capture.transfer_tail).',
            'UPLOAD_TYPES = {']
    for key, row in sorted(uploads.items()):
        out.append('    %d: (0x%x, %r),' % (key, row[0], row[1]))
    out += ['}', '', '# StartDownload type -> (wire command, tail form); input buffer first DWORD 7.', 'DOWNLOAD_TYPES = {']
    for key, row in sorted(downloads.items()):
        out.append('    %d: (0x%x, %r),' % (key, row[0], row[1]))
    out += ['}', '']
    maps = {}
    for name, source, used in (('WORKSTATE_V40', ('dev_state', 'map'), 568), ('SADP_LIST', ('sadp_maps', 'list'), 256),
                               ('SADP_UPDATE', ('sadp_maps', 'update'), None)):
        learned = data.get(source[0], {}).get(source[1])
        checked = checked_map(learned)
        if checked is not None:
            maps[name] = dict(checked, used=used)
    out += ['# Byte maps (segments as in camera_native_fn_common.apply_segments; ``untouched`` = output bytes the',
            '# SDK did not write): WORKSTATE_V40 = 0x111070 reply body -> NET_DVR_WORKSTATE_V40 (callback of',
            '# StartGetDevState, one-channel synthetic login), SADP_LIST = one 256-byte wire entry -> the first',
            '# 968 bytes of the GetSadpInfoList output, SADP_UPDATE = second UpdateSadpInfo argument -> request tail.',
            'MAPS = {']
    for name, item in sorted(maps.items()):
        out.append('    %r: %r,' % (name, item))
    out += ['}', '']
    remote = remote_control_table(data.get('remote_control_maps', {}).get('rows', []))
    out += ['# NET_DVR_RemoteControl dwCommand -> measured form (case remote_control_maps): "local" = TRUE without any',
            '# request; else wire command, family word, header channel, learned input length (the SDK reads the',
            '# structure beyond a shorter declared length), dwSize required, request tail size, input -> tail',
            '# segments (zero unmapped bytes, checked on zero/0xFF/random structures) and the result of each reply',
            '# shape (None = TRUE, else the SDK error).',
            'REMOTE_CONTROL = {']
    for command, row in sorted(remote.items()):
        out.append('    %d: %r,' % (command, row))
    out += ['}', '']
    LAYOUTS.write_bytes('\n'.join(out).encode('utf-8'))
    print('remote_control', len(remote), 'of', len(data.get('remote_control_maps', {}).get('rows', [])))
    print('maps', sorted(maps))
    print('views', sorted(views), 'std', len(std), 'of', len(data['std_channels']['table']),
          'uploads', len(uploads), 'of', len(data['files']['upload_types']), 'downloads', len(downloads), 'of', len(data['files']['download_types']))
    return 0


# ====================================================================== driver

def worker(args):
    oracle.FakeDevice = RawDevice
    bench_args = argparse.Namespace(sdk_dir=args.sdk_dir)
    try:
        with tempfile.TemporaryDirectory() as workdir:
            if args.worker == 'local':
                data = local(bench_args)
            else:
                with oracle.bench(bench_args) as (sdk, device, uid):
                    data = CASES[args.worker](Ctx(sdk, device, uid, workdir))
                    if args.worker in HARD_EXIT:
                        Path(args.out).write_text(json.dumps(data, default=str), encoding='utf-8')
                        sys.stdout.flush(); os._exit(0)
    except oracle.LoginUnavailable as error:
        Path(args.out).write_text(json.dumps({'not_captured': str(error)}), encoding='utf-8')
        print('NOT CAPTURED: bench login refused:', error, file=sys.stderr)
        return 2
    Path(args.out).write_text(json.dumps(data, default=str), encoding='utf-8')
    return 0


def capture(args):
    """Run the cases, then replace the fixture atomically, and only when every case ran.

    A failed bench login (LoginUnavailable), a crashed case or a timeout leaves the existing
    fixture untouched and exits with status 2; ``--only`` replaces only the listed cases of an
    otherwise unchanged fixture.
    """
    names = args.only.split(',') if args.only else list(CASES) + ['local', 'std_scan']
    unknown = [name for name in names if name not in CASES and name not in ('local', 'std_scan')]
    if unknown:
        raise SystemExit('Unknown case(s): %s' % ', '.join(unknown))
    previous = json.loads(Path(args.out).read_text(encoding='utf-8')) if Path(args.out).is_file() else {}
    cases = dict(previous.get('cases', {}))
    failed = []
    for name in names:
        if name == 'std_scan':
            cases['std_scan'] = std_scan(argparse.Namespace(sdk_dir=args.sdk_dir, journal=args.journal, scan_from=args.scan_from, scan_to=args.scan_to))
            print('std_scan', len(cases['std_scan']['table']), 'commands answered'); continue
        with tempfile.TemporaryDirectory() as temp:
            out = Path(temp) / 'case.json'
            try:
                process = subprocess.run([sys.executable, '-W', 'ignore', __file__, 'worker', '--worker', name, '--sdk-dir', args.sdk_dir, '--out', str(out)],
                                         capture_output=True, text=True, timeout=CASE_TIMEOUT.get(name, 1800))
            except subprocess.TimeoutExpired:
                failed.append((name, 'timeout')); print(name, 'timeout'); continue
            if process.returncode or not out.is_file():
                failed.append((name, 'SDK process exit %s: %s' % (process.returncode, process.stderr[-300:].strip()))); print(name, 'crash'); continue
            result = json.loads(out.read_text(encoding='utf-8'))
            if isinstance(result, dict) and 'not_captured' in result:
                failed.append((name, result['not_captured'])); print(name, 'not captured'); continue
            cases[name] = result
            print(name, 'ok')
    if failed:
        for name, reason in failed:
            print('NOT CAPTURED', name, '-', reason, file=sys.stderr)
        print('Fixture left unchanged:', args.out, file=sys.stderr)
        return 2
    sdk_hash = hashlib.sha256((Path(args.sdk_dir) / 'HCNetSDK.dll').read_bytes()).hexdigest()
    data = {'reference_sdk': 'HCNetSDK V6.1.9.4', 'DLL_sha256': sdk_hash, 'loopback_peer_only': True, 'synthetic_only': True,
            'not_recorded': 'auth word (header 8:12), client MAC (24:30), RSA keys sent by the SDK', 'cases': dict(sorted(cases.items()))}
    target = Path(args.out)
    temporary = target.with_name(target.name + '.partial')
    temporary.write_text(json.dumps(data, indent=1, sort_keys=True) + '\n', encoding='utf-8')
    os.replace(temporary, target)
    print('Written', args.out)
    return 0


def compare(args):
    import unittest
    suite = unittest.defaultTestLoader.discover(str(ROOT / 'tests'), pattern='test_native_fn_maintenance.py')
    return 0 if unittest.TextTestRunner(verbosity=1).run(suite).wasSuccessful() else 1


def main():
    parser = argparse.ArgumentParser(description=__doc__.split('\n')[0])
    sub = parser.add_subparsers(dest='mode', required=True)
    run = sub.add_parser('capture'); run.add_argument('--sdk-dir', required=True); run.add_argument('--out', default=str(FIXTURE))
    run.add_argument('--only'); run.add_argument('--journal'); run.add_argument('--scan-from', type=int, default=0); run.add_argument('--scan-to', type=int, default=20000)
    child = sub.add_parser('worker'); child.add_argument('--worker', required=True); child.add_argument('--sdk-dir', required=True); child.add_argument('--out', required=True)
    scan = sub.add_parser('std-scan-worker'); scan.add_argument('--sdk-dir', required=True); scan.add_argument('--journal', required=True)
    scan.add_argument('--scan-from', type=int, default=0); scan.add_argument('--scan-to', type=int, default=20000)
    sub.add_parser('compare')
    gen = sub.add_parser('generate'); gen.add_argument('--fixtures', default=str(FIXTURE))
    args = parser.parse_args()
    return {'capture': capture, 'worker': worker, 'std-scan-worker': std_scan_worker, 'compare': compare, 'generate': generate}[args.mode](args)


if __name__ == '__main__':
    raise SystemExit(main())
