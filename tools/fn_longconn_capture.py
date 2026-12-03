# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Owner-run original-SDK capture of the long-connection GETs/SETs the bulk codec left not_done with
"every Get/Set*Config shape refused; the SDK sends this identifier through StartRemoteConfig" (round 11 ter).

NOT part of the runtime package and never imported by it. Loopback only, synthetic data only, the
original SDK as a black box. Same pipeline as tools/fn_getset_capture.py and the long-connection
helpers of tools/fn_vca_getset_capture.py (start map, record digests), with its own targets and files:

    python tools/fn_longconn_capture.py capture --sdk-dir <SDK copy> --journal <dir outside the repo> [--only A,B]
    python tools/fn_longconn_capture.py generate --journal <same dir> [--allow-partial]

``generate`` writes camera_native_fn_longconn_layouts.py, test_fn_longconn_sdk_fixtures.json and
docs/coverage/fn_longconn.json.
"""
from __future__ import annotations
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
for _path in (ROOT, ROOT / 'tools'):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))
import fn_getset_capture as base  # noqa: E402
import fn_vca_getset_capture as vt  # noqa: E402  (long-connection helpers, read-only reuse)

TARGETS = ('NET_DVR_GET_FORM_DATA', 'NET_DVR_SET_FORM_DATA', 'NET_DVR_GET_ALARM_INFO', 'NET_DVR_GET_REC_PASSBACK_TASK_EXECUTABLE',
           'NET_DVR_GET_FIGURE', 'NET_DVR_GET_NOTICE_VIDEO_DATA')


def _bulk_blockers():
    """The bulk codec's blocker of each target (docs/coverage/bulk_config.json, read only)."""
    import json
    rows = json.loads((ROOT / 'docs' / 'coverage' / 'bulk_config.json').read_text(encoding='utf-8'))
    return {row['name']: 'bulk codec: ' + row.get('blocker', '') for row in rows if row['name'] in TARGETS}


BLOCKERS = _bulk_blockers()
BLOCKERS['NET_DVR_SET_FORM_DATA'] = BLOCKERS.get('NET_DVR_SET_FORM_DATA', '') + (
    '; round 11 ter: a long-connection SET (start command 0x112205, 4-byte start structure, constant 10-byte tail); '
    'NET_DVR_SendRemoteConfig with any data type 0..11: a buffer below 88 bytes returns TRUE and sends nothing, 88 bytes '
    'and more (8..65,536, dwSize set or not) return 17 with nothing sent, also with the GET structure\'s form (dwSize 88, '
    'a pointer at 8 to a count / string pointer / length block, 568 and 1 at 16 / 20, the block inline at 88) and with each '
    'of bytes 4..87 at 1 or 0xFF: the accepted structure content was not found'
    '; round 11 ter bis (guard page): the buffer placed right before a PAGE_NOACCESS page with only k bytes readable. '
    'Data types 0..10 and 12..63 (and 100, 255, 256, 1000, 65535, 65536, 0xFFFFFFFF), declared sizes 88..65,536: 17 with '
    'k = 0, no fault, nothing sent, so the SDK refuses them before reading the buffer. Type 11: below 88 bytes TRUE with '
    'nothing sent; from 88 bytes it reads exactly the first 4 bytes (dwSize) and answers 17, for every dwSize 0..4,096 and '
    '8,192, 16,384, 32,768, 65,535, 65,536, 1 MiB, 0xFFFFFFFF (five one-off outcomes did not repeat). Login: every bit of '
    'the second login reply flipped alone (bytes 4..251; byte 73 bit 6 only makes the login fail), byte 52 (byDVRType) '
    '0..255, byte 51 0..255, and wDevType (bytes 66 / 67) on every value 0..1,023, each high byte with low bytes '
    '0/1/2/3/0x30/0x80/0xFF and the first 200 values of six equal ranges, one fresh login each, types 0 and 11: always 17 '
    'with nothing sent. EXHAUSTED AT THE BENCH (round 11 ter, 2026-12-01): every data type is refused before or right '
    'after dwSize under every login tried; a further step needs a real device trace or vendor documentation')

# -- records: an item head, buffers after it, a structure with pointers to SDK copies ------------
# Measured (round 11 ter), one item byte at a time on the generic survey's base item, then lengths
# and buffers at their edges, the buffers read through the structure's pointers in the callback:
# - GET_ALARM_INFO (4193): start command 0x106303, 224-byte start structure (learned map). Every item
#   (1..1,024 bytes, zero, random, framed BE16 / BE32, under 40 start structures) gives the same
#   528-byte zero structure; block kind 27 gives nothing. The SDK copies nothing from the item.
# - GET_FIGURE (6610): no start structure (84-byte constant tail). Item = BE32 N, then N bytes; the
#   16-byte structure holds N as LE32 at 0 and a pointer at 8 to a copy of the N bytes (also for
#   N = 0). One byte short is accepted and read past the item: refused natively. N up to 4 MiB.
# - GET_NOTICE_VIDEO_DATA (16050): 260-byte start structure. Item = a 72-byte head, BE32 N at 4,
#   then N bytes from 72; the callback reports 2,097,412 bytes: LE32 80 at 0, N as LE32 at 4, a
#   pointer at 8 to a copy of the N bytes, head byte 8 at 16. The SDK only checks 68 + N bytes and
#   reads the last 4 past the item (refused natively, which needs 72 + N). Head word (bytes 0..3):
#   accepted when byte 0 or byte 1 has a value its own table accepts (measured with the others zero).
# - GET_FORM_DATA (2556): 4-byte start structure (dwSize 4), constant 10-byte tail. The item is a
#   string: the 1,792-byte structure holds dwSize 88, a pointer at 8 to its own block at 88 (count 1
#   at 88, a pointer at 96 to a copy of the string, its length as LE32 at 104), 568 at 16, 1 at 20.
#   The length is the item's up to its first NUL (the whole item without one; 65,536 bytes tried).
# - GET_REC_PASSBACK_TASK_EXECUTABLE (6243): constant start tail. The item is a fixed 78-byte head
#   (from 78 bytes on the structure is the same; shorter items are read past: refused natively)
#   -> 332-byte structure (learned map; validated bytes measured on a random head). The fake peer
#   closing right after the end block sometimes adds a 1002 status after the 1000: the capture takes
#   a session with the structure and a first status 1000 as delivered.
RECORD_GETS = {
    4193: {'in_size': 224, 'start_fixed': [], 'start_bitmap': None, 'struct_size': 528, 'data_at': 0, 'buffers': [], 'learn_out': 528,
           'max_item': 1024},
    6610: {'in_size': 0, 'start_fixed': [], 'start_bitmap': None, 'struct_size': 16, 'data_at': 4,
           'buffers': [{'len': ['be32', 0], 'ptr_out': 8, 'max': 4194304, 'len_out': 0}], 'learn_out': 16},
    16050: {'in_size': 260, 'start_fixed': [], 'start_bitmap': None, 'struct_size': 2097412, 'data_at': 72,
            'buffers': [{'len': ['be32', 4], 'ptr_out': 8, 'max': 2097152, 'len_out': 4}], 'learn_out': 256, 'head_word': (0, 4)},
    2556: {'in_size': 4, 'start_fixed': [], 'start_bitmap': None, 'struct_size': 1792, 'data_at': 0,
           'buffers': [{'len': ['strlen'], 'ptr_out': 96, 'max': 65536, 'len_out': 104}], 'learn_out': 1792, 'zero_fields': [8],
           'constant_start': True, 'no_learn': True},
    6243: {'in_size': 0, 'start_fixed': [], 'start_bitmap': None, 'struct_size': 332, 'data_at': 78, 'buffers': [], 'learn_out': 332,
           'head_view': True},
}


def head_base(number):
    """The base head of a fixed-head record (validated bytes are measured on it and held at its values)."""
    import random
    head = bytearray(random.Random('longconn-head:%d' % number).randbytes(RECORD_GETS[number]['data_at']))
    head[2] = head[2] or 1
    return bytes(head)


def head_inputs(number, spec):
    """Check items of a fixed-head record (rebuilt by the tests): random heads with the validated bytes
    held, trailing bytes the SDK ignores, an all-0xFF head."""
    import random
    size = RECORD_GETS[number]['data_at']
    base_head = head_base(number)
    held = [int(k) for k in (spec or {}).get('validated', {})]

    def hold(item):
        item = bytearray(item)
        for k in held:
            item[k] = base_head[k]
        return bytes(item)
    out = [('base', base_head)]
    for seed in base.CHECK_SEEDS:
        rng = random.Random('longconn:%d:%d' % (number, seed))
        out.append(('seed%d' % seed, hold(rng.randbytes(size)) + rng.randbytes(rng.randrange(32))))
    out.append(('ones', hold(b'\xff' * size)))
    out.append(('longer', hold(random.Random('longconn:%d:long' % number).randbytes(size)) + bytes(300)))
    return out


def string_inputs(number):
    """Check items of a string record (GET_FORM_DATA): text of random lengths, NUL then random bytes,
    empty, 0xFF bytes, a 65,536-byte text."""
    import random
    out = []
    for seed in base.CHECK_SEEDS:
        rng = random.Random('longconn:%d:%d' % (number, seed))
        text = bytes(rng.randrange(1, 256) for _ in range(rng.randrange(600)))
        out.append(('seed%d' % seed, text + (b'\0' + rng.randbytes(rng.randrange(16)) if seed % 2 else b'')))
    rng = random.Random('longconn:%d:edges' % number)
    out.append(('empty', b''))
    out.append(('nul_first', b'\0' + rng.randbytes(40)))
    out.append(('ones', b'\xff' * 300))
    out.append(('larger', bytes(rng.randrange(1, 256) for _ in range(65536))))
    return out


def record_item(number, head, data):
    """A wire item: ``head`` (data_at bytes) with each buffer length set, then the buffer bytes."""
    import struct
    info = RECORD_GETS[number]
    item = bytearray(head[:info['data_at']])
    for buffer, chunk in zip(info['buffers'], data):
        struct.pack_into('!I', item, buffer['len'][1], len(chunk))
    if info.get('head_word') and not any(item[info['head_word'][0]:info['head_word'][1]]):
        item[info['head_word'][0]] = 1
    return bytes(item) + b''.join(data)


def record_inputs(number, spec=None):
    """Check items of a record GET (rebuilt by the tests; ``spec`` for the fixed-head rows)."""
    import random
    info = RECORD_GETS[number]
    if info.get('head_view'):
        return head_inputs(number, spec)
    if info['buffers'] and info['buffers'][0]['len'][0] == 'strlen':
        return string_inputs(number)
    out = []
    if not info['buffers']:
        for seed in base.CHECK_SEEDS:
            rng = random.Random('longconn:%d:%d' % (number, seed))
            out.append(('seed%d' % seed, rng.randbytes(1 + rng.randrange(info['max_item']))))
        out.append(('one_byte', b'\x00'))
        out.append(('ones', b'\xff' * 528))
        return out
    for seed in base.CHECK_SEEDS:
        rng = random.Random('longconn:%d:%d' % (number, seed))
        out.append(('seed%d' % seed, record_item(number, rng.randbytes(info['data_at']), [rng.randbytes(rng.randrange(600)) for _ in info['buffers']])
                    + rng.randbytes(rng.randrange(8))))
    rng = random.Random('longconn:%d:edges' % number)
    out.append(('empty', record_item(number, rng.randbytes(info['data_at']), [b'' for _ in info['buffers']])))
    out.append(('ones_head', record_item(number, b'\xff' * info['data_at'], [rng.randbytes(5) for _ in info['buffers']])))
    out.append(('larger', record_item(number, rng.randbytes(info['data_at']), [rng.randbytes(65536) for _ in info['buffers']])))
    return out


def record_edges(number):
    """Edge items both sides refuse (only for records with buffers): one byte short of head + data."""
    info = RECORD_GETS[number]
    if info.get('head_view'):
        return [('short', head_base(number)[:info['data_at'] - 1])]
    if not info['buffers'] or info['buffers'][0]['len'][0] == 'strlen':
        return []
    first = record_inputs(number)[0][1]
    import struct
    n = sum(struct.unpack_from('!I', first, b['len'][1])[0] for b in info['buffers'])
    return [('short', first[:info['data_at'] + n - 1])]


def record_get(args, bench, row):
    import ctypes as C
    import struct
    import bulk_remote_capture as rc
    from localcamhub_app.cameras.hikvision import camera_native_fn_vca_getset as vca
    number = int(row['sdk']); info = RECORD_GETS[number]
    log = {}
    if info['in_size'] and not info.get('constant_start'):
        remote, out_row, spec, start_ok, _run_start = vt.record_start(bench, row, info, log)
    else:  # no start structure, or only its dwSize: the constant tail of two starts
        remote = rc.Remote(bench.sdk, bench.device, bench.uid, number, info['in_size'])
        out_row = {k: v for k, v in row.items() if k not in ('result', 'device_scan', 'std_scan', 'exact_scan', 'other_api')}
        tails = []
        for _ in range(2):
            _h, _e, _ev, packets = remote.call(None)
            tails.append(base.packet_fields(packets[0]) if len(packets) == 1 else None)
        start_ok = tails[0] is not None and tails[0] == tails[1]
        if start_ok:
            remote.wire = tails[0]['command']
            spec = {'name': row['name'], 'wire': tails[0]['command'], 'family': tails[0]['family'], 'header_channel': tails[0]['channel_be16'],
                    'in_size': 0, 'start_tail': tails[0]['tail'], 'start_serialize': None, 'start_tail_size': None, 'start_rules': []}
            if info['in_size']:  # the start structure is only dwSize: its tail as constants
                tail = bytes.fromhex(tails[0]['tail'])
                spec.update(in_size=info['in_size'], start_tail=None, start_tail_size=len(tail),
                            start_serialize=[[k, 1, 'c', tail[k], 1] for k in range(len(tail))])
        else:
            remote = None
    if remote is None:
        return {'kind': 'remote_records', 'base_row': out_row, 'log': log, 'verified': False}
    seen = []

    @rc.CALLBACK
    def callback(kind, buffer, length, user):
        data = C.string_at(buffer, length) if buffer and length else b''
        if kind == 2:
            structure, buffers = bytearray(data), {}
            for b in info['buffers']:
                n = struct.unpack_from('<I', data, b['len_out'])[0]
                pointer = struct.unpack_from('<Q', data, b['ptr_out'])[0]
                buffers[b['ptr_out']] = C.string_at(pointer, n) if pointer and n else b''
                structure[b['ptr_out']:b['ptr_out'] + 8] = bytes(8)
            for field in info.get('zero_fields', ()):  # pointers into the structure itself
                structure[field:field + 8] = bytes(8)
            seen.append({'structure': bytes(structure), 'buffers': buffers})
        remote.events.append((kind, data[:64]))
    default_callback = remote.callback
    remote.callback = callback

    def sdk_view(item):
        seen.clear()
        _h, _e, events, _p = remote.call([rc.ACK, rc.item_block(item), rc.END])
        status = [d for k, d in events if k == 0]
        if len(seen) != 1 or status[:1] != [struct.pack('<I', rc.SUCCESS)]:  # a 1002 may follow (peer close)
            return None
        return seen[0]
    # head view: learned with the buffer lengths at 0 on the first learn_out structure bytes
    head = bytearray(max(info['data_at'], 1))
    if info.get('head_word'):
        head[info['head_word'][0]] = 1
    fixed = [(b['len'][1] + k, '00') for b in info['buffers'] if b['len'][0] == 'be32' for k in range(4)]
    if info.get('head_word'):
        fixed += [(k, '%02x' % head[k]) for k in range(*info['head_word'])]
    size = max(info['data_at'], 1)

    def run_head(item):
        view = sdk_view(bytes(item))
        return view['structure'][:info['learn_out']] if view else None
    if info.get('head_view'):  # validated head bytes on the base head, then the learned map with them held
        base_head = head_base(number)
        tables = vt._framed_tables(run_head, base_head)
        log['validated'] = {str(k): t.count('1') for k, t in tables.items()}
        fixed = [(k, base_head[k:k + 1].hex()) for k in sorted(tables)]
        info = dict(info, validated={str(k): t for k, t in tables.items()})
    if len(fixed) >= size or info.get('no_learn'):  # the head is only the lengths: the zero item's structure, held constant
        zero = run_head(bytes(head[:size]))
        learned = {'result': 'learned' if zero is not None else 'refused', 'unmapped': 0, 'rules': [],
                   'segments': [[k, 1, 'c', zero[k], 1] for k in range(len(zero))] if zero is not None else []}
    else:
        learned = base.bc.learn(run_head, size, fixed, 'longconn:%d' % number, 'get')
    log.update(learn=learned.get('result'), learner_unmapped=learned.get('unmapped'))
    if learned.get('result') != 'learned':
        return {'kind': 'remote_records', 'base_row': out_row, 'log': log, 'verified': False}
    view = [list(s) for s in learned['segments']]
    for b in info['buffers']:  # the length as LE32 (BE32 on the wire; strlen: written by the codec)
        cells = set(range(b['len_out'], b['len_out'] + 4))
        view = base.without_cells(view, cells)
        if b['len'][0] == 'be32':
            view.append([b['len_out'], 4, 'w', b['len'][1] + 3, -1])
        else:
            view.append([b['len_out'], 4, 'c', 0, 1])
    if info['learn_out'] < info['struct_size']:
        view.append([info['learn_out'], info['struct_size'] - info['learn_out'], 'c', 0, 1])
    any_of = {}
    if info.get('head_word'):  # the first head word: one byte at a time with the others zero
        for k in range(*info['head_word']):
            probe = bytearray(size)
            any_of[str(k)] = ''.join('1' if run_head(probe[:k] + bytes([v]) + probe[k + 1:]) is not None else '0' for v in range(256))
        log['head_word_tables'] = {k: t.count('1') for k, t in any_of.items()}
    spec.update(struct_size=info['struct_size'], data_at=info['data_at'], validated=info.get('validated', {}), view=sorted(view), view_rules=[list(r) for r in learned.get('rules') or []],
                buffers=[dict({'len': list(b['len']), 'ptr_out': b['ptr_out'], 'max': b['max']},
                              **({'len_out': b['len_out']} if b['len'][0] == 'strlen' else {})) for b in info['buffers']], biometric=False)
    if any_of:
        spec['any_of'] = {k: t for k, t in any_of.items() if '1' in t}
    checks, bad = [], 0
    for label, item in record_inputs(number, spec):
        actual = sdk_view(item)
        try:
            native = vca.record_view(spec, item)
        except vca.BulkConfigError:
            native = None
        equal = actual is not None and native is not None and vt.record_digest(actual) == vt.record_digest(native)
        bad += not equal
        checks.append({'input': label, 'SDK_accepted': actual is not None, 'native_equal': equal,
                       'sdk_sha256': vt.record_digest(actual) if actual is not None else None})
    edges = []
    for label, item in record_edges(number):
        try:
            vca.record_view(spec, item); native_ok = True
        except vca.BulkConfigError:
            native_ok = False
        edges.append({'input': label, 'sdk_accepted': sdk_view(item) is not None, 'native_accepted': native_ok})
    log['edges'] = edges  # the SDK may read past a short item (FIGURE): recorded, refused natively
    first, second = record_inputs(number, spec)[0][1], record_inputs(number, spec)[1][1]
    seen.clear()
    remote.call([rc.ACK, rc.item_block(first), rc.item_block(second), rc.END])
    log['two_blocks'] = [vt.record_digest(v) for v in seen] == [vt.record_digest(vca.record_view(spec, first)), vt.record_digest(vca.record_view(spec, second))]
    remote.callback = default_callback
    status_row = {}
    status_ok = rc.statuses(remote, status_row)
    log['statuses'] = status_row['statuses']
    handle, _error, _events, packets = remote.call(None)
    start_packet = base.packet_fields(packets[0]) if len(packets) == 1 else None
    native_start = vca.start_packet(vt.RemoteHeader(), spec)
    request_equal = start_packet is not None and native_start[32:].hex() == start_packet['tail']
    log['request_equal'] = request_equal
    verified = (start_ok and not bad and all(c['SDK_accepted'] for c in checks) and request_equal and log['two_blocks'] and status_ok
                and not any(e['native_accepted'] for e in edges))
    out_row.update({k: spec[k] for k in ('wire', 'family', 'header_channel', 'in_size')})
    return {'kind': 'remote_records', 'base_row': out_row, 'spec': spec, 'log': log, 'checks': checks, 'differing': bad,
            'boundaries': edges, 'request': {'packets': [start_packet]}, 'verified': verified}


def record_evidence(number, refined):
    """Coverage evidence of a verified record GET, from what the capture measured."""
    spec, log = refined['spec'], refined['log']
    info = RECORD_GETS[number]
    start = ('%d-byte start structure (learned map, %d-byte tail)' % (spec['in_size'], spec['start_tail_size'])
             if spec.get('start_serialize') and not info.get('constant_start') else
             'constant start tail' if not spec['in_size'] else '%d-byte start structure (dwSize only, constant tail)' % spec['in_size'])
    if info.get('head_view'):
        item = ('item = a fixed %d-byte head -> %d-byte structure (learned map; %d validated head bytes held at accepted values); '
                'longer items: the extra bytes are ignored; shorter ones are read past by the SDK and refused natively' % (
                    spec['data_at'], spec['struct_size'], len(spec.get('validated', {}))))
    elif not spec['buffers']:
        item = ('every item gives the same %d-byte structure (all zero): the SDK copies nothing from the item (items of 1..%d '
                'bytes, zero, random, all-0xFF)' % (spec['struct_size'], info['max_item']))
    else:
        b = spec['buffers'][0]
        length = ('= a string (its length up to the first NUL, the whole item without one)' if b['len'][0] == 'strlen' else
                  '= BE32 length at %d, then the bytes from %d' % (b['len'][1], spec['data_at']))
        item = ('item %s -> %d-byte structure holding the length and a pointer at %d to an SDK copy of the bytes, compared with '
                'the pointer fields at 0 and the bytes read through the pointer%s' % (
                    length, spec['struct_size'], b['ptr_out'],
                    '; first head word accepted per byte (%s values)' % ', '.join('%s: %d' % kv for kv in sorted(log['head_word_tables'].items()))
                    if log.get('head_word_tables') else ''))
    edges = log.get('edges') or []
    over = [e for e in edges if e['sdk_accepted'] and not e['native_accepted']]
    return ('long connection (NET_DVR_StartRemoteConfig, start command 0x%x, %s): start request equal to the SDK; %s; equal to the SDK '
            'on %d items; two blocks in one session in order; statuses 1000/1002/23 as the generic survey; one item per block%s' % (
                spec['wire'], start, item, len(refined['checks']),
                '; the SDK also accepts an item one byte short and reads past it: refused natively' if over else
                ('; one byte short refused on both sides' if edges else '')))


def record_get_with_evidence(args, bench, row):
    result = record_get(args, bench, row)
    if result.get('verified'):
        result['evidence'] = record_evidence(int(row['sdk']), result)
    return result


for _number in RECORD_GETS:
    base.CUSTOM_REFINE[_number] = record_get_with_evidence


def configure():
    """Point the shared pipeline at this block's targets and files (script runs only)."""
    base.TARGETS = TARGETS
    base.FIXTURE = ROOT / 'tests' / 'fixtures' / 'test_fn_longconn_sdk_fixtures.json'
    base.LAYOUTS = ROOT / 'localcamhub_app/cameras/hikvision/camera_native_fn_longconn_layouts.py'
    base.COVERAGE = ROOT / 'docs' / 'coverage' / 'fn_longconn.json'
    base.BLOCKERS = BLOCKERS
    base.REFINE_SCRIPT = str(Path(__file__).resolve())
    base.MODULE_NAME = 'camera_native_fn_longconn'
    base.GENERATOR = 'tools/fn_longconn_capture.py'


if __name__ == '__main__':
    configure()
    raise SystemExit(base.main())
