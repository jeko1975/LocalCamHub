# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Original-SDK capture of the AUDIO/VOICE configuration identifiers (loopback only).

NOT part of the runtime package and never imported by it. Same method as
tools/maintenance_sdk_capture.py (whose survey functions are reused unchanged):
the SDK logs in to the loopback FakeDevice of tools/sdk_oracle.py, one child process
per identifier; for each GET the accepted reply length is searched (SDK error 6
below, 43 above), the wire -> SDK-structure byte map is learned from index patterns
and checked on random synthetic bodies and an all-0xFF body; for each SET the
SDK-structure -> wire map is learned and checked on the SDK's own view of synthetic
GET replies. Nothing reaches a camera.

    python tools/audio_config_sdk_capture.py capture --sdk-dir <SDK folder outside the repo>
    python tools/audio_config_sdk_capture.py generate   # writes camera_native_audio_config_layouts.py

Writes test_audio_config_sdk_capture_fixtures.json (synthetic data only).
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
import maintenance_sdk_capture as method  # noqa: E402
import capture_io as cio  # noqa: E402

FIXTURE = ROOT / 'tests' / 'fixtures' / 'test_audio_config_sdk_capture_fixtures.json'
LAYOUT_MODULE = ROOT / 'localcamhub_app/cameras/hikvision/camera_native_audio_config_layouts.py'
# The 26 AUDIO/VOICE identifiers left open by docs/coverage/audio.json (SDK numbers
# from docs/sdk-api-inventory.json).
COMMANDS = {
    'NET_DVR_SET_AUDIOCHAN_CFG': 1321, 'NET_DVR_GET_AUDIOCHAN_CFG': 1322,
    'NET_DVR_GET_VOICE_PROMPTION_CFG_CAP': 2219, 'NET_DVR_GET_VOICE_PROMPTION_CFG': 2220,
    'NET_DVR_SET_VOICE_PROMPTION_CFG': 2221, 'NET_DVR_SET_AUDIO_NAME': 3384, 'NET_DVR_GET_AUDIO_NAME': 3385,
    'NET_DVR_GET_VOICEBROADCAST_CAPABILITIES': 3674, 'NET_DVR_SET_VOICEBROADCAST_CFG': 3675,
    'NET_DVR_GET_AUDIO_ACTIVATION_CFG': 6326, 'NET_DVR_SET_AUDIO_ACTIVATION_CFG': 6327,
    'NET_DVR_GET_MIX_AUDIOIN_CFG': 6351, 'NET_DVR_SET_MIX_AUDIOIN_CFG': 6352,
    'NET_DVR_GET_MIX_AUDIOOUT_CFG': 6353, 'NET_DVR_SET_MIX_AUDIOOUT_CFG': 6354,
    'NET_DVR_GET_AUDIOIN_VOLUME_CFG': 6355, 'NET_DVR_SET_AUDIOIN_VOLUME_CFG': 6356,
    'NET_DVR_GET_AUDIO_DIACRITICAL_CFG': 6359, 'NET_DVR_SET_AUDIO_DIACRITICAL_CFG': 6360,
    'NET_DVR_GET_AUDIOOUT_VOLUME_CFG': 6369, 'NET_DVR_SET_AUDIOOUT_VOLUME_CFG': 6370,
    'NET_DVR_GET_AUDIO_EFFECTIVE_CFG': 6396, 'NET_DVR_SET_AUDIO_EFFECTIVE_CFG': 6397,
    'NET_DVR_GET_AUDIO_EFFECTIVE_CFG_CAP': 6398,
    'NET_DVR_GET_VIDEO_AUDIOIN_CFG': 9118, 'NET_DVR_SET_VIDEO_AUDIOIN_CFG': 9119,
}


def _known_size_first(original):
    """The generic search assumes a BE32 size word at every probed length; the BE16-word
    and fixed-size structures of this family then never show the 6/43 boundary. The
    reply size the SDK accepted in tools/config_sdk_capture.py (camera_native_config_table)
    is tried first, with its own size-word form; the generic search is the fallback."""
    from localcamhub_app.cameras.hikvision import camera_native_config_table as table
    from localcamhub_app.cameras.hikvision import camera_native_maintenance_config as layout
    known = {(row[1]): (row[7], row[8]) for row in table.ROWS if row[0] == 'GET'}

    def search(bench, number, wire):
        sizes, word = known.get(number, ((), None))
        for size in sizes:
            header = {'be32': 'u32', 'be16': 'u16'}.get(word, 'none')
            ok, error, abi, _ = bench.read(number, 1, layout.synthetic_body(number, 0, size, header), wire)
            below = bench.read(number, 1, layout.synthetic_body(number, 0, size - 1, header), wire)
            above = bench.read(number, 1, layout.synthetic_body(number, 0, size + 1, header), wire)
            if ok:
                return {'result': 'accepted', 'wire_size': size, 'header': header, 'abi_size': len(abi),
                        'source': 'camera_native_config_table size, re-checked', 'verdicts': {header: 0},
                        'size_minus_1_error': below[1], 'size_plus_1_error': above[1]}
        return original(bench, number, wire)
    return search


EMPTY_VIEW_SIZES = (0, 1, 4, 64, 200, 363, 364, 365, 366, 1024)


def empty_view_probe(bench, number, wire):
    """For a GET the SDK accepts without returning bytes: per reply length, the SDK
    verdict, lpBytesReturned and whether any byte of a 0xAA-filled buffer changed."""
    import ctypes as C
    rows = []
    for size in EMPTY_VIEW_SIZES:
        body = bytes((i * 7 + 3) & 255 for i in range(size))
        bench.device.handlers.clear()
        bench.device.handlers[wire] = lambda packet, device, body=body: oracle.frame(1, 1, body)
        buffer = C.create_string_buffer(b'\xaa' * 4096, 4096); returned = oracle.U32(77)
        ok = bench.get(bench.uid, number, 1, buffer, 4096, C.byref(returned))
        rows.append({'wire_size': size, 'SDK_bool': bool(ok), 'SDK_error': 0 if ok else bench.sdk.last_error(),
                     'bytes_returned': returned.value, 'buffer_touched': buffer.raw != b'\xaa' * 4096})
        bench.requests()
    return rows


def one(args):
    """Child process: one identifier; JSON row on stdout."""
    method.search_size = _known_size_first(method.search_size)
    number = COMMANDS[args.item]
    try:
        with oracle.bench(args) as (sdk, device, uid):
            bench = method.Bench(sdk, device, uid); device.take()
            if '_GET_' in args.item:
                row = method.survey_get(bench, args.item, number)
                if row.get('result') == 'degenerate_empty_reply':
                    row['empty_view_probe'] = empty_view_probe(bench, number, row['wire'])
            else:
                row = method.survey_set(bench, args.item, number, json.loads(sys.stdin.read() or 'null'))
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


def _get_name_for(name):
    if name == 'NET_DVR_SET_VOICEBROADCAST_CFG':
        return None
    return name.replace('_SET_', '_GET_', 1)


def capture(args):
    gets, sets, dll = {}, {}, None
    ordered = sorted(COMMANDS.items(), key=lambda item: item[1])
    for name, number in ordered:
        if '_GET_' not in name:
            continue
        result = _child(args, name)
        if 'login_unavailable' in result:
            return cio.login_failed(result['login_unavailable'])
        dll = result.get('DLL_sha256', dll)
        gets[name] = dict(result['row'], name=name, sdk=number)
        print('%-44s %5d %s' % (name, number, gets[name]['result']), flush=True)
    for name, number in ordered:
        if '_SET_' not in name:
            continue
        result = _child(args, name, gets.get(_get_name_for(name) or ''))
        if 'login_unavailable' in result:
            return cio.login_failed(result['login_unavailable'])
        sets[name] = dict(result['row'], name=name, sdk=number)
        print('%-44s %5d %s' % (name, number, sets[name]['result']), flush=True)
    for row in list(gets.values()) + list(sets.values()):
        method.compact(row)
    data = {'loopback_peer_only': True, 'synthetic_only': True, 'no_camera_contacted': True, 'DLL_sha256': dll,
            'method': 'tools/maintenance_sdk_capture.py survey_get/survey_set',
            'compared_fields': 'tail, size, command word, family word, header bytes 30:32 (not bytes 24:30 nor the auth word)',
            'gets': gets, 'sets': sets}
    cio.write_json_atomic(args.out, data, indent=1)
    print('Written', args.out)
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
             '"""GENERATED by tools/audio_config_sdk_capture.py generate. Do not edit by hand.',
             '', 'AUDIO/VOICE configuration byte layouts measured from the original HCNetSDK V6.1.9.4',
             'on a loopback fake peer with synthetic data only. Segments: (start, length, kind,',
             'origin, step); kind "w" copies input bytes (step +1 or -1), kind "c" writes the',
             'constant ``origin``; "v4"/"v6" write address text.', '"""', '']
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
    run = sub.add_parser('one'); run.add_argument('--sdk-dir', required=True); run.add_argument('--item', required=True)
    run = sub.add_parser('generate'); run.add_argument('--fixtures', default=str(FIXTURE))
    return parser


def main(argv=None):
    args = build_parser().parse_args(argv)
    return {'capture': capture, 'one': one, 'generate': generate}[args.mode](args)


if __name__ == '__main__':
    raise SystemExit(main())
