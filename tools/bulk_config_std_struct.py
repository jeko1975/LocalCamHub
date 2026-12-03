# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""STD structure mode (byDataType 0) of SetSTDConfig: learn the structure -> XML map.

NOT part of the runtime package. Owner-run, loopback bench only:

    python tools/bulk_config_std_struct.py capture --sdk-dir <SDK copy> --journal <dir outside the repo> [--only N,...]

For each STD SET identifier (the ones already compared in XML mode, plus the PTZ
leftovers SET_POSITION / SET_PTZABSOLUTEEX) the SDK is given a C structure (byDataType 0)
and the XML it builds and tunnels (0x1170xx PUT) is captured:

1. ``dwInSize``: the exact structure size (error 17 below and above), dwSize word first;
2. the request-line template (channels 1, 2 and 13 in the condition);
3. the element map of flat documents (``<Root version="2.0">`` + one level of
   ``<tag>text</tag>`` lines): every structure byte is probed with 0x01 and 0x80, the
   bytes that change one element form its field; one-byte fields whose text is not a
   number are swept 0..255 (enum table, ``None`` = element omitted), others are decimal
   integers (LE, signed or unsigned) or float32 printed with a fixed number of decimals;
4. check: the native renderer must give the SDK's XML byte for byte on the zero and
   index structures and on eight random structures in the compared domain.

Nested documents and fields whose presence depends on other fields fail the check and
are not generated. Rows go to the journal (``std_struct_<name>.json``); the generate
step of tools/bulk_config_capture.py reads them.
"""
from __future__ import annotations
import argparse
import ctypes as C
import json
from pathlib import Path
import random
import re
import struct
import sys

ROOT = Path(__file__).resolve().parents[1]
for _path in (ROOT, ROOT / 'tools'):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))
import sdk_oracle as oracle  # noqa: E402
import bulk_config_capture as cap  # noqa: E402
from localcamhub_app.cameras.hikvision import camera_native_bulk_config as bulk  # noqa: E402

MAX_IN = 16384
LINE = re.compile(rb'^    <([A-Za-z0-9_]+)>([^<]*)</\1>$')
EXTRA = {'NET_DVR_SET_POSITION': (3699, 4), 'NET_DVR_SET_PTZABSOLUTEEX': (6697, 4)}


def std_set(bench, number, cond, data):
    device = bench.device; device.take()
    cbuf = C.create_string_buffer(cond, max(4, len(cond))) if cond else None
    dbuf = C.create_string_buffer(data, max(4, len(data)))
    st = C.create_string_buffer(4096); xml = C.create_string_buffer(65536)
    param = cap.STD(); param.lpCondBuffer = C.cast(cbuf, C.c_void_p) if cbuf else None; param.dwCondSize = len(cond)
    param.lpInBuffer = C.cast(dbuf, C.c_void_p); param.dwInSize = len(data)
    param.lpStatusBuffer = C.cast(st, C.c_void_p); param.dwStatusSize = 4096
    param.lpXmlBuffer = C.cast(xml, C.c_void_p); param.dwXmlSize = 65536; param.byDataType = 0
    try:
        ok = bench.sput(bench.uid, number, C.byref(param))
    except OSError:
        bench.faults += 1
        return 'fault', []
    error = 0 if ok else bench.sdk.last_error()
    with device.lock:
        packets = [p for _, n, p in device.requests if n not in cap.OTHER]
    return error, packets


def parse_flat(body):
    """(root, version, [(tag, text)]) of a flat SDK document, or None."""
    if not body.endswith(b'\n\0'):
        return None
    text = body[:-2]
    match = re.match(rb'^<([A-Za-z0-9_]+) version="([0-9.]+)" />$', text)
    if match:
        return match.group(1).decode(), match.group(2).decode(), []
    lines = text.split(b'\n')
    head = re.match(rb'^<([A-Za-z0-9_]+) version="([0-9.]+)">$', lines[0])
    if not head or lines[-1] != b'</' + head.group(1) + b'>':
        return None
    items = []
    for line in lines[1:-1]:
        match = LINE.match(line)
        if not match:
            return None
        items.append((match.group(1).decode(), match.group(2).decode('latin-1')))
    return head.group(1).decode(), head.group(2).decode(), items


def learn(bench, number, cond, size):
    def xml(data):
        error, packets = std_set(bench, number, cond, data)
        if len(packets) != 1:
            return None
        parsed = cap.parse_tunnel(packets[0][32:])
        return parsed[1] if parsed else None
    keep = struct.pack('<I', size)
    zero = keep + bytes(size - 4)
    base = xml(zero)
    flat = parse_flat(base or b'')
    if flat is None:
        return {'result': 'not_flat', 'zero_xml': (base or b'')[:400].decode('latin-1')}
    root, version, items0 = flat
    order = [tag for tag, _ in items0]
    depends = {}; seen = {}
    for tag, text in items0:
        seen.setdefault(tag, set()).add(text)
    for k in range(4, size):
        for value in (1, 0x80):
            data = bytearray(zero); data[k] = value
            parsed = parse_flat(xml(bytes(data)) or b'')
            if parsed is None or parsed[0] != root:
                return {'result': 'not_flat_probe', 'offset': k}
            now = dict(parsed[2]); before = dict(items0)
            for tag in set(now) | set(before):
                if now.get(tag) != before.get(tag):
                    depends.setdefault(tag, set()).add(k)
            previous = None
            for tag, text in parsed[2]:
                seen.setdefault(tag, set()).add(text)
                if tag not in order:
                    order.insert(order.index(previous) + 1 if previous in order else 0, tag)
                previous = tag
    # Float fields: small byte probes only give denormals (printed 0.000), so each
    # 4-aligned word is also probed with 1.5f.
    floats = {}
    for k in range(4, size - 3, 4):
        data = bytearray(zero); struct.pack_into('<f', data, k, 1.5)
        parsed = parse_flat(xml(bytes(data)) or b'')
        if parsed is None:
            continue
        for tag, text in parsed[2]:
            if re.match(r'^1\.50*$', text) and dict(items0).get(tag) != text:
                floats[tag] = (k, len(text.split('.')[1]))
                if tag not in order:
                    order.append(tag)
    fields = []
    for tag in order:
        if tag in floats:
            fields.append({'tag': tag, 'kind': 'float', 'offset': floats[tag][0], 'digits': floats[tag][1]}); continue
        offsets = sorted(depends.get(tag, ()))
        if not offsets:
            fields.append({'tag': tag, 'kind': 'const', 'text': dict(items0).get(tag)}); continue
        start, width = offsets[0], offsets[-1] - offsets[0] + 1
        if offsets != list(range(start, start + width)) or width not in (1, 2, 4):
            return {'result': 'field_shape_unclear', 'tag': tag, 'offsets': offsets[:16]}
        sample = dict(items0).get(tag)
        numeric = all(re.match(r'^-?[0-9]+(\.[0-9]+)?$', text) for text in seen.get(tag, ()))
        if width == 1 and not numeric:
            table = []
            for value in range(256):
                data = bytearray(zero); data[start] = value
                parsed = parse_flat(xml(bytes(data)) or b'')
                table.append(dict(parsed[2]).get(tag) if parsed else '\0invalid')
            fields.append({'tag': tag, 'kind': 'enum', 'offset': start, 'table': table}); continue
        dotted = [text for text in seen.get(tag, ()) if '.' in text]
        if dotted and width == 4:
            fields.append({'tag': tag, 'kind': 'float', 'offset': start, 'digits': len(dotted[0].split('.')[1])}); continue
        data = bytearray(zero); data[start + width - 1] = 0x80
        parsed = parse_flat(xml(bytes(data)) or b'')
        signed = bool(parsed) and dict(parsed[2]).get(tag, '').startswith('-')
        fields.append({'tag': tag, 'kind': 'int', 'offset': start, 'width': width, 'signed': signed,
                       'omit_zero': sample is None})
    spec = {'root': root, 'version': version, 'fields': fields, 'size': size}
    inputs = [('zero', zero), ('index', keep + bytes(k & 255 for k in range(4, size)))]
    rng = random.Random('stdstruct:%d' % number)
    for n in range(8):
        # Random values in the field bytes only: bytes outside the fields stay zero (the
        # native renderer refuses anything else, it was never compared).
        noise = rng.randbytes(size); data = bytearray(zero)
        for field in fields:
            if field['kind'] == 'float':
                struct.pack_into('<f', data, field['offset'], rng.uniform(-400, 400))
            elif field['kind'] in ('int', 'enum'):
                width = field.get('width', 1)
                data[field['offset']:field['offset'] + width] = noise[field['offset']:field['offset'] + width]
        inputs.append(('random%d' % (n + 1), bytes(data)))
    checks = []
    for label, data in inputs:
        actual = xml(data)
        try:
            native = bulk.std_struct_xml(spec, data)
        except ValueError:
            checks.append({'input': label, 'native_refused': True}); continue
        checks.append({'input': label, 'equal': actual == native, 'sdk_sha256': bulk.digest(actual) if actual is not None else None})
    good = sum(1 for c in checks if c.get('equal')) >= 6 and all(c.get('equal') or c.get('native_refused') for c in checks)
    return {'result': 'verified' if good else 'xml_mismatch', 'spec': spec, 'checks': checks}


def survey(bench, name, number, cond_size):
    row = {'name': name, 'sdk': number, 'cond_size': cond_size}
    cond = bulk.default_condition(cond_size, 1) if cond_size else b''
    size = None
    for length in range(4, MAX_IN + 1, 4):
        error, packets = std_set(bench, number, cond, struct.pack('<I', length) + bytes(length - 4))
        if packets:
            size = length; break
        if bench.faults > 4:
            break
    row['in_size'] = size
    if size is None:
        row['result'] = 'no_structure_size'; return row
    lines, requests = [], {}
    for channel in (1, 2, 13):
        _error, packets = std_set(bench, number, bulk.default_condition(cond_size, channel) if cond_size else b'',
                                  struct.pack('<I', size) + bytes(size - 4))
        parsed = cap.parse_tunnel(packets[0][32:]) if len(packets) == 1 else None
        if parsed is None:
            row['result'] = 'request_not_in_tunnel_form'; return row
        lines.append(parsed[0]); requests[channel] = cap.fields(packets[0])
    row['template'] = cap.template_of(lines)
    first, second = requests[1], requests[2]
    row['wire'], row['family'] = first['command'], first['family']
    row['header_channel'] = 'cond' if (first['channel_be16'], second['channel_be16'], requests[13]['channel_be16']) == (1, 2, 13) else \
        'none' if first['channel_be16'] == second['channel_be16'] == 0 else None
    row['requests'] = {str(k): cap._compact_requests([v]) for k, v in requests.items()}
    if row['template'] is None or row['header_channel'] is None:
        row['result'] = 'request_form_unclear'; return row
    row.update(learn(bench, number, bulk.default_condition(cond_size, 1) if cond_size else b'', size))
    return row


def candidates(journal):
    found = dict(EXTRA)
    for path in Path(journal).glob('NET_DVR_*.json'):
        row = json.loads(path.read_text(encoding='utf-8'))
        if row.get('result') == 'verified_xml_mode' and row['direction'] == 'SET':
            found[row['name']] = (row['sdk'], row['cond_size'])
    return found


def one(args):
    number, cond_size = int(args.number), int(args.cond)
    try:
        with oracle.bench(args) as (sdk, device, uid):
            sdk.fn('NET_DVR_SetRecvTimeOut', [cap.U32], cap.I32)(1000)
            bench = cap.Bench(sdk, device, uid); device.take()
            row = survey(bench, args.item, number, cond_size)
    except oracle.LoginUnavailable as error:
        sys.stdout.write('\nRESULT ' + json.dumps({'login_unavailable': str(error)}) + '\n')
        return 0
    sys.stdout.write('\nRESULT ' + json.dumps(row) + '\n')
    return 0


def capture(args):
    import concurrent.futures
    import subprocess
    journal = Path(args.journal).resolve()
    if ROOT in journal.parents:
        raise SystemExit('The journal must be outside the repository.')
    found = candidates(journal); only = set(args.only.split(',')) if args.only else None

    def run(name):
        path = journal / ('std_struct_' + name + '.json')
        if path.is_file() and not args.redo:
            return name, json.loads(path.read_text(encoding='utf-8'))['result']
        number, cond_size = found[name]
        command = [sys.executable, str(Path(__file__).resolve()), 'one'] + cap.child_options(args) + \
            ['--item', name, '--number', str(number), '--cond', str(cond_size)]
        try:
            done = subprocess.run(command, capture_output=True, text=True, timeout=1800)
            marker = [line for line in done.stdout.splitlines() if line.startswith('RESULT ')]
            row = json.loads(marker[-1][7:]) if done.returncode == 0 and marker else {'name': name, 'sdk': number, 'result': 'sdk_crashed'}
        except subprocess.TimeoutExpired:
            row = {'name': name, 'sdk': number, 'result': 'sdk_timeout'}
        if 'login_unavailable' in row:
            return name, 'NOT CAPTURED: ' + row['login_unavailable']
        path.write_text(json.dumps(row) + '\n', encoding='utf-8')
        return name, row['result']
    names = sorted(n for n in found if not only or n in only)
    with concurrent.futures.ThreadPoolExecutor(max_workers=args.jobs) as pool:
        for name, result in pool.map(run, names):
            print('%-52s %s' % (name, result), flush=True)
            if result.startswith('NOT CAPTURED'):
                print(result, file=sys.stderr)
                return cap.EXIT_LOGIN_UNAVAILABLE
    return 0


def main():
    parser = argparse.ArgumentParser(description=__doc__.split('\n')[0])
    sub = parser.add_subparsers(dest='mode', required=True)
    run = sub.add_parser('capture'); oracle.add_bench_arguments(run); run.add_argument('--journal', required=True)
    run.add_argument('--only'); run.add_argument('--jobs', type=int, default=4); run.add_argument('--redo', action='store_true')
    run = sub.add_parser('one'); oracle.add_bench_arguments(run)
    run.add_argument('--item', required=True); run.add_argument('--number', required=True); run.add_argument('--cond', required=True)
    args = parser.parse_args()
    if getattr(args, 'relay_ini', None) or getattr(args, 'relay_camera', None):
        raise SystemExit('Relay mode is not offered by this capture.')
    return {'capture': capture, 'one': one}[args.mode](args)


if __name__ == '__main__':
    raise SystemExit(main())
