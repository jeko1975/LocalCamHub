# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Owner-run original-SDK capture of the playback-family GET/SET identifiers.

NOT part of the runtime package and never imported by it. Same method as
tools/maintenance_sdk_capture.py (whose survey functions are reused unchanged): the
SDK logs in to the loopback FakeDevice of tools/sdk_oracle.py (127.0.0.1 only,
synthetic login, relay deliberately not offered), one child process per identifier.
For each GET: request form (wire command, family word, channel placement), the one
reply length the SDK accepts (error 6 below, 43 above), the byte map wire -> SDK
structure learned from index patterns and checked on random synthetic bodies and an
all-0xFF body. For each SET: the byte map SDK structure -> wire tail, checked on the
SDK's own view of synthetic GET replies.

    python tools/playback_config_sdk_capture.py capture --sdk-dir <folder with HCNetSDK.dll>
    python tools/playback_config_sdk_capture.py generate   # writes camera_native_playback_layouts.py

Identifiers whose GetDVRConfig call sends nothing (SDK error 17 or a crash on a
NULL condition: they belong to GetDeviceConfig/STD-config forms) are recorded as
such and never generated. Only tails, sizes, command/family words and header bytes
30:32 are compared (bytes 24:30 carry the SDK client MAC, the auth word differs).
"""
from __future__ import annotations
import argparse
import json
from pathlib import Path
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]
for _path in (ROOT, ROOT / 'tools'):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))
import sdk_oracle as oracle  # noqa: E402
import sdk_families as families  # noqa: E402
import maintenance_sdk_capture as method  # noqa: E402
import capture_io as cio  # noqa: E402

FIXTURE = ROOT / 'tests' / 'fixtures' / 'test_playback_config_sdk_fixtures.json'
LAYOUT_MODULE = ROOT / 'localcamhub_app/cameras/hikvision/camera_native_playback_layouts.py'


def family_commands():
    """{name: SDK number} for every GET/SET identifier assigned to the playback family."""
    data = families.load()
    numbers = {item['name']: int(item['reference_identifiers'][0]) for item in data['configuration_commands']
               if item.get('reference_identifiers')}
    return {name: numbers[name] for kind, name, family, _ in families.assignments(data)
            if kind == 'command' and family == 'playback' and name in numbers}


_BISECT = method.search_size
_HEADER = {'be32': 'u32', 'be16': 'u16', None: 'none'}


def table_sizes(number):
    """Reply sizes and size word the SDK accepted in the earlier config capture
    (camera_native_config_table, GET rows), or ()."""
    from localcamhub_app.cameras.hikvision import camera_native_config_table as table
    for direction, sdk, _name, _wire, _family, _tail, _header, sizes, word in table.ROWS:
        if direction == 'GET' and sdk == number and sizes:
            return [(size, _HEADER.get(word, 'none')) for size in sizes]
    return []


def search_size(bench, number, wire):
    """Bisection of tools/maintenance_sdk_capture.py, preceded by the sizes the earlier
    config capture saw accepted: the bisection assumes a BE32 size word and misses
    BE16-word structures and structures whose short bodies the SDK answers with 43."""
    for size, header in table_sizes(number):
        ok, error, abi, _ = bench.read(number, 1, method.config.synthetic_body(number, 0, size, header), wire)
        if ok and abi:
            return {'result': 'accepted', 'wire_size': size, 'header': header, 'abi_size': len(abi),
                    'verdicts': {header: 0}, 'source': 'camera_native_config_table size'}
    found = _BISECT(bench, number, wire)
    if found.get('result') == 'accepted' and found.get('wire_size') == 0:
        # The SDK also accepts an empty body for some GETs (zero structure): look for the
        # largest small body it accepts and copies (e.g. GET_RECORDING_END_TIME: 8 bytes).
        best = None
        for size in range(1, 257):
            for header in ('none', 'u32'):
                ok, _error, abi, _ = bench.read(number, 1, method.config.synthetic_body(number, 0, size, header), wire)
                if ok and abi and any(abi):
                    best = {'result': 'accepted', 'wire_size': size, 'header': header, 'abi_size': len(abi),
                            'verdicts': {header: 0}, 'source': 'small-body scan after an accepted empty body'}
                    break
        return best or found
    return found


class Bench(method.Bench):
    """Bench of tools/maintenance_sdk_capture.py; when the SDK reports 0 bytes returned
    for a structure that starts with its own LE32 dwSize (GET_RECORDCFG_V40: 2620), the
    structure is taken as those dwSize bytes (the SDK fills all of them, reserved
    bytes zeroed; checked with 0x00 and 0xEE pre-filled buffers)."""
    def read(self, number, channel, body=None, wire=None):
        ok, error, abi, sent = super().read(number, channel, body, wire)
        if ok and not abi and body:
            import ctypes as C
            buffer = C.create_string_buffer(method.MAX_BODY); returned = oracle.U32()
            if wire is not None:
                self.device.handlers[wire] = lambda packet, device: oracle.frame(1, 1, body)
            if self.get(self.uid, number, channel, buffer, method.MAX_BODY, C.byref(returned)):
                size = int.from_bytes(buffer.raw[:4], 'little')
                if returned.value == 0 and 8 <= size <= method.MAX_BODY:
                    abi = buffer.raw[:size]
            self.requests()
        return ok, error, abi, sent


def one(args):
    commands = family_commands()
    method.search_size = search_size
    try:
        with oracle.bench(args) as (sdk, device, uid):
            bench = Bench(sdk, device, uid); device.take()
            number = commands[args.item]
            if '_SET_' in args.item:
                get_row = json.loads(sys.stdin.read() or 'null')
                row = method.survey_set(bench, args.item, number, get_row)
            else:
                row = method.survey_get(bench, args.item, number)
            result = {'row': row, 'DLL_sha256': sdk.dll_sha256}
    except oracle.LoginUnavailable as error:
        result = {'login_unavailable': str(error)}
    sys.stdout.write('\nRESULT ' + json.dumps(result) + '\n')
    return 0


def _child(args, item, get_row=None):
    command = [sys.executable, str(Path(__file__).resolve()), 'one', '--sdk-dir', args.sdk_dir, '--item', item]
    try:
        done = subprocess.run(command, input=json.dumps(get_row), capture_output=True, text=True, timeout=900)
    except subprocess.TimeoutExpired:
        return {'row': {'result': 'sdk_timeout'}}
    marker = [line for line in done.stdout.splitlines() if line.startswith('RESULT ')]
    if done.returncode != 0 or not marker:
        return {'row': {'result': 'sdk_crashed', 'exit_code': done.returncode}}
    return json.loads(marker[-1][7:])


def capture(args):
    commands = family_commands(); ordered = sorted(commands.items(), key=lambda item: item[1])
    only = set(args.only.split(',')) if args.only else None
    gets, sets, dll = {}, {}, None
    if only and Path(args.out).is_file():
        previous = json.loads(Path(args.out).read_text(encoding='utf-8'))
        gets, sets, dll = previous['gets'], previous['sets'], previous['DLL_sha256']
    for name, number in ordered:
        if '_SET_' in name or (only and name not in only):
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
    for row in list(gets.values()) + list(sets.values()):
        method.compact(row)
    data = {'loopback_peer_only': True, 'synthetic_only': True, 'no_camera_contacted': True, 'DLL_sha256': dll,
            'method': 'tools/maintenance_sdk_capture.py survey_get/survey_set on the playback-family identifiers',
            'compared_fields': 'tail, size, command word, family word, header bytes 30:32 (not bytes 24:30 nor the auth word)',
            'gets': gets, 'sets': sets}
    cio.write_json_atomic(args.out, data, indent=1)
    print('Written', args.out, '- now run: python tools/playback_config_sdk_capture.py generate')
    return 0


def generate(args):
    data = json.loads(Path(args.fixtures).read_text(encoding='utf-8'))
    gets = {row['sdk']: {'name': row['name'], 'wire': row['wire'], 'family': row['family'], 'channel': row['channel'],
                         'wire_size': row['size']['wire_size'], 'header': row['size']['header'], 'abi_size': row['size']['abi_size'],
                         'view': [tuple(s) for s in row['view']], 'view_rules': [tuple(s) for s in row['view_rules']]}
            for row in data['gets'].values() if row['result'] == 'verified'}
    sets = {row['sdk']: {'name': row['name'], 'wire': row['wire'], 'family': row['family'], 'channel': row['channel'],
                         'abi_size': row['abi_size'], 'body_size': row['body_size'], 'serialize': [tuple(s) for s in row['serialize']],
                         'serialize_rules': [tuple(s) for s in row['serialize_rules']]}
            for row in data['sets'].values() if row['result'] == 'verified'}
    lines = ['# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception',
             '"""GENERATED by tools/playback_config_sdk_capture.py generate. Do not edit by hand.',
             '', 'Byte layouts of playback-family GET/SET identifiers measured from the original',
             'HCNetSDK V6.1.9.4 on a loopback fake peer with synthetic data only. Segments:',
             '(start, length, kind, origin, step); kind "w" copies input bytes (step +1 or -1),',
             'kind "c" writes the constant ``origin``, "v4"/"v6" write an address as text.', '"""', '']
    for label, table in (('GETS', gets), ('SETS', sets)):
        lines.append('%s = {' % label)
        for number in sorted(table):
            lines.append('    %d: %r,' % (number, table[number]))
        lines.extend(['}', ''])
    cio.write_text_atomic(LAYOUT_MODULE, '\n'.join(lines))
    print('Written', LAYOUT_MODULE.name, '- %d GET and %d SET layouts' % (len(gets), len(sets)))
    return 0


def build_parser():
    parser = argparse.ArgumentParser(description=__doc__.split('\n')[0])
    sub = parser.add_subparsers(dest='mode', required=True)
    run = sub.add_parser('capture'); run.add_argument('--sdk-dir', required=True); run.add_argument('--out', default=str(FIXTURE))
    run.add_argument('--only', help='comma-separated identifier names to re-run into the existing fixture')
    run = sub.add_parser('one'); run.add_argument('--sdk-dir', required=True); run.add_argument('--item', required=True)
    check = sub.add_parser('generate'); check.add_argument('--fixtures', default=str(FIXTURE))
    return parser


def main(argv=None):
    args = build_parser().parse_args(argv)
    return {'capture': capture, 'one': one, 'generate': generate}[args.mode](args)


if __name__ == '__main__':
    raise SystemExit(main())
