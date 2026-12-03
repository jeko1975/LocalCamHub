# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Capture what the original SDK sends for every GET/SET identifier (config family).

NOT part of the runtime package and never imported by it. Uses tools/sdk_oracle.py:
the SDK logs in to a loopback FakeDevice that answers every command with a
header-only status-0 reply, so nothing the SDK receives is ever parsed as a
configuration. No camera is contacted; inputs are zero or patterned synthetic
buffers. Relay mode is deliberately not offered here.

    python tools/config_sdk_capture.py --sdk-dir <folder with HCNetSDK.dll> [--phase all|get|set|remote|functions]

Phases (each one is merged into the output file, so a crash costs one phase):

* get: NET_DVR_GetDVRConfig for every GET identifier of docs/sdk-api-inventory.json
  with channel 1 / channel 2 on a zero 64 KiB buffer and channel 1 on a patterned
  buffer; records SDK result/error and every request (command word, family, size,
  channel BE16 at 30:32, tail).
* set: NET_DVR_SetDVRConfig for every SET identifier; scans dwSize (first LE32 of
  the input) until the SDK stops answering error 17, then records the requests
  for a zero and a patterned buffer, channel 1 and 2, and probes capacity N-1.
* remote: NET_DVR_StartRemoteConfig for every identifier with input lengths
  0..4096 step 4 (NULL callback); records which ones send a start request.
* functions: GetVideoEffect, GetUpnpNatState, GetDeviceStatus(1618).

Recorded per request: command word, family word, size, channel BE16 at header
bytes 30:32, and the tail after byte 32 (hex up to 8 KiB, else length+sha256).
NEVER recorded: the auth word (SDK auth does not follow camera_native_auth), the
client address/session bytes 16:24 and header bytes 24:30 (the client MAC).

Writes test_config_sdk_wire_map.json in tests/fixtures/; test_native_config.py
consumes it automatically. Exit code 2 and "NOT CAPTURED" when the bench login is
unavailable (no file is written then).
"""
import argparse
import ctypes as C
import hashlib
import json
from pathlib import Path
import re
import struct
import sys
import time

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'tools'))
import sdk_oracle as oracle  # noqa: E402

OUT = ROOT / 'tests' / 'fixtures' / 'test_config_sdk_wire_map.json'
INVENTORY = ROOT / 'docs' / 'sdk-api-inventory.json'
BUFFER = 65536
TAIL_LIMIT = 8192
STATUS0 = oracle.frame(0, 0)


def pattern(size, seed=0):
    return bytes(((index * 7 + 1 + seed) & 0xFF) for index in range(size))


def describe(packet):
    size, family, _auth, command = struct.unpack_from('!4I', packet)
    tail = packet[32:]
    item = {'command': '0x%x' % command, 'family': '0x%08x' % family, 'size': size,
            'channel_be16': struct.unpack_from('!H', packet, 30)[0] if len(packet) >= 32 else None,
            'tail_len': len(tail), 'tail_sha256': hashlib.sha256(tail).hexdigest()}
    if len(tail) <= TAIL_LIMIT:
        item['tail_hex'] = tail.hex()
    return item


def identifiers(direction):
    data = json.loads(INVENTORY.read_text(encoding='utf-8'))
    result = []
    for entry in data['configuration_commands']:
        kind = re.match(r'NET_DVR_(GET|SET)_', entry['name'], re.IGNORECASE)
        if not kind or kind.group(1).upper() != direction:
            continue
        for ident in entry['reference_identifiers']:
            try:
                value = int(ident, 0)
            except ValueError:
                continue
            if 0 <= value < 2 ** 32:
                result.append((entry['name'], value))
    return sorted(set(result), key=lambda item: (item[1], item[0]))


class Bench:
    def __init__(self, sdk, device, uid):
        self.sdk, self.device, self.uid = sdk, device, uid
        self.get = sdk.fn('NET_DVR_GetDVRConfig', [oracle.I32, oracle.U32, oracle.I32, C.c_void_p, oracle.U32, C.POINTER(oracle.U32)], oracle.I32)
        self.put = sdk.fn('NET_DVR_SetDVRConfig', [oracle.I32, oracle.U32, oracle.I32, C.c_void_p, oracle.U32], oracle.I32)

    def call(self, function):
        self.device.take()
        started = time.monotonic(); fault = None
        try:
            ok = bool(function())
        except OSError as error:  # SEH fault inside the SDK (e.g. NULL read): record, do not retry
            ok = False; fault = str(error)
        error = None if ok or fault else self.sdk.last_error()
        elapsed = round(time.monotonic() - started, 3)
        time.sleep(.01)
        packets = [describe(p) for p in self.device.take() if struct.unpack_from('!I', p, 12)[0] != oracle.LOGIN]
        result = {'SDK_bool': ok, 'SDK_error': error, 'elapsed': elapsed, 'packets': packets}
        if fault:
            result['SDK_fault'] = fault
        return result


def capture_get(bench, name, sdk_id):
    returned = oracle.U32(0)
    def run(channel, data):
        buf = C.create_string_buffer(data, BUFFER)
        return bench.call(lambda: bench.get(bench.uid, sdk_id, channel, buf, BUFFER, C.byref(returned)))
    calls = {'ch1_zero': run(1, bytes(BUFFER)), 'ch2_zero': run(2, bytes(BUFFER)), 'ch1_pattern': run(1, pattern(BUFFER))}
    return {'name': name, 'sdk': sdk_id, 'direction': 'GET', 'calls': calls}


def capture_set(bench, name, sdk_id, max_size):
    buf = C.create_string_buffer(BUFFER + 16)
    accepted = None; first_error = None
    for size in range(1, max_size + 1):
        struct.pack_into('<I', buf, 0, size)
        bench.device.take()
        try:
            ok = bench.put(bench.uid, sdk_id, 1, buf, BUFFER)
        except OSError:
            return {'name': name, 'sdk': sdk_id, 'direction': 'SET', 'scan_max': max_size, 'first_non17_dwSize': size,
                    'first_non17_error': None, 'SDK_fault_at_dwSize': size, 'calls': {}}
        error = None if ok else bench.sdk.last_error()
        sent = any(struct.unpack_from('!I', p, 12)[0] != oracle.LOGIN for p in bench.device.take())
        if sent or error != 17:
            accepted = size; first_error = error; break
    case = {'name': name, 'sdk': sdk_id, 'direction': 'SET', 'scan_max': max_size, 'first_non17_dwSize': accepted,
            'first_non17_error': first_error, 'calls': {}}
    if accepted is None:
        return case
    def run(label, channel, data, capacity):
        buffer = C.create_string_buffer(data, BUFFER + 16)
        case['calls'][label] = bench.call(lambda: bench.put(bench.uid, sdk_id, channel, buffer, capacity))
    head = struct.pack('<I', accepted)
    zero = head + bytes(BUFFER - 4); patterned = head + pattern(BUFFER - 4)
    run('ch1_zero', 1, zero, BUFFER); run('ch2_zero', 2, zero, BUFFER); run('ch1_pattern', 1, patterned, BUFFER)
    run('ch1_capacity_minus1', 1, zero, max(accepted - 1, 0))
    return case


def capture_remote(bench, name, sdk_id, max_len):
    start = bench.sdk.fn('NET_DVR_StartRemoteConfig', [oracle.I32, oracle.U32, C.c_void_p, oracle.U32, C.c_void_p, C.c_void_p], oracle.I32)
    stop = bench.sdk.fn('NET_DVR_StopRemoteConfig', [oracle.I32], oracle.I32)
    buf = C.create_string_buffer(max_len + 16)
    struct.pack_into('<I', buf, 0, 0)
    for length in range(0, max_len + 1, 4):
        if length >= 4:
            struct.pack_into('<I', buf, 0, length)
        bench.device.take()
        try:
            handle = start(bench.uid, sdk_id, buf if length else None, length, None, None)
        except OSError as fault:
            return {'name': name, 'sdk': sdk_id, 'direction': 'REMOTE', 'in_len': length, 'handle_ok': False,
                    'SDK_error': None, 'SDK_fault': str(fault), 'packets': []}
        error = None if handle >= 0 else bench.sdk.last_error()
        if handle >= 0 or error != 17:
            time.sleep(.3)  # the start request may still be in flight
        packets = [describe(p) for p in bench.device.take() if struct.unpack_from('!I', p, 12)[0] != oracle.LOGIN]
        if handle >= 0:
            stop(handle)
        if packets or handle >= 0 or error != 17:
            return {'name': name, 'sdk': sdk_id, 'direction': 'REMOTE', 'in_len': length, 'handle_ok': handle >= 0,
                    'SDK_error': error, 'packets': packets}
    return None


def capture_functions(bench):
    results = {}
    out = [oracle.U32(0) for _ in range(4)]
    effect = bench.sdk.fn('NET_DVR_GetVideoEffect', [oracle.I32, oracle.I32] + [C.POINTER(oracle.U32)] * 4, oracle.I32)
    for channel in (1, 2):
        results['NET_DVR_GetVideoEffect_ch%d' % channel] = bench.call(lambda: effect(bench.uid, channel, *[C.byref(v) for v in out]))
    buf = C.create_string_buffer(BUFFER)
    upnp = bench.sdk.fn('NET_DVR_GetUpnpNatState', [oracle.I32, C.c_void_p], oracle.I32)
    results['NET_DVR_GetUpnpNatState'] = bench.call(lambda: upnp(bench.uid, buf))
    status = bench.sdk.fn('NET_DVR_GetDeviceStatus', [oracle.I32, oracle.U32, oracle.U32, C.c_void_p, oracle.U32, C.c_void_p, C.c_void_p, oracle.U32], oracle.I32)
    states = C.create_string_buffer(256)
    results['NET_DVR_GetDeviceStatus_1618'] = bench.call(lambda: status(bench.uid, 1618, 1, None, 0, states, buf, BUFFER))
    return results


def set_input(label, dw_size, abi_size=None):
    """The synthetic SDK input buffer of a SET call ('ch1_zero', 'ch2_zero', 'ch1_pattern', ...).

    Tests regenerate it to feed the per-command pure serializers; `abi_size` truncates it
    to the structure size those serializers expect.
    """
    head = struct.pack('<I', dw_size)
    data = head + (pattern(BUFFER - 4) if 'pattern' in label else bytes(BUFFER - 4))
    return data[:abi_size] if abi_size else data


RULE_CHANNEL = 'ch1_zero tail with BE32 channel 2 at 0:4'
RULE_SAME = 'same as ch1_zero tail'


def tail_of(calls, label):
    """Tail bytes of the single request of one call, undoing `compact`; None if absent."""
    call = calls.get(label)
    if not call or len(call['packets']) != 1:
        return None
    packet = call['packets'][0]
    if 'tail_hex' in packet:
        return bytes.fromhex(packet['tail_hex'])
    base = tail_of(calls, 'ch1_zero') if packet.get('tail_rule') in (RULE_CHANNEL, RULE_SAME) else None
    if base is None:
        return None
    return struct.pack('!I', 2) + base[4:] if packet['tail_rule'] == RULE_CHANNEL else base


def compact(data):
    """Drop tails that are derivable or not used, and remote cases without any request."""
    for case in data.get('sets', []):
        calls = case.get('calls') or {}
        one, two = tail_of(calls, 'ch1_zero'), tail_of(calls, 'ch2_zero')
        if one is not None and two is not None and 'tail_hex' in calls['ch2_zero']['packets'][0]:
            packet = calls['ch2_zero']['packets'][0]
            if two == one:
                del packet['tail_hex']; packet['tail_rule'] = RULE_SAME
            elif len(one) == len(two) >= 4 and one[:4] == struct.pack('!I', 1) and two[:4] == struct.pack('!I', 2) and one[4:] == two[4:]:
                del packet['tail_hex']; packet['tail_rule'] = RULE_CHANNEL
        for packet in (calls.get('ch1_capacity_minus1') or {}).get('packets', []):
            packet.pop('tail_hex', None)
    for case in data.get('gets', []):
        for packet in (case.get('calls', {}).get('ch1_pattern') or {}).get('packets', []):
            packet.pop('tail_hex', None)
    remote = data.get('remote')
    if remote:
        silent = [case for case in remote if not case.get('packets') and not case.get('handle_ok')]
        if silent:
            summary = data.setdefault('remote_without_request', {})
            for case in silent:
                key = 'SDK_error_%s' % case.get('SDK_error')
                summary[key] = summary.get(key, 0) + 1
            data['remote'] = [case for case in remote if case.get('packets') or case.get('handle_ok')]
    return data


def request_form(calls, direction):
    """(command, family, tail form, header channel, payload size) of a captured case, or None.

    Only cases with exactly one request per call, the same command/family on channel 1
    and 2, and a tail that is either empty/constant or the BE32 channel are kept.
    """
    one, two = calls.get('ch1_zero'), calls.get('ch2_zero')
    if not one or not two or len(one['packets']) != 1 or len(two['packets']) != 1:
        return None
    a, b = one['packets'][0], two['packets'][0]
    ta, tb = tail_of(calls, 'ch1_zero'), tail_of(calls, 'ch2_zero')
    if (a['command'], a['family'], a['tail_len']) != (b['command'], b['family'], b['tail_len']) or ta is None or tb is None:
        return None
    if ta[:4] == struct.pack('!I', 1) and tb[:4] == struct.pack('!I', 2) and ta[4:] == tb[4:]:
        tail, payload = 'channel', len(ta) - 4
    elif ta == tb:
        tail, payload = 'none', len(ta)
    else:
        return None
    if direction == 'GET':
        pattern_call = calls.get('ch1_pattern')
        if tail == 'channel' and payload or tail == 'none' and payload:
            return None  # GET tails beyond the channel depend on the input buffer
        if not pattern_call or len(pattern_call['packets']) != 1 or pattern_call['packets'][0]['tail_sha256'] != a['tail_sha256']:
            return None
    channels = (a['channel_be16'], b['channel_be16'])
    if channels == (1, 2):
        header = True
    elif channels == (0, 0):
        header = False
    else:
        return None
    return int(a['command'], 16), int(a['family'], 16), tail, header, payload


def counterpart_sizes(data, name):
    """Wire payload size of the SET whose name pairs with this GET (GET_X -> SET_X)."""
    sizes = set()
    other = re.sub(r'_GET_', '_SET_', name, count=1)
    for case in data.get('sets', []):
        if case['name'] == other:
            form = request_form(case.get('calls') or {}, 'SET')
            if form and form[4]:
                sizes.add(form[4])
    return sizes


def capture_reply(bench, case, candidates):
    """Which reply payload sizes / size words the SDK accepts for one GET (status-1 replies)."""
    form = request_form(case['calls'], 'GET')
    wire = form[0]
    returned = oracle.U32(0)
    buf = C.create_string_buffer(BUFFER)
    attempts, accepted = [], []
    state = {}
    bench.device.handlers[wire] = lambda packet, device: state['reply']
    try:
        state['reply'] = oracle.frame(1, 13)
        result = bench.call(lambda: bench.get(bench.uid, case['sdk'], 1, buf, BUFFER, C.byref(returned)))
        status13 = {'SDK_bool': result['SDK_bool'], 'SDK_error': result['SDK_error']}
        for size in sorted(candidates):
            for word in ('none', 'be32', 'be16'):
                body = bytearray(pattern(size, 3))
                if word == 'none':
                    body[:4] = bytes(min(4, size))
                elif word == 'be32' and size >= 4:
                    struct.pack_into('!I', body, 0, size)
                elif word == 'be16' and size >= 2:
                    struct.pack_into('!H', body, 0, size); body[2:4] = bytes(min(2, max(0, size - 2)))
                else:
                    continue
                state['reply'] = oracle.frame(0x77, 1, bytes(body))
                returned.value = 0
                result = bench.call(lambda: bench.get(bench.uid, case['sdk'], 1, buf, BUFFER, C.byref(returned)))
                item = {'size': size, 'word': word, 'SDK_bool': result['SDK_bool'], 'SDK_error': result['SDK_error'],
                        'returned': returned.value if result['SDK_bool'] else None}
                attempts.append(item)
                if result['SDK_bool']:
                    accepted.append(item); break
    finally:
        bench.device.handlers.pop(wire, None)
    return {'name': case['name'], 'sdk': case['sdk'], 'direction': 'GET', 'wire': '0x%x' % wire,
            'status13': status13, 'attempts': attempts, 'accepted': accepted}


def reference_sizes():
    sys.path.insert(0, str(ROOT))
    from localcamhub_app.cameras.hikvision import camera_native_config as engine
    return {entry.sdk: set(entry.sizes) for entry in engine.REFERENCE_ENTRIES if entry.direction == 'GET'}


TABLE = ROOT / 'localcamhub_app/cameras/hikvision/camera_native_config_table.py'


def emit_table(data, path=TABLE):
    """Write camera_native_config_table.py from the capture (request forms + accepted reply sizes)."""
    replies = {case['sdk']: case for case in data.get('replies', [])}
    rows = []
    for direction, key in (('GET', 'gets'), ('SET', 'sets')):
        for case in data.get(key, []):
            form = request_form(case.get('calls') or {}, direction)
            if not form:
                continue
            wire, family, tail, header, payload = form
            if direction == 'GET':
                accepted = replies.get(case['sdk'], {}).get('accepted', [])
                sizes = tuple(sorted({item['size'] for item in accepted}))
                words = {item['word'] for item in accepted}
                word = None if not words or words == {'none'} else words.pop() if len(words) == 1 else None
                if len(words) > 1:
                    sizes, word = (), None  # inconsistent size words: leave unmeasured
            else:
                if not payload:
                    continue
                sizes, word = (payload,), None
            rows.append((direction, case['sdk'], case['name'], wire, family, tail, header, sizes, word))
    rows.sort(key=lambda row: (row[0], row[1]))
    lines = ['# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception',
             '"""GENERATED by tools/config_sdk_capture.py --emit-table from test_config_sdk_wire_map.json. Do not edit.',
             '',
             'Request forms the original HCNetSDK V6.1.9.4 (DLL sha256 %s) sent on a loopback' % data.get('DLL_sha256'),
             'bench for GetDVRConfig/SetDVRConfig, and the GET reply sizes it accepted from the fake device.',
             'Row: (direction, SDK command, name, wire command, family word, tail form, channel in header',
             'bytes 30:32, accepted wire payload sizes, size word). SET sizes are the SDK request payloads.',
             'No camera data: synthetic zero/patterned buffers only.',
             '"""',
             'DLL_SHA256 = %r' % data.get('DLL_sha256'),
             'ROWS = (']
    for row in rows:
        direction, sdk, name, wire, family, tail, header, sizes, word = row
        lines.append('    (%r, %d, %r, 0x%x, 0x%08x, %r, %r, %r, %r),' % (direction, sdk, name, wire, family, tail, header, tuple(sizes), word))
    lines.append(')')
    path.write_text('\n'.join(lines) + '\n', encoding='utf-8')
    return len(rows)


PHASE_KEY = {'get': 'gets', 'set': 'sets', 'reply': 'replies', 'remote': 'remote', 'functions': 'functions'}
HEADER = {'reference_sdk': 'HCNetSDK V6.1.9.4', 'synthetic_only': True, 'loopback_peer_only': True,
          'no_hardware_calls': True, 'peer_reply': STATUS0.hex(), 'receive_timeout_ms': 1000,
          'not_recorded': ['auth word', 'header bytes 16:30 (client address, session, client MAC)']}


def phase_ids(phase, limit, data=None):
    if phase == 'reply':
        ids = [(case['name'], case['sdk']) for case in (data or {}).get('gets', []) if request_form(case['calls'], 'GET')]
    elif phase == 'remote':
        ids = identifiers('GET') + identifiers('SET')
    else:
        ids = identifiers('SET' if phase == 'set' else 'GET')
    return ids[:limit] if limit else ids


def worker(args):
    """Process the identifiers not yet in the journal; one JSON line per event."""
    journal = Path(args.journal)
    done = set()
    if journal.is_file():
        for line in journal.read_text(encoding='utf-8').splitlines():
            event = json.loads(line)
            done.add((event['name'], event['sdk']))
    try:
        sdk = oracle.Sdk.load(args.sdk_dir, recv_timeout_ms=1000)
    except SystemExit as error:
        print('NOT CAPTURED:', error); return 2
    device = oracle.FakeDevice(default=STATUS0)
    try:
        with sdk.login(device) as uid, journal.open('a', encoding='utf-8') as out:
            bench = Bench(sdk, device, uid)
            out.write(json.dumps({'event': 'dll', 'name': '', 'sdk': -1, 'DLL_sha256': sdk.dll_sha256}) + '\n'); out.flush()
            if args.worker == 'functions':
                out.write(json.dumps({'event': 'case', 'name': 'functions', 'sdk': 0, 'case': capture_functions(bench)}) + '\n')
                return 0
            data = json.loads(Path(args.out).read_text(encoding='utf-8')) if args.worker == 'reply' else {}
            gets = {case['sdk']: case for case in data.get('gets', [])}
            known = reference_sizes() if args.worker == 'reply' else {}
            for name, sdk_id in phase_ids(args.worker, args.limit, data):
                if (name, sdk_id) in done:
                    continue
                out.write(json.dumps({'event': 'start', 'name': name, 'sdk': sdk_id}) + '\n'); out.flush()
                if args.worker == 'reply':
                    candidates = counterpart_sizes(data, name) | known.get(sdk_id, set())
                    case = capture_reply(bench, gets[sdk_id], candidates) if candidates else None
                elif args.worker == 'get':
                    case = capture_get(bench, name, sdk_id)
                elif args.worker == 'set':
                    case = capture_set(bench, name, sdk_id, args.set_scan_max)
                else:
                    case = capture_remote(bench, name, sdk_id, args.remote_scan_max)
                out.write(json.dumps({'event': 'case', 'name': name, 'sdk': sdk_id, 'case': case}) + '\n'); out.flush()
    except oracle.LoginUnavailable as error:
        print('NOT CAPTURED:', error); return 2
    finally:
        device.close(); time.sleep(.2); sdk.cleanup()
    return 0


def run_phase(args, phase, journal):
    """Run workers until the phase completes; an identifier that kills the SDK
    process is recorded as a process crash and skipped (never retried)."""
    import subprocess
    for _ in range(500):
        command = [sys.executable, str(Path(__file__).resolve()), '--sdk-dir', args.sdk_dir, '--worker', phase,
                   '--journal', str(journal), '--set-scan-max', str(args.set_scan_max),
                   '--remote-scan-max', str(args.remote_scan_max), '--limit', str(args.limit), '--out', args.out]
        process = subprocess.run(command, capture_output=True, text=True)
        if 'NOT CAPTURED' in process.stdout:
            return process.stdout.strip()
        if process.returncode == 0:
            return None
        lines = journal.read_text(encoding='utf-8').splitlines() if journal.is_file() else []
        last = json.loads(lines[-1]) if lines else None
        if not last or last['event'] != 'start':
            return 'worker failed outside an identifier (exit %s): %s' % (process.returncode, process.stderr[-500:])
        with journal.open('a', encoding='utf-8') as out:
            out.write(json.dumps({'event': 'case', 'name': last['name'], 'sdk': last['sdk'],
                                  'case': {'name': last['name'], 'sdk': last['sdk'], 'direction': phase.upper(),
                                           'SDK_process_crash': process.returncode}}) + '\n')
    return 'too many SDK process crashes'


def main():
    parser = argparse.ArgumentParser(description=__doc__.split('\n')[0])
    parser.add_argument('--sdk-dir', help='SDK copy outside the repository (not needed for --emit-table)')
    parser.add_argument('--out', default=str(OUT))
    parser.add_argument('--phase', choices=('all', 'get', 'set', 'reply', 'remote', 'functions'), default='all')
    parser.add_argument('--emit-table', action='store_true', help='only regenerate camera_native_config_table.py')
    parser.add_argument('--set-scan-max', type=int, default=BUFFER - 16)
    parser.add_argument('--remote-scan-max', type=int, default=1024)
    parser.add_argument('--limit', type=int, default=0, help='only the first N identifiers per phase (debug)')
    parser.add_argument('--worker', choices=('get', 'set', 'reply', 'remote', 'functions'), help=argparse.SUPPRESS)
    parser.add_argument('--journal', help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.worker:
        return worker(args)
    out = Path(args.out)
    data = json.loads(out.read_text(encoding='utf-8')) if out.is_file() else {}
    if args.emit_table:
        out.write_text(json.dumps(compact(data), indent=1, sort_keys=True) + '\n', encoding='utf-8')
        print('table rows:', emit_table(data)); return 0
    if not args.sdk_dir:
        parser.error('--sdk-dir is required to capture')
    phases = ('get', 'set', 'reply', 'remote', 'functions') if args.phase == 'all' else (args.phase,)
    import tempfile
    with tempfile.TemporaryDirectory() as folder:
        for phase in phases:
            started = time.monotonic(); journal = Path(folder) / (phase + '.jsonl')
            problem = run_phase(args, phase, journal)
            if problem:
                print('NOT CAPTURED (%s): %s' % (phase, problem)); return 2
            events = [json.loads(line) for line in journal.read_text(encoding='utf-8').splitlines()]
            dll = next((e['DLL_sha256'] for e in events if e['event'] == 'dll'), None)
            cases = [e['case'] for e in events if e['event'] == 'case' and e['case']]
            data.update(HEADER); data['DLL_sha256'] = dll
            data[PHASE_KEY[phase]] = cases[0] if phase == 'functions' else cases
            if phase == 'remote':
                data.pop('remote_without_request', None)
            out.write_text(json.dumps(compact(data), indent=1, sort_keys=True) + '\n', encoding='utf-8')
            print('%-9s %5d cases in %.1f s' % (phase, len(cases), time.monotonic() - started))
    print('Written', out, '- table rows:', emit_table(data))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
