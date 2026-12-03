# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Owner-run original-SDK capture for the maintenance family (tools/sdk_families.py).

NOT part of the runtime package and never imported by it. Modes:

    python tools/maintenance_sdk_capture.py local    --sdk-dir <folder with HCNetSDK.dll>
    python tools/maintenance_sdk_capture.py capture  --sdk-dir <folder with HCNetSDK.dll> [--only NAME,...]
    python tools/maintenance_sdk_capture.py generate     # writes camera_native_maintenance_layouts.py
    python tools/maintenance_sdk_capture.py compare      # controls vs MEASURED_CONTROL_WIRE

``local`` never logs in and never opens a socket: in a freshly initialised SDK it
calls every maintenance function with an invalid first argument (user id or
handle -1, 0 and 7; no login exists in the process, so none of them is valid)
and records the return value, NET_DVR_GetLastError and the first output word.
Those are pure local argument checks of the SDK; they are written to
``test_maintenance_sdk_local_fixtures.json`` and compared by
``test_native_maintenance_sdk_fixtures`` with camera_native_maintenance.LOCAL_CONTRACT.

``capture`` logs the SDK in to the loopback FakeDevice of tools/sdk_oracle.py
(127.0.0.1 only, synthetic login; relay mode is deliberately not offered here),
one child process per command so that an SDK crash costs only that command. For
every GET identifier of the family it records the request the SDK emits (wire
command, family word, channel placement, tail), searches the one reply length the
SDK accepts (it answers error 6 below and 43 above it), learns which reply byte
lands in each SDK-structure byte from index patterns (copies, constants, zero
defaults, IPv4/IPv6 text) and checks that map on random synthetic bodies and an
all-0xFF body. For each SET it does the same from SDK-structure inputs to the
request tail, checked on the SDK's own view of synthetic GET replies. Controls
(reboot, shutdown, restore, save, format, DVR record) are called once each; the
fake peer answers a positive ACK, so they only ever reach 127.0.0.1. Results go
to ``test_maintenance_sdk_capture_fixtures.json``. Without a bench login the mode
prints "NOT CAPTURED" and exits with status 2 without writing anything; fixtures and
the generated module are replaced atomically, only after a complete run.
Only tails, sizes, command/family words and header bytes 30:32 are compared: the
SDK sends its client MAC at 24:30 and an auth word the native client does not use.

``generate`` turns the verified rows into camera_native_maintenance_layouts.py;
``compare`` checks the captured control requests against the native serializers.
"""
from __future__ import annotations
import argparse
import ctypes as C
import json
from pathlib import Path
import struct
import sys
import time

ROOT = Path(__file__).resolve().parents[1]
for _path in (ROOT, ROOT / 'tools'):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))
import sdk_oracle as oracle  # noqa: E402
from localcamhub_app.cameras.hikvision import camera_native_maintenance as target  # noqa: E402
import capture_io as cio  # noqa: E402

LOCAL_FIXTURE = ROOT / 'tests' / 'fixtures' / 'test_maintenance_sdk_local_fixtures.json'
CAPTURE_FIXTURE = ROOT / 'tests' / 'fixtures' / 'test_maintenance_sdk_capture_fixtures.json'
INVALID_FIRST_ARGUMENTS = (-1, 0, 7)
POINTER_ARGUMENTS = 7


def _prime(sdk, error):
    """Leave a known NET_DVR_GetLastError value (12 or 47) using a harmless read-side call."""
    if error == 12:
        sdk.fn('NET_DVR_FindNextLog_V30', [oracle.I32, C.c_void_p], oracle.I32)(-1, C.create_string_buffer(65536))
    else:
        sdk.fn('NET_DVR_GetDVRWorkState_V30', [oracle.I32, C.c_void_p], oracle.I32)(0, C.create_string_buffer(65536))
    if sdk.last_error() != error:
        raise SystemExit('Could not prime the SDK error value %d.' % error)


def local(args):
    """Pure local SDK checks: no login, no socket, invalid first argument only.

    Some functions fail without touching the last error, so each call is made
    twice, after priming the last error with 12 and then with 47: when both runs
    report the primed value the function left the error unchanged ("unchanged").
    """
    sdk = oracle.Sdk.load(args.sdk_dir)
    rows = []
    try:
        for name in sorted(target.LOCAL_CONTRACT):
            if name in target.LOCAL_NOT_PROBED:
                continue
            for first in INVALID_FIRST_ARGUMENTS:
                seen = []
                for primed in (12, 47):
                    _prime(sdk, primed)
                    buffers = [C.create_string_buffer(65536) for _ in range(POINTER_ARGUMENTS)]
                    function = sdk.fn(name, [oracle.I32] + [C.c_void_p] * POINTER_ARGUMENTS, oracle.I32)
                    result = function(first, *[C.cast(item, C.c_void_p) for item in buffers])
                    seen.append((int(result), sdk.last_error(), struct.unpack_from('<i', buffers[0].raw)[0]))
                (result, first_error, output), (second_result, second_error, _) = seen
                error = 'unchanged' if (first_error, second_error) == (12, 47) else first_error
                if result != second_result or (error != 'unchanged' and first_error != second_error):
                    error = 'inconsistent'
                rows.append({'name': name, 'first_argument': first, 'return': result, 'error': error,
                             'first_output_word_le': output})
                print('%-32s %3d -> %3d error %s' % (name, first, result, error))
    finally:
        sdk.cleanup()
    data = {'reference_sdk': 'HCNetSDK V6.1.9.4 (DLL sha256 below)', 'DLL_sha256': sdk.dll_sha256,
            'login_performed': False, 'socket_opened': False, 'synthetic_only': True,
            'method': 'fresh NET_DVR_Init, invalid first argument, %d zeroed 64 KiB pointer arguments, '
                      'last error primed with 12 then 47 before each call' % POINTER_ARGUMENTS,
            'not_probed': {name: reason for name, reason in sorted(target.LOCAL_NOT_PROBED.items())},
            'cases': rows}
    cio.write_json_atomic(args.out, data, indent=1)
    print('Written', args.out)
    return 0


# ------------------------------------------------------------------ capture with login

import random  # noqa: E402
import sdk_families as families  # noqa: E402
from localcamhub_app.cameras.hikvision import camera_native_maintenance_config as config  # noqa: E402

MAX_BODY = 65536
SEEDS = (1, 2, 3)
OTHER = frozenset((oracle.LOGIN, oracle.LOGOUT))


def family_commands():
    """{name: SDK number} for every GET/SET identifier of the maintenance family."""
    data = families.load()
    numbers = {item['name']: int(item['reference_identifiers'][0]) for item in data['configuration_commands']
               if item.get('reference_identifiers')}
    return {name: numbers[name] for kind, name, family, _ in families.assignments(data)
            if kind == 'command' and family == 'maintenance' and name in numbers}


class Bench:
    def __init__(self, sdk, device, uid):
        self.sdk, self.device, self.uid = sdk, device, uid
        self.get = sdk.fn('NET_DVR_GetDVRConfig', [oracle.I32, oracle.U32, oracle.I32, C.c_void_p, oracle.U32, C.POINTER(oracle.U32)], oracle.I32)
        self.put = sdk.fn('NET_DVR_SetDVRConfig', [oracle.I32, oracle.U32, oracle.I32, C.c_void_p, oracle.U32], oracle.I32)

    def requests(self):
        time.sleep(.05)
        return [packet for packet in self.device.take() if struct.unpack_from('!I', packet, 12)[0] not in OTHER]

    def read(self, number, channel, body=None, wire=None):
        """One SDK GET. ``body`` is the fake reply body (None = 16-byte positive ACK)."""
        self.device.handlers.clear()
        if wire is not None and body is not None:
            self.device.handlers[wire] = lambda packet, device: oracle.frame(1, 1, body)
        buffer = C.create_string_buffer(MAX_BODY); returned = oracle.U32()
        ok = self.get(self.uid, number, channel, buffer, MAX_BODY, C.byref(returned))
        error = 0 if ok else self.sdk.last_error()
        return bool(ok), error, buffer.raw[:returned.value] if ok else b'', self.requests()

    def write(self, number, channel, abi):
        self.device.handlers.clear()
        ok = self.put(self.uid, number, channel, C.create_string_buffer(abi, len(abi)), len(abi))
        return bool(ok), 0 if ok else self.sdk.last_error(), self.requests()


def fields(packet):
    item = oracle.request_fields(packet)
    return {'command': item['command'], 'family': item['family'], 'size': item['size'],
            'channel_be16': item['channel_be16'], 'tail': item['tail'].hex()}


def channel_form(first, second):
    """Where the SDK put the channel, from requests made with channel 1 and 2."""
    a, b = bytes.fromhex(first['tail']), bytes.fromhex(second['tail'])
    header = (first['channel_be16'], second['channel_be16']) == (1, 2)
    tail = a[:4] == struct.pack('!I', 1) and b[:4] == struct.pack('!I', 2) and a[4:] == b[4:]
    if header and tail:
        return 'header_and_tail_be32'
    if header and a == b:
        return 'header'
    if tail and first['channel_be16'] == second['channel_be16']:
        return 'tail_be32'
    if a == b and first['channel_be16'] == second['channel_be16']:
        return 'none'
    return None


IPV4_TEXT = 16


def _dotted(field):
    text = field.split(b'\0', 1)[0]
    if field[len(text):] != bytes(len(field) - len(text)):
        return None
    parts = text.split(b'.')
    if len(parts) != 4 or not all(part.isdigit() and len(part) <= 3 and int(part) <= 255 for part in parts):
        return None
    return tuple(int(part) for part in parts)


IPV6_TEXT = 128


def _ipv6(field):
    import ipaddress
    text = field.split(b'\0', 1)[0]
    if not text or field[len(text):] != bytes(len(field) - len(text)):
        return None
    try:
        value = ipaddress.IPv6Address(text.decode('ascii'))
    except (ValueError, UnicodeError):
        return None
    return value.packed, text


def text_ipv6(patterns, outputs, cells):
    """Find 128-byte SDK fields holding 16 wire bytes as IPv6 text (format checked)."""
    explained = 0; i = 0
    while i < len(cells):
        if cells[i][0] != 'x' or i + IPV6_TEXT > len(cells):
            i += 1; continue
        found = None
        for start in range(i, max(-1, i - 4), -1):
            if start < i and cells[start][0] != 'c':
                break
            values = [_ipv6(item[start:start + IPV6_TEXT]) for item in outputs]
            if None in values:
                continue
            first = patterns[0]
            for k in range(len(first) - 15):
                if all(p[k:k + 16] == v[0] for p, v in zip(patterns, values)) and \
                        all(config.apply_segments([(0, IPV6_TEXT, 'v6', k, 1)], p, IPV6_TEXT) == o[start:start + IPV6_TEXT] for p, o in zip(patterns, outputs)):
                    found = (start, k); break
            if found:
                break
        if not found:
            i += 1; continue
        start, origin = found
        explained += sum(1 for item in cells[start:start + IPV6_TEXT] if item[0] == 'x')
        cells[start] = ('v6', (origin, 1))
        for j in range(start + 1, start + IPV6_TEXT):
            cells[j] = ('skip', 0)
        i = start + IPV6_TEXT
    return explained


def dotted_ipv4(patterns, outputs, cells):
    """Find 16-byte SDK fields holding four wire bytes as dotted text; update ``cells``.

    Returns how many previously unmapped cells were explained.
    """
    grams = {}
    for k in range(len(patterns[0]) - 3):
        grams.setdefault(tuple(patterns[0][k:k + 4]), []).append(k)
    explained = 0; i = 0
    while i < len(cells):
        if cells[i][0] != 'x':
            i += 1; continue
        found = None
        for start in range(i, max(-1, i - 4), -1):
            if start < i and cells[start][0] != 'c':
                break
            if start + IPV4_TEXT > len(cells):
                continue
            values = [_dotted(item[start:start + IPV4_TEXT]) for item in outputs]
            if None in values:
                continue
            for step in (1, -1):
                key = values[0] if step == 1 else values[0][::-1]
                for k in grams.get(key, []):
                    sources = [k + offset for offset in range(4)] if step == 1 else [k + 3 - offset for offset in range(4)]
                    if all(tuple(p[s] for s in sources) == v for p, v in zip(patterns, values)):
                        found = (start, sources[0], step); break
                if found:
                    break
            if found:
                break
        if not found:
            i += 1; continue
        start, origin, step = found
        explained += sum(1 for item in cells[start:start + IPV4_TEXT] if item[0] == 'x')
        cells[start] = ('v4', (origin, step))
        for j in range(start + 1, start + IPV4_TEXT):
            cells[j] = ('skip', 0)
        i = start + IPV4_TEXT
    return explained


def infer(patterns, outputs, size):
    """Map each output byte to the input byte it copies, or to a constant.

    ``patterns``: three inputs (index low byte, index high byte, random) of equal
    length; ``outputs``: what the SDK produced for each. Returns (segments, unmapped).
    """
    first, second, third = patterns
    index = {}
    for k in range(len(first)):
        key = (first[k], second[k], third[k])
        index[key] = None if (first[k] == second[k] == third[k] or key in index) else k
    cells = []; unmapped = 0
    for i in range(size):
        key = (outputs[0][i], outputs[1][i], outputs[2][i])
        if index.get(key) is not None:
            cells.append(('w', index[key]))
        elif key[0] == key[1] == key[2]:
            cells.append(('c', key[0]))
        else:
            cells.append(('x', 0)); unmapped += 1
    unmapped -= dotted_ipv4(patterns, outputs, cells)
    unmapped -= text_ipv6(patterns, outputs, cells)
    segments = []
    for i, (kind, value) in enumerate(cells):
        if kind == 'skip':
            continue
        if kind in ('v4', 'v6'):
            segments.append([i, IPV4_TEXT if kind == 'v4' else IPV6_TEXT, kind, value[0], value[1]]); continue
        if segments and kind != 'x' and segments[-1][2] not in ('v4', 'v6'):
            start, length, last_kind, origin, step = segments[-1]
            if start + length == i and kind == last_kind == 'c' and value == origin:
                segments[-1][1] += 1; continue
            if start + length == i and kind == last_kind == 'w':
                if length == 1 and value in (origin + 1, origin - 1):
                    segments[-1][1] = 2; segments[-1][4] = value - origin; continue
                if length > 1 and value == origin + step * length:
                    segments[-1][1] += 1; continue
        segments.append([i, 1, kind, value, 1])
    return [tuple(item) for item in segments], unmapped


def index_patterns(size, seed_text, keep=b''):
    """Three inputs whose (low, high, random) byte triple identifies every offset.

    The high pattern is offset by 0x5a so that short fields are rarely all zero
    (the SDK substitutes defaults for some zero fields, e.g. NTP port 123).
    """
    low = bytearray(k & 255 for k in range(size)); high = bytearray(((k >> 8) + 0x5a) & 255 for k in range(size))
    rand = bytearray(random.Random(seed_text).randbytes(size))
    for item in (low, high, rand):
        item[:len(keep)] = keep
    return [bytes(low), bytes(high), bytes(rand)]


def learn(run, size, keep, seed_text):
    """Learn the byte map of ``run`` (input bytes -> SDK output bytes or None)."""
    patterns = index_patterns(size, seed_text, keep)
    outputs = [run(item) for item in patterns]
    if any(item is None for item in outputs):
        return {'result': 'pattern_rejected'}
    out_size = len(outputs[0])
    if any(len(item) != out_size for item in outputs):
        return {'result': 'output_size_varies'}
    segments, unmapped = infer(patterns, outputs, out_size)
    zero = bytearray(size); zero[:len(keep)] = keep
    observed = run(bytes(zero)); rules = []
    if observed is not None and len(observed) == out_size:
        native = config.apply_segments(segments, bytes(zero), out_size)
        differ = {i for i in range(out_size) if native[i] != observed[i]}
        for start, length, kind, origin, step in segments:
            covered = differ & set(range(start, start + length))
            if kind == 'w' and length <= 8 and covered:
                rules.append((start, length, origin, step, observed[start:start + length].hex())); differ -= covered
    return {'result': 'learned', 'segments': segments, 'rules': rules, 'unmapped': unmapped, 'out_size': out_size}


def check(run, learned, inputs):
    rows = []
    for label, data in inputs:
        actual = run(data)
        native = config.apply_segments(learned['segments'], data, learned['out_size'], learned['rules'])
        rows.append({'input': label, 'SDK_accepted': actual is not None, 'sdk_sha256': config.digest(actual) if actual is not None else None,
                     'native_equal': actual == native})
    return rows


def search_size(bench, number, wire):
    """Smallest body length the SDK does not call too short (error 6), then its verdict."""
    def probe(size, header='u32'):
        return bench.read(number, 1, config.synthetic_body(number, 0, size, header), wire)
    low, high = 0, MAX_BODY - 1024
    ok, error, _, _ = probe(high)
    if ok or error != 43:
        return {'result': 'no_size_boundary', 'error_at_max': error}
    while low < high:
        middle = (low + high) // 2
        ok, error, _, _ = probe(middle)
        if not ok and error == 6:
            low = middle + 1
        else:
            high = middle
    verdicts = {}
    # 'none' first: a structure whose first word the SDK does not check needs no header.
    for header in ('none', 'u32', 'u16'):
        ok, error, abi, _ = probe(low, header)
        verdicts[header] = 0 if ok else error
        if ok:
            return {'result': 'accepted', 'wire_size': low, 'header': header, 'abi_size': len(abi), 'verdicts': verdicts}
    return {'result': 'boundary_not_accepted', 'wire_size': low, 'verdicts': verdicts}


def survey_get(bench, name, number):
    row = {'name': name, 'sdk': number}
    ok1, error1, _, sent1 = bench.read(number, 1)
    _ok2, _error2, _, sent2 = bench.read(number, 2)
    row['ack_only'] = {'SDK_bool': ok1, 'SDK_error': error1, 'requests_ch1': [fields(p) for p in sent1],
                       'requests_ch2': [fields(p) for p in sent2]}
    if len(sent1) != 1 or len(sent2) != 1:
        row['result'] = 'no_single_request'; return row
    first, second = row['ack_only']['requests_ch1'][0], row['ack_only']['requests_ch2'][0]
    row['wire'], row['family'], row['channel'] = first['command'], first['family'], channel_form(first, second)
    if row['channel'] is None or first['command'] != second['command'] or first['family'] != second['family']:
        row['result'] = 'request_form_unclear'; return row
    row['size'] = search_size(bench, number, row['wire'])
    if row['size']['result'] != 'accepted':
        row['result'] = 'reply_shape_not_found'; return row
    size, header, abi_size = row['size']['wire_size'], row['size']['header'], row['size']['abi_size']
    if not size or not abi_size:
        # The SDK accepted an empty body or reported no structure size: nothing to map.
        row['result'] = 'degenerate_empty_reply'; return row
    keep = config.header_bytes(header, size)

    def run(body):
        ok, _error, abi, _ = bench.read(number, 1, body, row['wire'])
        return abi if ok else None
    learned = learn(run, size, keep, 'get:%d' % number)
    if learned['result'] != 'learned' or learned['out_size'] != abi_size:
        row['result'] = 'pattern_rejected'; return row
    ones = bytearray(b'\xff' * size); ones[:len(keep)] = keep
    inputs = [('seed%d' % seed, config.synthetic_body(number, seed, size, header)) for seed in SEEDS] + [('ones', bytes(ones))]
    row.update(view=learned['segments'], view_rules=learned['rules'], view_unmapped=learned['unmapped'],
               checks=check(run, learned, inputs))
    row['result'] = 'verified' if learned['unmapped'] == 0 and all(item['native_equal'] for item in row['checks']) else 'view_mismatch'
    return row


def survey_set(bench, name, number, get_row):
    row = {'name': name, 'sdk': number}
    abi_size = ((get_row or {}).get('size') or {}).get('abi_size')
    if not abi_size:
        row['result'] = 'structure_size_unknown'; return row
    verified_get = bool(get_row and get_row.get('result') == 'verified')
    keep = struct.pack('<I', abi_size); views = []
    if verified_get:
        size = get_row['size']
        views = [config.apply_segments(get_row['view'], config.synthetic_body(get_row['sdk'], seed, size['wire_size'], size['header']),
                                       abi_size, get_row['view_rules']) for seed in (0,) + SEEDS]
        keep = keep if views[0][:4] == keep else b''
    sent = {}
    for channel in (1, 2):
        ok, error, packets = bench.write(number, channel, views[0] if verified_get else keep + bytes(abi_size - 4))
        sent[channel] = (ok, error, [fields(p) for p in packets])
    row['first_structure'] = {str(k): {'SDK_bool': v[0], 'SDK_error': v[1], 'requests': v[2]} for k, v in sent.items()}
    if len(sent[1][2]) != 1 or len(sent[2][2]) != 1:
        row['result'] = 'no_single_request'; return row
    first, second = sent[1][2][0], sent[2][2][0]
    row['wire'], row['family'], row['channel'] = first['command'], first['family'], channel_form(first, second)
    if row['channel'] is None:
        row['result'] = 'request_form_unclear'; return row
    skip = 32 + (4 if row['channel'] in ('tail_be32', 'header_and_tail_be32') else 0)

    def run(abi):
        _ok, _error, packets = bench.write(number, 1, abi)
        return packets[0][skip:] if len(packets) == 1 else None
    learned = learn(run, abi_size, keep, 'set:%d' % number)
    if learned['result'] != 'learned':
        row['result'] = learned['result']; return row
    if verified_get:
        inputs = [('sdk_view_of_synthetic_get_seed%d' % seed, view) for seed, view in zip(SEEDS, views[1:])]
    else:
        inputs = [('random%d' % seed, keep + random.Random('setcheck:%d:%d' % (number, seed)).randbytes(abi_size - len(keep))) for seed in SEEDS]
    ones = bytearray(b'\xff' * abi_size); ones[:len(keep)] = keep
    inputs.append(('ones', bytes(ones)))
    row.update(serialize=learned['segments'], serialize_rules=learned['rules'], serialize_unmapped=learned['unmapped'],
               body_size=learned['out_size'], abi_size=abi_size, checks=check(run, learned, inputs))
    equal = learned['unmapped'] == 0 and all(item['native_equal'] for item in row['checks'])
    # Random structures never contain valid text fields (addresses, names): without the
    # SDK's own view of a verified GET as input the serializer is not considered verified.
    row['result'] = ('verified' if verified_get else 'unconfirmed_without_verified_get') if equal else 'serialize_mismatch'
    return row


def capture_controls(bench):
    """Controls against the loopback fake peer (positive ACK for every unknown command)."""
    rows = []
    for name, call in target.CONTROL_CAPTURE_CALLS.items():
        bench.device.handlers.clear()
        function = bench.sdk.fn(call[0], [oracle.I32] + [oracle.I32] * (len(call) - 1), oracle.I32)
        result = function(bench.uid, *call[1:])
        error = bench.sdk.last_error() if result in (0, -1) else 0
        time.sleep(.5)
        packets = bench.requests()
        if call[0] == 'NET_DVR_FormatDisk' and result >= 0:
            bench.sdk.fn('NET_DVR_CloseFormatHandle', [oracle.I32], oracle.I32)(result)
        rows.append({'name': name, 'function': call[0], 'arguments': list(call[1:]), 'SDK_return': int(result), 'SDK_error': error,
                     'requests': [fields(p) for p in packets]})
        print('%-18s -> %d err %d %s' % (name, result, error, [hex(f['command']) for f in rows[-1]['requests']]), flush=True)
    return rows


def one(args):
    """Child process: one GET (with its SET) or the control batch; JSON row on stdout."""
    commands = family_commands()
    try:
        with oracle.bench(args) as (sdk, device, uid):
            bench = Bench(sdk, device, uid); device.take()
            if args.item == 'controls':
                result = {'controls': capture_controls(bench)}
            else:
                number = commands[args.item]
                result = {'row': survey_get(bench, args.item, number) if '_GET_' in args.item else None}
                if '_SET_' in args.item:
                    get_row = json.loads(sys.stdin.read() or 'null')
                    result['row'] = survey_set(bench, args.item, number, get_row)
            result['DLL_sha256'] = sdk.dll_sha256
    except oracle.LoginUnavailable as error:
        result = {'login_unavailable': str(error)}
    sys.stdout.write('\nRESULT ' + json.dumps(result) + '\n')
    return 0


def _child(args, item, get_row=None):
    import subprocess
    command = [sys.executable, str(Path(__file__).resolve()), 'one', '--sdk-dir', args.sdk_dir, '--item', item]
    try:
        done = subprocess.run(command, input=json.dumps(get_row), capture_output=True, text=True, timeout=600)
    except subprocess.TimeoutExpired:
        return {'row': {'result': 'sdk_timeout'}}
    marker = [line for line in done.stdout.splitlines() if line.startswith('RESULT ')]
    if done.returncode != 0 or not marker:
        return {'row': {'result': 'sdk_crashed', 'exit_code': done.returncode}}
    return json.loads(marker[-1][7:])


def compact(row):
    """Keep only the counts of a map that was not verified (it is never generated)."""
    if row.get('result') != 'verified':
        for key in ('view', 'view_rules', 'serialize', 'serialize_rules'):
            if row.get(key) is not None:
                row[key] = None
    return row


def capture(args):
    """Record what the SDK sends for each maintenance call; loopback fake peer only.

    One child process (and one bench login) per command, so that an SDK crash on
    synthetic input costs only that command; the crash is recorded, not hidden.
    """
    commands = family_commands(); ordered = sorted(commands.items(), key=lambda item: item[1])
    gets, sets, dll, controls = {}, {}, None, None
    only = set(args.only.split(',')) if args.only else None
    if only:
        # Re-run a subset and keep every other row of the existing fixture unchanged.
        previous = json.loads(Path(args.out).read_text(encoding='utf-8'))
        gets, sets, dll, controls = previous['gets'], previous['sets'], previous['DLL_sha256'], previous['controls']
    for name, number in ordered:
        if '_GET_' not in name or (only and name not in only):
            continue
        result = _child(args, name)
        if 'login_unavailable' in result:
            return cio.login_failed(result['login_unavailable'])
        dll = result.get('DLL_sha256', dll)
        gets[name] = dict(result['row'], name=name, sdk=number)
        print('%-48s %5d %s' % (name, number, gets[name]['result']), flush=True)
    for name, number in ordered:
        if '_SET_' not in name or (only and name not in only):
            continue
        get_row = gets.get(name.replace('_SET_', '_GET_', 1))
        result = _child(args, name, get_row)
        if 'login_unavailable' in result:
            return cio.login_failed(result['login_unavailable'])
        sets[name] = dict(result['row'], name=name, sdk=number)
        print('%-48s %5d %s' % (name, number, sets[name]['result']), flush=True)
    if not only or 'controls' in only:
        result = _child(args, 'controls')
        if 'login_unavailable' in result:
            return cio.login_failed(result['login_unavailable'])
        controls = result.get('controls', [])
    for row in list(gets.values()) + list(sets.values()):
        compact(row)
    data = {'loopback_peer_only': True, 'synthetic_only': True, 'no_camera_contacted': True, 'DLL_sha256': dll,
            'compared_fields': 'tail, size, command word, family word, header bytes 30:32 (not bytes 24:30 nor the auth word)',
            'gets': gets, 'sets': sets, 'controls': controls}
    cio.write_json_atomic(args.out, data, indent=1)
    print('Written', args.out, '- now run: python tools/maintenance_sdk_capture.py generate')
    return 0


LAYOUT_MODULE = ROOT / 'localcamhub_app/cameras/hikvision/camera_native_maintenance_layouts.py'


def generate(args):
    """Write camera_native_maintenance_layouts.py from the verified capture rows only."""
    data = json.loads(Path(args.fixtures).read_text(encoding='utf-8'))
    gets = {row['sdk']: {'name': row['name'], 'wire': row['wire'], 'family': row['family'], 'channel': row['channel'],
                         'wire_size': row['size']['wire_size'], 'header': row['size']['header'], 'abi_size': row['size']['abi_size'],
                         'view': [tuple(s) for s in row['view']], 'view_rules': [tuple(s) for s in row['view_rules']]} for row in data['gets'].values() if row['result'] == 'verified'}
    sets = {row['sdk']: {'name': row['name'], 'wire': row['wire'], 'family': row['family'], 'channel': row['channel'],
                         'abi_size': row['abi_size'], 'body_size': row['body_size'], 'serialize': [tuple(s) for s in row['serialize']],
                         'serialize_rules': [tuple(s) for s in row['serialize_rules']]}
            for row in data['sets'].values() if row['result'] == 'verified'}
    lines = ['# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception',
             '"""GENERATED by tools/maintenance_sdk_capture.py generate. Do not edit by hand.',
             '', 'Byte layouts measured from the original HCNetSDK V6.1.9.4 on a loopback fake peer with',
             'synthetic data only. Segments: (start, length, kind, origin, step); kind "w" copies',
             'input bytes (step +1 or -1), kind "c" writes the constant ``origin``.', '"""', '']
    for label, table in (('GETS', gets), ('SETS', sets)):
        lines.append('%s = {' % label)
        for number in sorted(table):
            lines.append('    %d: %r,' % (number, table[number]))
        lines.extend(['}', ''])
    cio.write_text_atomic(LAYOUT_MODULE, '\n'.join(lines))
    print('Written', LAYOUT_MODULE.name, '- %d GET and %d SET layouts' % (len(gets), len(sets)))
    return 0


def compare(args):
    path = Path(args.fixtures)
    if not path.is_file():
        print('NOT CAPTURED: %s does not exist.' % path.name)
        return 0
    data = json.loads(path.read_text(encoding='utf-8')); bad = []
    for row in data['controls']:
        if len(row['requests']) != 1:
            continue
        sent = row['requests'][0]; measured = target.MEASURED_CONTROL_WIRE.get(row['name'])
        if measured is None:
            bad.append((row['name'], 'SDK sent %#x/%#x: not in MEASURED_CONTROL_WIRE' % (sent['command'], sent['family'])))
        elif (sent['command'], sent['family']) != measured:
            bad.append((row['name'], 'wire command/family differ'))
        elif target.control_tail(row['name'], **dict(zip(target.CONTROLS[row['name']]['arguments'], row['arguments']))).hex() != sent['tail']:
            bad.append((row['name'], 'tail differs'))
    for name, reason in bad:
        print('MISMATCH', name, reason)
    print('%d controls, %d mismatches' % (len(data['controls']), len(bad)))
    return 1 if bad else 0


def build_parser():
    parser = argparse.ArgumentParser(description=__doc__.split('\n')[0])
    sub = parser.add_subparsers(dest='mode', required=True)
    run = sub.add_parser('local'); run.add_argument('--sdk-dir', required=True); run.add_argument('--out', default=str(LOCAL_FIXTURE))
    run = sub.add_parser('capture'); run.add_argument('--sdk-dir', required=True); run.add_argument('--out', default=str(CAPTURE_FIXTURE))
    run.add_argument('--only', help='comma-separated command names (or "controls") to re-run into the existing fixture')
    run = sub.add_parser('one'); run.add_argument('--sdk-dir', required=True); run.add_argument('--item', required=True)
    for mode in ('compare', 'generate'):
        check = sub.add_parser(mode); check.add_argument('--fixtures', default=str(CAPTURE_FIXTURE))
    return parser


def main(argv=None):
    args = build_parser().parse_args(argv)
    return {'local': local, 'capture': capture, 'one': one, 'compare': compare, 'generate': generate}[args.mode](args)


if __name__ == '__main__':
    raise SystemExit(main())


