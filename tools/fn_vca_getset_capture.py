# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Owner-run original-SDK capture of the VCA analytics and face database GET/SET identifiers the
bulk codec left not_done (round 11).

NOT part of the runtime package and never imported by it. Loopback only, synthetic data only,
the original SDK as a black box. Same pipeline as tools/fn_getset_capture.py (reused: the bulk
survey child of tools/bulk_config_capture.py, the cell repair, the checks, the login checks and
``generate``), with its own target list and output files:

    python tools/fn_vca_getset_capture.py capture --sdk-dir <SDK copy> --journal <dir outside the repo> [--only A,B]
    python tools/fn_vca_getset_capture.py generate --journal <same dir> [--allow-partial]

``generate`` writes camera_native_fn_vca_getset_layouts.py, test_fn_vca_getset_sdk_fixtures.json
and docs/coverage/fn_vca_getset.json.
"""
from __future__ import annotations
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
for _path in (ROOT, ROOT / 'tools'):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))
import fn_getset_capture as base  # noqa: E402

TARGETS = (
    'NET_DVR_SET_VCA_LINE_SEGMENT', 'NET_DVR_GET_VCA_LINE_SEGMENT', 'NET_DVR_GET_IVMS_MASK_REGION', 'NET_DVR_GET_IVMS_BEHAVIORCFG',
    'NET_DVR_SET_CALIBRATION', 'NET_DVR_GET_CALIBRATION', 'NET_DVR_SET_AID_RULECFG', 'NET_DVR_SET_AID_RULECFG_V41',
    'NET_DVR_GET_VCA_RULE_COLOR_CFG', 'NET_DVR_GET_SCENECHANGE_DETECTIONCFG', 'NET_DVR_GET_TRAVERSE_PLANE_DETECTION',
    'NET_DVR_GET_FIELD_DETECTION', 'NET_DVR_GET_DEFOCUSPARAM', 'NET_DVR_SET_RULECFG_V42', 'NET_DVR_SET_VCA_DETION_CFG_V40',
    'NET_DVR_GET_VCA_DETION_CFG_V40', 'NET_DVR_GET_HEATMAP_RESULT', 'NET_DVR_GET_CALIBRATE_POINT', 'NET_DVR_GET_VQD_LOOP_DIAGNOSE_CFG',
    'NET_DVR_GET_VQD_DIAGNOSE_INFO', 'NET_DVR_GET_FACE_AND_TEMPLATE', 'NET_DVR_SET_FACE_AND_TEMPLATE', 'NET_DVR_GET_FACE',
    'NET_DVR_SET_FACE', 'NET_DVR_SET_FACE_DETECT')
def _bulk_blockers():
    """The bulk codec's blocker of each target (docs/coverage/bulk_config.json, read only)."""
    import json
    rows = json.loads((ROOT / 'docs' / 'coverage' / 'bulk_config.json').read_text(encoding='utf-8'))
    return {row['name']: 'bulk codec: ' + row.get('blocker', '') for row in rows if row['name'] in TARGETS}


BLOCKERS = _bulk_blockers()
_LOGIN_SCAN = ('; round 11: every bit of the second login reply (bytes 4..251 of the synthetic body) set alone: Get/SetDVRConfig '
               '(4 KiB and 64 KiB) and Get/SetDeviceConfig (64-byte condition) still 17 with nothing sent (byte 73 bit 6 makes '
               'the login itself fail with 154)')
for _name in ('NET_DVR_GET_VCA_LINE_SEGMENT', 'NET_DVR_SET_VCA_LINE_SEGMENT', 'NET_DVR_GET_CALIBRATE_POINT', 'NET_DVR_SET_FACE'):
    BLOCKERS[_name] = BLOCKERS.get(_name, '') + _LOGIN_SCAN
for _name in ('NET_DVR_GET_VCA_LINE_SEGMENT', 'NET_DVR_SET_VCA_LINE_SEGMENT', 'NET_DVR_GET_CALIBRATE_POINT', 'NET_DVR_SET_FACE'):
    BLOCKERS[_name] += ('; NET_DVR_StartRemoteConfig also refused with 17 for every start size 0..2048 (zeros or 0xFF after dwSize); '
                        'round 11 ter: 758 logins with whole device-type values (login reply byte 52 = byDVRType and the low byte of '
                        'wDevType, 0..255; byte 51 1..255; 19 types x 13 analog / IP channel counts at bytes 53 / 60) still 17 with '
                        'nothing sent; with the structure right before a guard page (SETs, up to 1 MiB) 17 at once, no read past the '
                        'buffer; wDevType 0..65535 (login reply bytes 66 / 67, the map measured by the preview session), one fresh login each: '
                        'all 17 with nothing sent')
BLOCKERS['NET_DVR_SET_FACE_AND_TEMPLATE'] = BLOCKERS.get('NET_DVR_SET_FACE_AND_TEMPLATE', '') + (
    '; a long-connection SET (start command 0x1120b6, 168-byte start structure): the data goes through NET_DVR_SendRemoteConfig, '
    'not measured for this identifier')
# -- GET_CALIBRATION (183) -------------------------------------------------------------------------
# Measured (round 11): a union chosen by wire byte 5 (the calibration type). Types 1..6 each fill
# the structure from byte 8 on with their own map (WORD thousandths -> float32, bits, copies);
# every other value leaves it zero. The bulk survey's random bodies almost never hit 1..6, so its
# view kept 12 unexplained cells. Type 5: the BE32 at 8 copied, the BE32 at 12 and 16 as float32
# = v / 1000 - 360 ('deg360', exact on 342 values), and the 12 bytes all zero when either of the
# two angle words is 0 ('gate_nz'). Arms 1..4 and 6 are learned by the bulk learner (index
# patterns + the float/bit second pass of bulk_config_refine, reused read-only) with byte 5 held.
CAL_GET, CAL_SELECTOR, CAL_TYPES = 183, 5, (1, 2, 3, 4, 5, 6)


def calibration_inputs(probe):
    """Extra check inputs: every selector value 0..8, 100 and 255 with random and small-value
    bodies; for type 5 also zero angle words and angle words around 360,000."""
    import random
    import struct
    if probe.number != CAL_GET:
        return []
    prefix = base.bulk.header_bytes(probe.header, probe.size)
    out = []
    for value in tuple(range(0, 9)) + (100, 255):
        for seed in range(3):
            rng = random.Random('calibration:%d:%d' % (value, seed))
            body = bytearray(rng.randbytes(probe.size) if seed != 1 else bytes(rng.randrange(0, 4) for _ in range(probe.size)))
            body[:len(prefix)] = prefix; body[CAL_SELECTOR] = value
            out.append(('type%d_%d' % (value, seed), bytes(body)))
    for label, words in (('zero_second', (7, 0, 2500)), ('zero_third', (7, 1500, 0)), ('edges', (360000, 359999, 360001)),
                         ('large', (0xFFFFFFFF, 0x80000000, 0x7FFFFFFF))):
        body = bytearray(probe.body(61)); body[CAL_SELECTOR] = 5
        struct.pack_into('!3I', body, 8, *words)
        out.append(('type5_' + label, bytes(body)))
    return out


def calibration_get(args, bench, row):
    import struct
    bc = base.bc
    probe = base.GetProbe(bench, row)
    prefix = base.bulk.header_bytes(probe.header, probe.size)
    fixed = [(0, prefix.hex())] if prefix else []
    log = {'arms': {}}
    default = bc.learn(probe.get, probe.size, fixed + [(CAL_SELECTOR, '00')], 'calibration:default')
    if default.get('result') != 'learned' or default.get('unmapped'):
        return {'kind': 'get_view', 'verified': False, 'log': dict(log, default=default.get('result'))}
    arms = {}
    for value in CAL_TYPES:
        held = fixed + [(CAL_SELECTOR, bytes([value]).hex())]
        learned = bc.learn(probe.get, probe.size, held, 'calibration:%d' % value)
        if learned.get('result') != 'learned':
            log['arms'][value] = learned.get('result'); continue
        if value == 5:
            # measured rule (see above): replace the unexplained angle cells
            segments = [list(s) for s in learned['segments'] if not (s[2] == 'x' and 12 <= s[0] < 20)]
            segments += [[12, 4, 'deg360', 12, 0], [16, 4, 'deg360', 16, 0], [8, 12, 'gate_nz', 0, [12, 16]]]
            learned['segments'] = segments; learned['unmapped'] = sum(s[1] for s in segments if s[2] == 'x')
        else:
            inputs = [('arm%d_%d' % (value, seed), base.bulk._fixed(probe.body(70 + seed), held)) for seed in range(4)]
            checks = bc.check(probe.get, learned, inputs)
            bc.improve(probe.get, learned, inputs, 'get', probe.size, held, checks)
        log['arms'][value] = {'unmapped': learned.get('unmapped'), 'kinds': sorted({s[2] for s in learned['segments']})}
        arms[str(value)] = [[list(s) for s in learned['segments']], [list(r) for r in learned.get('rules', [])]]
    # the default arm was learned with the selector held at 0: the SDK copies it (byte 5)
    default_segments = base.without_cells([list(s) for s in default['segments']], {CAL_SELECTOR}) + [[CAL_SELECTOR, 1, 'w', CAL_SELECTOR, 1]]
    segments = [[0, probe.size, 'vunion', CAL_SELECTOR, arms]] + default_segments
    rules = [list(r) for r in default.get('rules', [])]
    checks, bad = base.compare(probe, segments, rules, base.check_inputs(probe, segments))
    probe.get(probe.body(base.CHECK_SEEDS[0]))
    unmapped = base.has_unmapped(segments) or any(base.has_unmapped(arm[0]) for arm in arms.values())
    return {'kind': 'get_view', 'log': log, 'view': segments, 'view_rules': rules, 'checks': checks, 'differing': len(bad),
            'unmapped': unmapped, 'request': {'input': 'seed%d' % base.CHECK_SEEDS[0], 'packets': [base.packet_fields(p) for p in probe.last_packets]},
            'verified': not bad and not unmapped and len(arms) == len(CAL_TYPES) and all(c.get('SDK_accepted') for c in checks)}


# -- SET_CALIBRATION (182) -------------------------------------------------------------------------
# The same union on structure byte 5 (request 0x100080: BE32 channel, then the 260-byte body).
# Floats go out by the SDK's rules: single WORD thousandths (milli16), rectangles x/y/w/h as four
# such WORDs or all zero when w or h is negative or above 65.535 (rect16, each rectangle on its
# own), BE32 thousandths (milli32, measured on 37 values); type 5 sends its two angles as
# milli32(x + 360). The arms are learned by the bulk learner (index patterns, reused read-only)
# with byte 5 held; its float kinds are replaced by these rules, with rectangles grouped when the
# checks need it.
CAL_SET = 182
F16_KINDS, F32_KINDS = ('f16k', 'f16r', 'f16t'), ('f32r', 'f32t')


def calibration_set_inputs(probe):
    """Extra check inputs: every selector value 0..8, 100, 255 with random bytes, floats in
    -3..3, positive floats 0..60 and small values; type 5 angles at the edges."""
    import random
    import struct
    if probe.number != CAL_SET:
        return []
    out = []
    for value in tuple(range(0, 9)) + (100, 255):
        for seed, kind in enumerate(('bytes', 'floats', 'positive', 'small')):
            rng = random.Random('calibration-set:%d:%d' % (value, seed))
            words = probe.abi // 4
            data = {'bytes': lambda: rng.randbytes(probe.abi),
                    'floats': lambda: b''.join(struct.pack('<f', rng.uniform(-3, 3)) for _ in range(words)),
                    'positive': lambda: b''.join(struct.pack('<f', rng.uniform(0, 60)) for _ in range(words)),
                    'small': lambda: bytes(rng.randrange(0, 4) for _ in range(probe.abi))}[kind]()
            data = bytearray(base.bulk._fixed(bytes(data).ljust(probe.abi, b'\0'), probe.fixed)); data[CAL_SELECTOR] = value
            out.append(('type%d_%s' % (value, kind), probe.source(bytes(data))))
    for label, angles in (('zero', (0.0, 0.0)), ('edges', (-360.0, 359.999)), ('large', (1e6, -1e6)), ('nan', (float('nan'), float('inf')))):
        data = bytearray(base.bulk._fixed(bytes(probe.abi), probe.fixed)); data[CAL_SELECTOR] = 5
        struct.pack_into('<I2f', data, 8, 7, *angles)
        out.append(('type5_angles_' + label, probe.source(bytes(data))))
    return out


def _float_groups(segments):
    """Runs of four float fields (x, y, w, h candidates): consecutive in the structure and on the wire."""
    floats = sorted([s for s in segments if s[2] in F16_KINDS], key=lambda s: s[3])
    groups, k = [], 0
    while k <= len(floats) - 4:
        group = floats[k:k + 4]
        if [s[3] - group[0][3] for s in group] == [0, 4, 8, 12] and [s[0] - group[0][0] for s in group] == [0, 2, 4, 6]:
            groups.append(tuple(group)); k += 4
        else:
            k += 1
    return groups


def _calibration_arm(segments, value, rects=()):
    """Arm with the SDK float rules: float fields -> milli16, the groups in ``rects`` -> rect16,
    BE32 floats -> milli32; type 5: the two angles as milli32(x + 360)."""
    floats = [s for s in segments if s[2] in F16_KINDS]
    out = [list(s) for s in segments if s[2] not in F16_KINDS + F32_KINDS]
    grouped = {id(s) for group in rects for s in group}
    out += [[group[0][0], 8, 'rect16', group[0][3], 0] for group in rects]
    out += [[s[0], 2, 'milli16', s[3], 0] for s in floats if id(s) not in grouped]
    out += [[s[0], 4, 'milli32', s[3], 0] for s in segments if s[2] in F32_KINDS]
    if value == 5:
        out = [s for s in out if s[0] + s[1] <= 12 or s[0] >= 20] + [[12, 4, 'milli32', 12, 360], [16, 4, 'milli32', 16, 360]]
    return out


def _mismatch(probe, segments, inputs):
    return len(base.set_compare(probe, segments, [], inputs)[1])


def _fill_gaps(probe, segments, inputs):
    """4-byte wire gaps the learner left constant but the SDK fills (a BE32 float the index
    patterns could not reveal): each free structure float field is tried as milli32 there."""
    covered = set()
    for s in segments:
        if s[2] != 'c':
            covered.update(range(s[0], s[0] + s[1]))
    used = {s[3] + k for s in segments if s[2] not in ('c',) for k in range(4 if s[2] in ('milli16', 'milli32', 'rect16') else 1)}
    actual = [probe.put_source(data) for _label, data in inputs]
    gaps = sorted({(i // 4) * 4 for out in actual if out for i in range(8, len(out)) if out[i] and i not in covered})
    for gap in gaps:
        if any(cell in covered for cell in range(gap, gap + 4)):
            continue
        for origin in range(8, probe.abi - 3, 4):
            if origin in used:
                continue
            trial = [s for s in segments if not (s[2] == 'c' and s[0] < gap + 4 and gap < s[0] + s[1])] + [[gap, 4, 'milli32', origin, 0]]
            if all(out is None or base.getset.apply(trial, data, probe.body_size)[gap:gap + 4] == out[gap:gap + 4]
                   for (_label, data), out in zip(inputs, actual)):
                segments = trial; used.add(origin); covered.update(range(gap, gap + 4)); break
    return segments


def calibration_set(args, bench, row):
    bc = base.bc
    probe = base.SetProbe(bench, row)
    log = {'arms': {}}
    held_default = probe.fixed + [(CAL_SELECTOR, '00')]
    default = bc.learn(probe.put, probe.abi, held_default, 'calibration-set:default', direction='set')
    if default.get('result') != 'learned' or default.get('unmapped'):
        return {'kind': 'set_serialize', 'verified': False, 'log': dict(log, default=default.get('result'))}
    default_segments = base.without_cells([list(s) for s in default['segments']], {CAL_SELECTOR}) + [[CAL_SELECTOR, 1, 'w', CAL_SELECTOR, 1]]
    arms = {}
    for value in CAL_TYPES:
        held = probe.fixed + [(CAL_SELECTOR, bytes([value]).hex())]
        learned = bc.learn(probe.put, probe.abi, held, 'calibration-set:%d' % value, direction='set')
        if learned.get('result') != 'learned':
            log['arms'][value] = learned.get('result'); continue
        trial_inputs = [item for item in calibration_set_inputs(probe) if item[0].startswith('type%d_' % value)]
        learned_segments = [s for s in learned['segments'] if not (value == 5 and s[2] == 'x')]
        rects = []
        segments = _calibration_arm(learned_segments, value, rects)
        score = _mismatch(probe, segments, trial_inputs)
        for group in _float_groups(learned_segments):  # a rectangle only where the SDK zeroes it
            trial = _calibration_arm(learned_segments, value, rects + [group])
            trial_score = _mismatch(probe, trial, trial_inputs)
            if trial_score < score:
                rects.append(group); segments, score = trial, trial_score
        if score:
            segments = _fill_gaps(probe, segments, trial_inputs); score = _mismatch(probe, segments, trial_inputs)
        log['arms'][value] = {'rectangles': len(rects), 'differing_cells': score, 'kinds': sorted({s[2] for s in segments})}
        arms[str(value)] = [segments, []]
    segments = [[0, probe.body_size, 'vunion', CAL_SELECTOR, arms]] + default_segments
    checks, bad = base.set_compare(probe, segments, [], base.set_inputs(probe, segments))
    probe.put_source(base.random_source(probe, base.CHECK_SEEDS[0]))
    request = {'input': 'random%d' % base.CHECK_SEEDS[0], 'packets': [base.packet_fields(p) for p in probe.last_packets]}
    unmapped = base.has_unmapped(segments) or any(base.has_unmapped(arm[0]) for arm in arms.values())
    verified = not bad and not unmapped and len(arms) == len(CAL_TYPES) and all(c.get('SDK_accepted') for c in checks)
    result = {'kind': 'set_serialize', 'log': log, 'serialize': segments, 'serialize_rules': [], 'checks': checks, 'differing': len(bad),
              'unmapped': unmapped, 'request': request, 'verified': verified}
    if verified:
        # the byte-86 login gate, as for every verified SET of the pipeline
        result['extra'] = base.set_extra_checks(args.sdk_dir, bench, row, segments, [])
        result['verified'] = result['extra']['verified']
    return result


# -- SET_RULECFG_V42 (5050) ------------------------------------------------------------------------
# Measured (round 11): SetDeviceConfig (empty but non-NULL condition: NULL crashes the SDK) sends
# 0x100066, the SetPositionRule form (1,916-byte tail, eight 216-byte rules), from the 16,808-byte
# V42 structure (rules 1,040 bytes apart). The bulk learner (index patterns, reused read-only) maps
# names, copies, the seven 8-byte pieces and the BE32; the two rectangles of each rule follow the
# SetPositionRule cascade ('rects16': from the first invalid rectangle every one is zero). Wire
# byte 7 is an SDK counter, not a structure field: 29 on the first call of an SDK process, one less
# on every SET_RULECFG_V42 call (no other call moves it, logins do not reset it), then 1 for good.
# The counter is not emulated: the codec writes 1 (the value it keeps after 28 calls) and the checks
# compare everything but that byte (set to 1 in the stored digests and request, so they equal the
# native tail); the counter itself is measured in a fresh process (rule42_sequence) and documented.
# Bytes 176..187 and 192..199 of each rule are two channel bitmaps ('listbits'): list A, 64 LE32
# entries from rule offset 396 gated by the LE32 at 392 (0 -> empty), values 1..95 (96 sets nothing);
# list B, 64 LE32 entries from 716, no gate, values 1..64; both stop at the first 0 or 0xFFFFFFFF.
RULE42_SET, RULE42_SEQUENCE_BYTE = 5050, 7


def _mask(tail):
    tail = bytearray(tail)
    if len(tail) > RULE42_SEQUENCE_BYTE:
        tail[RULE42_SEQUENCE_BYTE] = 1  # the value the codec writes (counter not emulated)
    return bytes(tail)


def _float_runs(segments, length):
    """Runs of ``length`` float fields consecutive in the structure (step 4) and on the wire (step 2)."""
    floats = sorted([s for s in segments if s[2] in F16_KINDS], key=lambda s: s[3])
    runs, k = [], 0
    while k <= len(floats) - length:
        run = floats[k:k + length]
        if [s[3] - run[0][3] for s in run] == list(range(0, 4 * length, 4)) and [s[0] - run[0][0] for s in run] == list(range(0, 2 * length, 2)):
            runs.append(run); k += length
        else:
            k += 1
    return runs


def rule42_inputs(probe):
    """Extra check inputs: random rules with valid / invalid rectangles and small values."""
    import random
    import struct
    if probe.number != RULE42_SET:
        return []
    out = []
    for seed in range(4):  # channel lists: switch on, entries 0..70 and terminators in random places
        rng = random.Random('rule42:lists:%d' % seed)
        data = bytearray(rng.randrange(0, 4) for _ in range(probe.abi))
        for rule in range(8):
            at = 20 + 1040 * rule
            struct.pack_into('<I', data, at + 392, rng.choice([0, 1, 5, 200]))
            for first in (396, 716):
                length = rng.randrange(0, 70)
                for k in range(64):
                    value = rng.randrange(1, 71) if k < length else rng.choice([0, 0xFFFFFFFF, rng.randrange(0, 4)])
                    struct.pack_into('<I', data, at + first + 4 * k, value)
        data = bytearray(base.bulk._fixed(bytes(data), probe.fixed))
        out.append(('rule42_lists%d' % seed, probe.source(bytes(data))))
    for seed, kind in enumerate(('valid', 'mixed', 'negative', 'small')):
        rng = random.Random('rule42:%s' % kind)
        data = bytearray(rng.randrange(0, 4) for _ in range(probe.abi)) if kind == 'small' else bytearray(rng.randbytes(probe.abi))
        if kind != 'small':
            for rule in range(8):
                for r in range(2):
                    at = 20 + 1040 * rule + 128 + 16 * r
                    lo, hi = {'valid': (0, 60), 'mixed': (-2, 70), 'negative': (-60, 0)}[kind]
                    struct.pack_into('<4f', data, at, *(rng.uniform(lo, hi) for _ in range(4)))
        data = bytearray(base.bulk._fixed(bytes(data), probe.fixed))
        out.append(('rule42_' + kind, probe.source(bytes(data))))
    return out


def rule42_compare(probe, segments, inputs):
    import hashlib
    rows, bad = [], set()
    for label, data in inputs:
        actual = probe.put_source(data)
        if actual is None:
            rows.append({'input': label, 'SDK_accepted': False}); continue
        actual = _mask(actual); native = _mask(base.getset.apply(segments, bytes(data), probe.body_size))
        diff = [i for i in range(max(len(actual), len(native))) if i >= len(native) or i >= len(actual) or native[i] != actual[i]]
        bad.update(diff)
        rows.append({'input': label, 'SDK_accepted': True, 'sdk_sha256': hashlib.sha256(actual).hexdigest(), 'native_equal': not diff,
                     'differing': len(diff)})
    return rows, bad


def rule42_sequence(sdk_dir, calls=34):
    """Wire byte 7 of SET_RULECFG_V42 over ``calls`` calls of a fresh SDK process (run as a child)."""
    import argparse
    import struct
    oracle = base.oracle
    with oracle.bench(argparse.Namespace(sdk_dir=sdk_dir, sdk_log_dir=None)) as (sdk, device, uid):
        bench = base.bc.Bench(sdk, device, uid); device.take()
        structure = bytearray(16808); struct.pack_into('<I', structure, 0, len(structure))
        values = []
        for _ in range(calls):
            _ok, _error, _status, packets = bench.dwrite(RULE42_SET, 1, b'', bytes(structure))
            values.append(packets[0][32 + RULE42_SEQUENCE_BYTE] if packets else None)
    return values


def rule42_set(args, bench, row):
    import json
    import subprocess
    import struct
    bc = base.bc
    # The bulk survey took a 4-byte structure (the SDK does not check the input size and reads on):
    # the measured shape is the 16,808-byte V42 structure (dwSize first) with an empty condition.
    row = dict(row, abi_size=16808, body_size=1916, cond_size=0, count=1, fixed=[[0, struct.pack('<I', 16808).hex()]])
    probe = base.SetProbe(bench, row)
    learned = bc.learn(probe.put, probe.abi, probe.fixed, 'rule42', direction='set')
    if learned.get('result') != 'learned':
        return {'kind': 'set_serialize', 'verified': False, 'log': {'learn': learned.get('result')}}
    runs = _float_runs(learned['segments'], 8)
    run_cells = {id(s) for run in runs for s in run}
    segments = [list(s) for s in learned['segments'] if id(s) not in run_cells and not (s[2] == 'x' and s[0] == RULE42_SEQUENCE_BYTE)]
    segments += [[run[0][0], 16, 'rects16', run[0][3], 2] for run in runs]
    # the SDK counter is not emulated: 1, its value from the 29th call of a process on (masked)
    segments.append([RULE42_SEQUENCE_BYTE, 1, 'c', 1, 1])
    # channel lists -> bitmaps (measured): list A = LE32 switch at rule offset 392, 64 entries from
    # 396 -> wire bytes 176..187 of the rule (values 1..95: 96 sets nothing); list B = 64 entries from 716 ->
    # wire bytes 192..199 (values 1..64); each ends at the first 0 or 0xFFFFFFFF, other values skipped
    for rule in range(8):
        source, wire = 20 + 1040 * rule, 116 + 216 * rule
        cells = set(range(wire + 176, wire + 188)) | set(range(wire + 192, wire + 200))
        segments = base.without_cells(segments, cells)
        segments.append([wire + 176, 12, 'listbits', source + 396, {'gate': source + 392, 'count': 64, 'bits': 95}])
        segments.append([wire + 192, 8, 'listbits', source + 716, {'gate': None, 'count': 64, 'bits': 64}])
    inputs = base.set_inputs(probe, segments)
    checks, bad = rule42_compare(probe, segments, inputs)
    probe.put_source(base.random_source(probe, base.CHECK_SEEDS[0]))
    packets = [bytes(p[:32]) + _mask(p[32:]) for p in probe.last_packets]
    child = subprocess.run([sys.executable, '-W', 'ignore', str(Path(__file__).resolve()), 'rule42-sequence', args.sdk_dir],
                           capture_output=True, text=True, timeout=600)
    marker = [line for line in child.stdout.splitlines() if line.startswith('RESULT ')]
    sequence = json.loads(marker[-1][7:]) if marker else None
    expected = [max(1, 29 - k) for k in range(len(sequence or []))]
    unmapped = base.has_unmapped(segments)
    verified_sequence = sequence == expected  # documented, not emulated (the codec writes 1)
    return {'kind': 'set_serialize', 'base_row': row, 'log': {'rectangle_runs': len(runs), 'sequence': sequence, 'sequence_as_emulated': sequence == expected},
            'serialize': segments, 'serialize_rules': [], 'checks': checks, 'differing': len(bad), 'unmapped': unmapped,
            'request': {'input': 'random%d' % base.CHECK_SEEDS[0], 'packets': [base.packet_fields(p) for p in packets]},
            'verified': not bad and not unmapped and verified_sequence and len(runs) == 8 and all(c.get('SDK_accepted') for c in checks)}


# -- SET_AID_RULECFG (404) and SET_AID_RULECFG_V41 (5014) -------------------------------------------
# Measured (round 11): both send 0x1000b4 with the same 2,508-byte body (eight 308-byte rules from
# wire 16, after a 16-byte header). 404 puts the channel in the header and as the first BE32 of the
# tail (family 0x63000002); V41 only in the tail (header channel 0, family 0x63000000), so the
# bulk survey called its form unclear. Neither checks dwSize or the buffer size: the SDK reads the
# whole structure of the matching GET (405: 3,596 bytes, rules 444 apart; 5013: 5,868 bytes, rules
# 716 apart), past the 3,540 / 5,612 bytes the bulk survey assumed, so the rows use those sizes.
# On top of the bulk learner's map (index patterns, reused read-only), per rule:
# - the 32-byte name is a string ('z': zero from the first NUL);
# - wire bytes 204..215 and 220..227 are two bitmaps built from 96 / 64 structure bytes ('shlbits':
#   wire byte k // 8 |= byte k << k % 8, the raw byte, not a boolean);
# - the two rectangles at wire 40..55 follow the SetPositionRule cascade ('rects16'), the other
#   floats are thousandths ('milli16');
# - the learner's float fields with another scale (x10, x10000, x1000000) and any field that runs
#   into a bitmap are artefacts of the bitmaps (wire byte 219 is always 0) and are dropped.
AID_SET, AID_SET41 = 404, 5014
AID_LAYOUT = {AID_SET: {'abi': 3596, 'stride': 444, 'lists': (260, 356)},
              AID_SET41: {'abi': 5868, 'stride': 716, 'lists': (428, 524)}}
AID_RULES, AID_WIRE_RULE, AID_WIRE_FIRST = 8, 308, 16


def aid_row(row):
    """The bench row with the measured request form and structure size."""
    import struct
    number = int(row['sdk'])
    abi = AID_LAYOUT[number]['abi']
    out = dict(row, path='dvr', wire=0x1000b4, body_size=2508, abi_size=abi, fixed=[[0, struct.pack('<I', abi).hex()]])
    out['family'], out['channel'] = (0x63000002, 'header_and_tail_be32') if number == AID_SET else (0x63000000, 'tail_be32')
    out.pop('result', None)
    return out


def aid_segments(learned, number):
    """The learned map with the measured AID rules (names, bitmaps, rectangle cascade, thousandths)."""
    layout = AID_LAYOUT[number]
    first, second = layout['lists']
    regions = []
    for rule in range(AID_RULES):
        wire = AID_WIRE_FIRST + AID_WIRE_RULE * rule
        regions += [(wire, wire + 32), (wire + 204, wire + 216), (wire + 219, wire + 228)]
    segments = [list(s) for s in learned
                if not (s[2] in F16_KINDS + F32_KINDS and s[4] != 1000)
                and not any(s[0] < hi and lo < s[0] + s[1] for lo, hi in regions)]
    rects = [g for g in _float_groups(segments) if (g[0][0] - AID_WIRE_FIRST) % AID_WIRE_RULE in (40, 48)]
    segments = _calibration_arm(segments, None, rects)
    for rule in range(AID_RULES):
        wire, source = AID_WIRE_FIRST + AID_WIRE_RULE * rule, AID_WIRE_FIRST + layout['stride'] * rule
        segments = [s for s in segments if not (s[2] == 'rect16' and s[0] in (wire + 40, wire + 48))]
        segments += [[wire, 32, 'z', source, 1], [wire + 40, 16, 'rects16', source + 40, 2],
                     [wire + 204, 12, 'shlbits', source + first, 96], [wire + 220, 8, 'shlbits', source + second, 64]]
    return segments


def aid_inputs(probe):
    """Extra check inputs: bitmap bytes with raw values, names with a NUL, rectangle cascades."""
    import random
    import struct
    if probe.number not in AID_LAYOUT:
        return []
    layout = AID_LAYOUT[probe.number]
    out = []
    for seed in range(3):
        rng = random.Random('aid:%d:%d' % (probe.number, seed))
        data = bytearray(rng.randrange(0, 4) for _ in range(probe.abi))
        for rule in range(AID_RULES):
            at = AID_WIRE_FIRST + layout['stride'] * rule
            for first, count in zip(layout['lists'], (96, 64)):
                for k in range(count):
                    data[at + first + k] = rng.choice([0, 0, 1, 2, 3, 9, 0x80, 0xFF, rng.randrange(256)])
            name = bytes(rng.randrange(0x41, 0x5B) for _ in range(32))
            cut = rng.randrange(0, 33)
            data[at:at + 32] = name[:cut] + b'\0' + name[cut + 1:] if cut < 32 else name  # text after the NUL
            for r, kind in enumerate(rng.sample(['valid', 'negative', 'large', 'valid'], 2)):
                lo, hi = {'valid': (0, 60), 'negative': (-60, 0), 'large': (60, 100)}[kind]
                struct.pack_into('<4f', data, at + 40 + 16 * r, *(rng.uniform(lo, hi) for _ in range(4)))
        data = bytearray(base.bulk._fixed(bytes(data), probe.fixed))
        out.append(('aid%d' % seed, probe.source(bytes(data))))
    return out


def aid_set(args, bench, row):
    bc = base.bc
    row = aid_row(row)
    probe = base.SetProbe(bench, row)
    learned = bc.learn(probe.put, probe.abi, probe.fixed, 'aid-set:%d' % probe.number, direction='set')
    log = {'learn': learned.get('result'), 'learner_unmapped': learned.get('unmapped')}
    if learned.get('result') != 'learned':
        return {'kind': 'set_serialize', 'base_row': row, 'log': log, 'verified': False}
    segments = aid_segments(learned['segments'], probe.number)
    checks, bad = base.set_compare(probe, segments, [], base.set_inputs(probe, segments))
    probe.put_source(base.random_source(probe, base.CHECK_SEEDS[0]))
    request = {'input': 'random%d' % base.CHECK_SEEDS[0], 'packets': [base.packet_fields(p) for p in probe.last_packets]}
    unmapped = base.has_unmapped(segments)
    verified = not bad and not unmapped and all(c.get('SDK_accepted') for c in checks)
    result = {'kind': 'set_serialize', 'base_row': row, 'log': log, 'serialize': segments, 'serialize_rules': [], 'checks': checks,
              'differing': len(bad), 'unmapped': unmapped, 'request': request, 'verified': verified}
    if verified:
        result['extra'] = base.set_extra_checks(args.sdk_dir, bench, row, segments, [])
        result['verified'] = result['extra']['verified']
    return result


# -- Framed GETs (round 11 bis) ----------------------------------------------------------------------
# Measured: these GETs send the inner request form (BE32 1, then the 76-byte condition with its
# size as BE16) and accept only a reply framed the same way: BE16 (length - 4) at 0, then the
# structure. The bulk size search (BE32 / BE16 size words equal to the length) never found it;
# TRAVERSE_PLANE / FIELD / DEFOCUS answered TRUE without writing anything through GetDVRConfig
# (the bulk survey's 'empty reply'), the device form (GetDeviceConfig, 76-byte condition) is the
# one that reads the reply. SCENECHANGE and VQD_LOOP accept only dwOutBufferSize equal to the
# structure size. GET_VCA_DETION_CFG_V40 is the GetDVRConfig form (channel inside the 80-byte
# request), reply framed the same way, structure = the extent the SDK writes (no lpBytesReturned).
# Reply bytes the SDK validates (each byte set alone to 1, 0x80, 0xFF on the zero framed body;
# full 256-value table where one was refused) are held in every check body and refused natively.
FRAMED = {3356: {'path': 'device', 'wire': 0x113209, 'size': 960, 'abi': 956},
          3360: {'path': 'device', 'wire': 0x113400, 'size': 1380, 'abi': 1440},
          3362: {'path': 'device', 'wire': 0x113402, 'size': 1380, 'abi': 1696},
          3364: {'path': 'device', 'wire': 0x113404, 'size': 368, 'abi': 364},
          6406: {'path': 'device', 'wire': 0x116230, 'size': 960, 'abi': 984},
          5052: {'path': 'dvr', 'wire': 0x116311, 'size': 1472, 'abi': None}}
FRAMED_COND = 76
# GET_VCA_DETION_CFG_V40 lists (measured one length at a time on the zero framed body):
# - BE32 counts at 240 / 568: the next count BE32 entries (80 in each list's wire area) -> LE32
#   from structure 240 / 16756 (entries 64..79 copied without the byte swap), 0xFFFFFFFF after (the SDK accepts counts up to 2155 with zero
#   entries, reading past the area: refused natively above 80); the counts are not stored;
# - 64-byte arrays at 892 and 1020, and 1084 with values at 1148: one record (k + 1, value) per
#   nonzero byte k, LE32 record count at 18804 / 23420 / 27520, 512 records filled with 0xFF.
DETION_GET = 5052
DETION_GET_LISTS = {
    'counts': ((243, '25'), (571, '50')),
    'held': ((244, 564), (572, 892), (892, 1212)),
    'struct': ((240, 240 + 4 * 4128), (16756, 16756 + 4 * 512), (18804, 18808 + 8 * 512), (23420, 23424 + 8 * 512),
               (27520, 27524 + 8 * 512)),
    'view': ((240, 4 * 4128, 'cntlist', 240, {'cap': 4128, 'max': 80, 'swap': 64}), (16756, 4 * 512, 'cntlist', 568, {'cap': 512, 'max': 80, 'swap': 64}),
             (18804, 4 + 8 * 512, 'nzrecords', 892, {'n': 64, 'values': None, 'cap': 512}),
             (23420, 4 + 8 * 512, 'nzrecords', 1020, {'n': 64, 'values': None, 'cap': 512}),
             (27520, 4 + 8 * 512, 'nzrecords', 1084, {'n': 64, 'values': 1148, 'cap': 512})),
}


def detion_get_inputs(probe):
    """Extra check bodies: list counts 0 / 1 / 80, sparse record bitmaps, the field at 1468."""
    import random
    import struct
    if probe.number != DETION_GET:
        return []
    out = []
    for seed, (first, second, mode) in enumerate(((0, 0, 0), (1, 80, 1), (80, 1, 0x27), (17, 0, 0x64))):
        rng = random.Random('detion-get:%d' % seed)
        body = bytearray(probe.body(30 + seed))
        struct.pack_into('!I', body, 240, first); struct.pack_into('!I', body, 568, second)
        for lo in (892, 1020, 1084):
            for k in range(64):
                body[lo + k] = rng.choice([0, 0, 0, 1, 0x80, rng.randrange(256)])
        struct.pack_into('!I', body, 1468, mode)
        out.append(('detion%d' % seed, bytes(body)))
    return out


def _framed_tables(run, body):
    """Validated reply bytes of a framed GET: byte -> 256-character acceptance table."""
    tables = {}
    for k in range(len(body)):
        probe_values = range(256) if k < 2 else (1, 0x80, 0xFF)
        refused = [v for v in probe_values if v != body[k] and run(body[:k] + bytes([v]) + body[k + 1:]) is None]
        if refused:
            tables[k] = ''.join('1' if v == body[k] or (k < 2 and v not in refused) or
                                (k >= 2 and run(body[:k] + bytes([v]) + body[k + 1:]) is not None) else '0' for v in range(256))
    return tables


def framed_get(args, bench, row):
    import struct
    bc = base.bc
    number = int(row['sdk']); info = FRAMED[number]
    size = info['size']
    row = dict(row, wire=info['wire'])
    row.pop('result', None)
    log = {}
    if info['path'] == 'device':
        if not row.get('cond_serialize'):
            work = dict(row)
            bc.device_get(bench, work, number, shape={'count': 1, 'cond_size': FRAMED_COND})
            for key in ('cond_serialize', 'cond_rules', 'tail_size', 'tail_const', 'header_channel', 'family', 'status13_error', 'empty_error',
                        'requests_ch1', 'requests_ch2', 'cond_checks'):
                if key in work:
                    row[key] = work[key]
            log['condition'] = {'result': work.get('result'), 'learned': bool(work.get('cond_serialize'))}
        row.update(path='device', count=1, cond_size=FRAMED_COND, out_size=info['abi'])
    frame = bytearray(size); struct.pack_into('!H', frame, 0, size - 4)
    frame = bytes(frame)
    abi = info['abi']
    if info['path'] == 'dvr':
        row.update(path='dvr', returned_unset=True)
        ok, _error, data, _packets = bench.read(number, 1, frame, info['wire'])
        abi = len(data) if ok else 0
        log['extent'] = abi
    if not abi:
        return {'kind': 'get_view', 'base_row': row, 'log': log, 'verified': False}
    row['size'] = {'result': 'accepted', 'wire_size': size, 'header': 'none', 'abi_size': abi, 'how': 'framed_be16_minus4'}
    probe = base.GetProbe(bench, row)
    tables = _framed_tables(probe.get, frame)
    log['validated'] = {str(k): t.count('1') for k, t in tables.items()}
    row['validated'] = {str(k): t for k, t in tables.items()}
    row['body_fixed'] = [[k, frame[k:k + 1].hex()] for k in sorted(tables)]
    learn_fixed = [(int(k), v) for k, v in row['body_fixed']]
    lists = DETION_GET_LISTS if number == DETION_GET else None
    if lists:
        # check bodies hold the two list counts inside their own wire areas; the learner sees
        # the lists and the record bitmaps at zero, their segments are the measured kinds
        row['body_fixed'] += [[k, v] for k, v in lists['counts']]
        learn_fixed = [(int(k), v) for k, v in row['body_fixed'] if k not in dict(lists['counts'])]
        learn_fixed += [(k, '00') for k, _v in lists['counts']] + [(k, '00') for lo, hi in lists['held'] for k in range(lo, hi)]
    probe = base.GetProbe(bench, row)
    learned = bc.learn(probe.get, size, learn_fixed, 'framed-get:%d' % number, 'get')
    log['learn'] = learned.get('result'); log['learner_unmapped'] = learned.get('unmapped')
    if learned.get('result') != 'learned':
        return {'kind': 'get_view', 'base_row': row, 'log': log, 'verified': False}
    view = [list(s) for s in learned['segments']]
    if lists:
        view = [s for s in view if not any(s[0] < hi and lo < s[0] + s[1] for lo, hi in lists['struct'])] + [list(s) for s in lists['view']]
    row.update(view=view, view_rules=learned.get('rules') or [])
    result = base.get_view_refine(bench, row)
    result['log'] = dict(result.get('log') or {}, framed=log)
    result['base_row'] = row
    return result


# -- SET_VCA_DETION_CFG_V40 (5051) -------------------------------------------------------------------
# Measured: SetDVRConfig with the 31,876-byte structure the GET (5052) writes sends 0x116312, an
# 80-byte block (BE32 1, the 76-byte condition with the channel as BE32 at 8) then the 1,468-byte
# structure body; dwSize is not checked, buffers below the structure crash the SDK (it reads the
# whole structure). The bulk survey tried the device path and 4-byte structures: 'no single request'.
DETION_SET, DETION_ABI = 5051, 31876
# two 64-entry LE32 lists (structure 240 and 16756) -> wire BE32 count, then the entries as BE32:
# count = index of the first 0xFFFFFFFF, every entry 0xFFFFFFFF from it on (delta debugging from
# the all-0xFF input: only a LE32 equal to 0xFFFFFFFF moves the count the learner saw as 64)
DETION_COUNTS = ((240, 240), (568, 16756))


def detion_inputs(probe):
    """Extra check inputs: random structures with a 0xFFFFFFFF terminator at a random index of each list."""
    import random
    import struct
    if probe.number != DETION_SET:
        return []
    out = []
    for seed in range(4):
        rng = random.Random('detion:%d' % seed)
        data = bytearray(rng.randbytes(probe.abi))
        for _wire, origin in DETION_COUNTS:
            for k in range(64):
                struct.pack_into('<I', data, origin + 4 * k, rng.choice([0, 1, 7, 0xFFFFFFFE, rng.randrange(1 << 32)]))
            if seed:
                struct.pack_into('<I', data, origin + 4 * rng.randrange(64), 0xFFFFFFFF)
        data = bytearray(base.bulk._fixed(bytes(data), probe.fixed))
        out.append(('detion_lists%d' % seed, probe.source(bytes(data))))
    return out


def detion_set(args, bench, row):
    import struct
    bc = base.bc
    log = {}
    structure = bytearray(DETION_ABI); struct.pack_into('<I', structure, 0, DETION_ABI)
    tails = {}
    for channel in (1, 2, 13):
        ok, _error, packets = bench.write(DETION_SET, channel, bytes(structure))
        tails[channel] = bytes(packets[0][32:]) if ok and len(packets) == 1 else None
    first = tails[1]
    template = None
    if first and all(tails[c] and len(tails[c]) == len(first) for c in tails):
        block = bytearray(first[:80]); struct.pack_into('!I', block, 8, 0)
        if all(tails[c][:80] == bytes(block[:8]) + struct.pack('!I', c) + bytes(block[12:]) and tails[c][80:] == first[80:] for c in tails):
            template = bytes(block)
    log['template'] = template.hex() if template else None
    row = dict(row, path='dvr', wire=0x116312, family=0x63000000, channel='tail_at', channel_offset=8, abi_size=DETION_ABI,
               body_size=len(first) - 80 if first else 0, fixed=[[0, struct.pack('<I', DETION_ABI).hex()]])
    for key in ('result', 'device_shape', 'device_scan', 'exact_scan', 'std_scan', 'first_structure', 'cond_size', 'count'):
        row.pop(key, None)
    if template is None:
        return {'kind': 'set_serialize', 'base_row': row, 'log': log, 'verified': False}
    row['tail_template'] = template.hex()
    probe = base.SetProbe(bench, row)
    # validated structure bytes: 64-byte blocks set to 0x01 on the zero structure, then each byte of a
    # refused block set to 1 / 0x80 / 0xFF, full table where one was refused (measured: the LE32 at
    # 27520 must be 0, every other value makes SetDVRConfig fail without sending)
    zero = bytes(base.bulk._fixed(bytes(DETION_ABI), probe.fixed))
    tables = {}
    for block in range(4, DETION_ABI, 64):
        trial = bytearray(zero); trial[block:block + 64] = b'\x01' * min(64, DETION_ABI - block)
        if probe.put(bytes(trial)) is not None:
            continue
        for k in range(block, min(block + 64, DETION_ABI)):
            if any(probe.put(zero[:k] + bytes([v]) + zero[k + 1:]) is None for v in (1, 0x80, 0xFF)):
                tables[k] = ''.join('1' if probe.put(zero[:k] + bytes([v]) + zero[k + 1:]) is not None else '0' for v in range(256))
    log['validated'] = {str(k): t.count('1') for k, t in tables.items()}
    row['validated'] = {str(k): t for k, t in tables.items()}
    row['fixed'] = row['fixed'] + [[k, '00'] for k in sorted(tables)]
    probe = base.SetProbe(bench, row)
    learned = bc.learn(probe.put, probe.abi, probe.fixed, 'detion-set', direction='set')
    log.update(learn=learned.get('result'), learner_unmapped=learned.get('unmapped'))
    if learned.get('result') != 'learned':
        return {'kind': 'set_serialize', 'base_row': row, 'log': log, 'verified': False}
    segments = [list(s) for s in learned['segments']]
    # the two lists (count + 64 entries, terminated by 0xFFFFFFFF), before the generic repair
    for wire, origin in DETION_COUNTS:
        segments = [s for s in segments if not (s[0] < wire + 260 and wire < s[0] + s[1])] + [[wire, 260, 'fflist', origin, 64]]
    segments, rules = base.repair_set(probe, {'serialize': segments, 'serialize_rules': learned.get('rules') or []}, log)
    checks, bad = base.set_compare(probe, segments, rules, base.set_inputs(probe, segments))
    probe.put_source(base.random_source(probe, base.CHECK_SEEDS[0]))
    request = {'input': 'random%d' % base.CHECK_SEEDS[0], 'packets': [base.packet_fields(p) for p in probe.last_packets]}
    unmapped = base.has_unmapped(segments)
    verified = not bad and not unmapped and all(c.get('SDK_accepted') for c in checks)
    result = {'kind': 'set_serialize', 'base_row': row, 'log': log, 'serialize': segments, 'serialize_rules': [list(r) for r in rules],
              'checks': checks, 'differing': len(bad), 'unmapped': unmapped, 'request': request, 'verified': verified}
    if verified:
        result['extra'] = base.set_extra_checks(args.sdk_dir, bench, row, segments, rules)
        result['verified'] = result['extra']['verified']
    return result


# -- GET_IVMS_MASK_REGION (173) and GET_IVMS_BEHAVIORCFG (177) ---------------------------------------
# Measured (round 11 ter): the bulk view had thousands of unexplained cells and its repair timed out,
# but the conversion is regular. One wire byte at a time on the zero body (then random bodies) gives:
# - MASK_REGION: dwSize 10,084; 28 units (wire 4 + 200u -> structure 4 + 360u), each LE32 360 and 4
#   zeros, then 4 polygons (wire 48 -> structure 88 bytes): the enable byte copied, the BE32 point
#   count as LE32, 10 points as BE16 x / y -> float32 v / 1000 ('f16'). Wire bytes 0..11 and the
#   unit headers are ignored.
def ivms_mask_view():
    view = [[0, 1, 'c', 0x64, 1], [1, 1, 'c', 0x27, 1], [2, 2, 'c', 0, 1]]
    for unit in range(28):
        wire, out = 4 + 200 * unit, 4 + 360 * unit
        view += [[out, 1, 'c', 0x68, 1], [out + 1, 1, 'c', 1, 1], [out + 2, 6, 'c', 0, 1]]
        for polygon in range(4):
            wp, sp = wire + 8 + 48 * polygon, out + 8 + 88 * polygon
            view += [[sp, 1, 'w', wp, 1], [sp + 1, 3, 'c', 0, 1], [sp + 4, 4, 'w', wp + 7, -1]]
            view += [[sp + 8 + 4 * k, 4, 'f16', wp + 8 + 2 * k, 1000] for k in range(20)]
    return view


# - BEHAVIORCFG: dwSize 53,772, wire byte 4 copied, the BE16 at 8 / 10 as LE16, then 224 rules
#   (wire 12 + 140r -> structure 12 + 240r). Each rule has a BE32 type at +40 (copied as LE32) that
#   is a bit mask: a single bit selects the rule's union arm (17 distinct arms over the 32 bits, some
#   bits share one); any other value (0, several bits) gives the default arm (the rule's fixed fields
#   only). Every arm is learned on rule 0 with the type held (140 -> 240 bytes, bulk learner reused
#   read-only) and applied to every rule ('runion').
BEHAVIOR_RULES, BEHAVIOR_WIRE, BEHAVIOR_OUT, BEHAVIOR_SEL = 224, 140, 240, 40
BEHAVIOR_TYPES = [0] + [1 << bit for bit in range(32)]


def ivms_mask(_bench, _row, _log):
    return ivms_mask_view()


def ivms_behavior(bench, row, log):
    import struct
    number, wire, size = int(row['sdk']), int(row['wire']), int(row['size']['wire_size'])

    def run(unit):
        body = bytearray(size); body[12:12 + BEHAVIOR_WIRE] = unit
        ok, _error, out, _p = bench.read(number, 1, bytes(body), wire)
        return out[12:12 + BEHAVIOR_OUT] if ok else None
    views, arms, learned_log = [], {}, {}
    for value in BEHAVIOR_TYPES:
        learned = base.bc.learn(run, BEHAVIOR_WIRE, [(BEHAVIOR_SEL, struct.pack('!I', value).hex())], 'behavior:%d' % value, 'get')
        learned_log[str(value)] = [learned.get('result'), learned.get('unmapped')]
        if learned.get('result') != 'learned' or learned.get('unmapped') or learned.get('out_size') != BEHAVIOR_OUT:
            log['arms'] = learned_log
            return None
        segments = [list(s) for s in learned['segments'] if not (s[0] < BEHAVIOR_SEL + 4 and BEHAVIOR_SEL < s[0] + s[1])]
        segments.append([BEHAVIOR_SEL, 4, 'w', BEHAVIOR_SEL + 3, -1])  # the type itself, BE32 -> LE32
        view = [sorted(segments), [list(r) for r in learned.get('rules') or []]]
        if view not in views:
            views.append(view)
        arms[str(value)] = views.index(view)
    default = arms.pop('0')
    arms = {k: v for k, v in arms.items() if v != default}
    log['arms'] = learned_log
    log['distinct_views'] = len(views)
    head = [[0, 1, 'c', 0x0c, 1], [1, 1, 'c', 0xd2, 1], [2, 2, 'c', 0, 1], [4, 1, 'w', 4, 1], [5, 3, 'c', 0, 1],
            [8, 2, 'w', 9, -1], [10, 2, 'w', 11, -1]]
    return head + [[12, BEHAVIOR_RULES * BEHAVIOR_OUT, 'runion', 12,
                    {'count': BEHAVIOR_RULES, 'wire': BEHAVIOR_WIRE, 'out': BEHAVIOR_OUT, 'sel': BEHAVIOR_SEL,
                     'views': views, 'arms': arms, 'default': default}]]


def behavior_inputs(probe):
    """Extra check inputs: random bodies whose every rule has a random single-bit type (each arm on
    many rules), and bodies mixing single bits, 0 and several-bit values."""
    import random
    import struct
    if probe.number != 177:
        return []
    out = []
    for seed in range(4):
        rng = random.Random('behavior:%d' % seed)
        body = bytearray(rng.randbytes(probe.size))
        for rule in range(BEHAVIOR_RULES):
            value = 1 << rng.randrange(32) if seed < 2 else rng.choice([0, 3, 0xFFFFFFFF, 1 << rng.randrange(32), rng.getrandbits(32)])
            struct.pack_into('!I', body, 12 + BEHAVIOR_WIRE * rule + BEHAVIOR_SEL, value)
        out.append(('rule_types%d' % seed, bytes(body)))
    return out


IVMS_VIEWS = {173: ivms_mask, 177: ivms_behavior}


def ivms_get(args, bench, row):
    number = int(row['sdk'])
    row = dict(row)
    row.pop('result', None)
    log = {}
    view = IVMS_VIEWS[number](bench, row, log)
    if view is None:
        return {'kind': 'get_view', 'base_row': row, 'log': log, 'verified': False}
    row.update(view=view, view_rules=[])
    result = base.get_view_refine(bench, row)
    result['log'] = dict(result.get('log') or {}, ivms=log)
    result['base_row'] = row
    return result


# -- SET_FACE_DETECT (3353) ------------------------------------------------------------------------
# Measured: SetDeviceConfig, dwCount 1, the 76-byte condition of GET_FACE_DETECT (3352) and its
# 892-byte structure with dwSize 892 sends 0x113206 (the condition's 80-byte tail, then the body);
# any other structure size or dwSize 0 is refused locally with 17. The bulk survey tried structures
# without dwSize ('no single request').
FACE_DETECT_SET, FACE_DETECT_ABI, FACE_DETECT_COND = 3353, 892, 76


device_set_validated = base.device_set_validated  # validated structure bytes of a device SET (shared)


def face_detect_set(args, bench, row):
    import struct
    bc = base.bc
    log = {}
    row = dict(row, path='device', count=1, cond_size=FACE_DETECT_COND, abi_size=FACE_DETECT_ABI, header_channel='none')
    cond_fixed = [[o, v.hex() if isinstance(v, bytes) else v] for o, v in base.bulk.condition_fixed(FACE_DETECT_COND)]
    row['fixed'] = cond_fixed + [[FACE_DETECT_COND, struct.pack('<I', FACE_DETECT_ABI).hex()]]
    row['body_size'] = 0
    for key in ('result', 'device_shape', 'device_scan', 'exact_scan', 'std_scan', 'first_structure'):
        row.pop(key, None)
    probe = base.SetProbe(bench, row)
    zero = probe.refix(probe.source(bytes(FACE_DETECT_ABI)))
    first = probe.put_source(zero)
    packets = probe.last_packets
    log['first'] = [base.packet_fields(p) for p in packets]
    if first is None:
        return {'kind': 'set_serialize', 'base_row': row, 'log': log, 'verified': False}
    fields = base.packet_fields(packets[0])
    row.update(wire=fields['command'], family=fields['family'], body_size=len(first))
    probe = base.SetProbe(bench, row)
    tables = device_set_validated(probe, zero)
    log['validated'] = {str(k): t.count('1') for k, t in tables.items()}
    row['validated'] = {str(k): t for k, t in tables.items()}
    row['fixed'] = row['fixed'] + [[k, '%02x' % zero[k]] for k in sorted(tables)]
    probe = base.SetProbe(bench, row)
    source_fixed = [(int(o), v) for o, v in row['fixed']]
    learned = bc.learn(probe.put_source, probe.source_size, source_fixed, 'face-detect-set', direction='set')
    log.update(learn=learned.get('result'), learner_unmapped=learned.get('unmapped'))
    if learned.get('result') != 'learned':
        return {'kind': 'set_serialize', 'base_row': row, 'log': log, 'verified': False}
    segments, rules = base.repair_set(probe, {'serialize': [list(s) for s in learned['segments']],
                                              'serialize_rules': learned.get('rules') or []}, log)
    checks, bad = base.set_compare(probe, segments, rules, base.set_inputs(probe, segments))
    probe.put_source(base.random_source(probe, base.CHECK_SEEDS[0]))
    request = {'input': 'random%d' % base.CHECK_SEEDS[0], 'packets': [base.packet_fields(p) for p in probe.last_packets]}
    unmapped = base.has_unmapped(segments)
    verified = not bad and not unmapped and all(c.get('SDK_accepted') for c in checks)
    result = {'kind': 'set_serialize', 'base_row': row, 'log': log, 'serialize': segments, 'serialize_rules': [list(r) for r in rules],
              'checks': checks, 'differing': len(bad), 'unmapped': unmapped, 'request': request, 'verified': verified}
    if verified:
        result['extra'] = base.set_extra_checks(args.sdk_dir, bench, row, segments, rules)
        result['verified'] = result['extra']['verified']
    return result


# -- Long-connection GETs with framed items (round 11 bis) ------------------------------------------
# Measured: GET_VCA_RULE_COLOR_CFG is refused locally (17) by every Get*Config form and runs only
# through NET_DVR_StartRemoteConfig (start command 0x1000f4, no start structure). The generic
# long-connection survey (tools/bulk_remote_capture.py, reused read-only) found no accepted item:
# the item is framed like the framed GETs (BE16 length - 4 at 0) and its content validated. The
# data callback reports the length 0xC00080 for a 128-byte structure that starts with dwSize 128
# (the low 16 bits are the structure size; the high bits are not explained and not used); the
# structure is read as those 128 bytes.
REMOTE_FRAMED = {410: {'wire': 0x1000f4, 'item': 124, 'struct': 128}}


def remote_framed(args, bench, row):
    import ctypes as C
    import random
    import struct
    import bulk_remote_capture as rc
    number = int(row['sdk']); info = REMOTE_FRAMED[number]
    size, struct_size = info['item'], info['struct']
    remote = rc.Remote(bench.sdk, bench.device, bench.uid, number, 0)
    remote.wire = info['wire']
    raw = set()

    @rc.CALLBACK
    def callback(kind, buffer, length, user):
        if kind == 2:
            raw.add(length)
        data = C.string_at(buffer, struct_size if kind == 2 else min(length, 64)) if buffer and length else b''
        remote.events.append((kind, data))
    remote.callback = callback
    log = {}
    handle, error, _events, packets = remote.call(None)
    row = dict(row, wire=info['wire'])
    row.pop('result', None)
    if len(packets) != 1:
        return {'kind': 'remote_view', 'base_row': row, 'log': dict(log, start=(handle, error)), 'verified': False}
    start = base.packet_fields(packets[0])
    row.update(family=start['family'], header_channel=start['channel_be16'], start_tail=start['tail'], in_size=0)
    status_row = {}
    status_ok = rc.statuses(remote, status_row)  # the generic survey's status semantics (read-only reuse)
    statuses = status_row['statuses']
    log['statuses'] = statuses
    frame = bytearray(size); struct.pack_into('!H', frame, 0, size - 4)
    frame = bytes(frame)

    def run(item):
        return remote.item(bytes(item))
    tables = _framed_tables(run, frame)
    fixed = [(k, frame[k:k + 1].hex()) for k in sorted(tables)]
    log['validated'] = {str(k): t.count('1') for k, t in tables.items()}
    learned = base.bc.learn(run, size, fixed, 'remote-framed:%d' % number, 'get')
    log.update(learn=learned.get('result'), learner_unmapped=learned.get('unmapped'))
    if learned.get('result') != 'learned' or learned.get('out_size') != struct_size:
        return {'kind': 'remote_view', 'base_row': row, 'log': log, 'verified': False}
    view, rules = learned['segments'], learned.get('rules') or []
    inputs = remote_inputs(number, size, fixed, {str(k): t for k, t in tables.items()})
    checks, bad = [], 0
    for label, item in inputs:
        actual = run(item)
        native = base.bulk.apply(view, item, struct_size, rules)
        equal = actual == native
        bad += not equal
        checks.append({'input': label, 'SDK_accepted': actual is not None, 'native_equal': equal,
                       'sdk_sha256': hashlib_sha256(actual) if actual is not None else None})
    # two blocks in one session, and two items in one block (not modelled: the native read refuses it)
    events = remote.call([rc.ACK, rc.item_block(inputs[0][1]), rc.item_block(inputs[1][1]), rc.END])[2]
    two_blocks = [d for k, d in events if k == 2] == [run(inputs[0][1]), run(inputs[1][1])]
    log['raw_lengths'] = sorted(raw)
    row.update(item_size=size, struct_size=struct_size, validated={str(k): t for k, t in tables.items()}, item_fixed=fixed,
               view=view, view_rules=rules, delivery='callback', multi_item_block=False, two_blocks=two_blocks)
    verified = not bad and not base.has_unmapped(view) and all(c['SDK_accepted'] for c in checks) and two_blocks and status_ok \
        and statuses['status13']['error'] == 23 and log['raw_lengths'] == [0xC00080]
    return {'kind': 'remote_view', 'base_row': row, 'log': log, 'checks': checks, 'differing': bad,
            'request': {'packets': [start]}, 'verified': verified}


# -- Face-library long-connection GETs: GET_FACE (2566), GET_FACE_AND_TEMPLATE (2523) -------------
# Measured. The generic survey (tools/bulk_remote_capture.py, reused read-only) stopped on its own
# limits and on its index-pattern items, not on the SDK:
# - start: GET_FACE refuses random start structures (17) because the LE32 at 40 must be 0..511; it
#   sets one bit, number max(v, 1) - 1, of a 64-byte bitmap at request tail 36..99. The start map is
#   learned with that word held at 0; the bitmap is added by the codec.
# - item: a 228-byte head, then the buffers from byte 232. Byte 0 must be nonzero (bytes 1..3 are
#   ignored), the 32 bytes at 4 are copied, BE32 lengths announce the buffers (GET_FACE: picture at
#   36, up to 204,800; FACE_AND_TEMPLATE: picture at 36, up to 204,800, and template at 40, up to
#   4,096, the template first on the wire); the other head bytes are ignored. The SDK needs at least
#   228 + the lengths bytes, so with 228..231 + lengths it reads past the item (refused natively).
# - structure: 204,976 / 209,080 bytes (over the survey's 64 KiB limit), LE32 176 / 184 at 0, the
#   copied bytes, each length as LE32 and an 8-byte pointer to a copy of the buffer (NULL for 0),
#   zeros after. Found by setting one head byte at a time, then lengths and buffers at their edges.
RECORD_SPECS = {
    2566: {'in_size': 168, 'start_fixed': [(k, '00') for k in range(40, 44)],
           'start_bitmap': {'source': 40, 'tail': 36, 'size': 64, 'max': 511},
           'record': {'struct_size': 204976, 'size_word': 176, 'copy': (4, 32), 'nonzero_at': 0, 'data_at': 232,
                      'buffers': [{'len_at': 36, 'len_out': 36, 'ptr_out': 40, 'max': 204800}]}},
    2523: {'in_size': 168, 'start_fixed': [], 'start_bitmap': None,
           'record': {'struct_size': 209080, 'size_word': 184, 'copy': (4, 32), 'nonzero_at': 0, 'data_at': 232,
                      'buffers': [{'len_at': 40, 'len_out': 48, 'ptr_out': 56, 'max': 4096},
                                  {'len_at': 36, 'len_out': 36, 'ptr_out': 40, 'max': 204800}]}},
}
RECORD_HEAD = 228
# SET_FACE_AND_TEMPLATE (2524), measured: after the start request (0x1120b6, 168-byte start
# structure) and the ACK, NET_DVR_SendRemoteConfig accepts only data type 3 and exactly the 184-byte
# structure: dwSize must be 184 (other values: 17); a dwBufSize below 184 returns TRUE and sends
# nothing, a larger one sends the same packet. It sends one packet: BE32
# total, BE32 1, then an item in the GET item form: BE16 232, the 32 bytes at 4, the template length
# (structure LE32 at 48) as BE32 at 40 and the picture length (LE32 at 36) as BE32 at 36, then the
# template and the picture, read through the pointers at 56 and 40 (lengths over 4,096 / 204,800:
# 17; a NULL pointer with a length sends zeros). Structure bytes 64..183 are ignored. The camera
# answers with status items: BE16 >= 168 at 0 (validated), the 33 bytes at 4 copied into a 168-byte
# structure starting with dwSize 168 (data callback), then the 1000 end block (status 1000).
RECORD_SPECS[2524] = {
    'in_size': 168, 'start_fixed': [], 'start_bitmap': None,
    'send': {'size': 184, 'head': 232, 'copy': (4, 32),
             'buffers': [{'len_in': 48, 'ptr_in': 56, 'len_at': 40, 'max': 4096},
                         {'len_in': 36, 'ptr_in': 40, 'len_at': 36, 'max': 204800}]},
    'status': {'item': 168, 'frame_min': 168, 'struct_size': 168},
}


def send_inputs(number):
    """Check inputs of a face-library SET (rebuilt by the tests): (label, structure, buffers)."""
    import random
    import struct
    send = RECORD_SPECS[number]['send']

    def one(rng, lengths, fill=None):
        structure = bytearray(rng.randbytes(send['size']) if fill is None else bytes([fill]) * send['size'])
        struct.pack_into('<I', structure, 0, send['size'])
        buffers = {}
        for buffer, n in zip(send['buffers'], lengths):
            struct.pack_into('<I', structure, buffer['len_in'], n)
            structure[buffer['ptr_in']:buffer['ptr_in'] + 8] = bytes(8)
            buffers[buffer['ptr_in']] = rng.randbytes(n)
        return bytes(structure), buffers
    out = []
    for seed in base.CHECK_SEEDS:
        rng = random.Random('recordset:%d:%d' % (number, seed))
        out.append(('seed%d' % seed,) + one(rng, [rng.randrange(600) for _ in send['buffers']]))
    rng = random.Random('recordset:%d:edges' % number)
    out.append(('zero_lengths',) + one(rng, [0] * len(send['buffers'])))
    out.append(('ones',) + one(rng, [2] * len(send['buffers']), fill=0xFF))
    out.append(('max_lengths',) + one(rng, [b['max'] for b in send['buffers']]))
    return out


def status_inputs(number):
    """Status items of a face-library SET (rebuilt by the tests)."""
    import random
    import struct
    status = RECORD_SPECS[number]['status']
    out = []
    for seed in base.CHECK_SEEDS:
        rng = random.Random('recordstatus:%d:%d' % (number, seed))
        item = bytearray(rng.randbytes(status['item'] + rng.randrange(16)))
        struct.pack_into('!H', item, 0, rng.randrange(status['frame_min'], 0x10000))
        out.append(('seed%d' % seed, bytes(item)))
    item = bytearray(b'\xff' * status['item'])
    out.append(('ones', bytes(item)))
    item = bytearray(status['item']); struct.pack_into('!H', item, 0, status['frame_min'])
    out.append(('frame_min', bytes(item)))
    return out


def face_record_set(args, bench, row):
    import ctypes as C
    import random
    import struct
    import time
    import bulk_remote_capture as rc
    from localcamhub_app.cameras.hikvision import camera_native_fn_vca_getset as vca
    number = int(row['sdk']); info = RECORD_SPECS[number]; send_spec = info['send']; status_spec = info['status']
    log = {}
    remote, out_row, spec, start_ok, _run_start = record_start(bench, row, info, log)
    if remote is None:
        return {'kind': 'remote_records', 'base_row': out_row, 'log': log, 'verified': False}
    spec['send'] = {k: ([dict(b) for b in v] if k == 'buffers' else list(v) if isinstance(v, tuple) else v) for k, v in send_spec.items()}
    sdk, device, uid = bench.sdk, bench.device, bench.uid
    send = sdk.fn('NET_DVR_SendRemoteConfig', [base.oracle.I32, base.oracle.U32, C.c_void_p, base.oracle.U32], base.oracle.I32)
    start_bytes = struct.pack('<I', info['in_size']) + bytes(info['in_size'] - 4)

    def sdk_send(structure, buffers, size=None, dtype=3, reply=b''):
        """(SDK accepted, data packets the peer received, callback events) for one SendRemoteConfig."""
        keep = []
        data = bytearray(structure)
        for buffer in send_spec['buffers']:
            payload = buffers.get(buffer['ptr_in'], b'')
            holder = C.create_string_buffer(payload, max(1, len(payload))); keep.append(holder)
            struct.pack_into('<Q', data, buffer['ptr_in'], C.addressof(holder) if payload else 0)
        device.handlers.clear(); device.take(); remote.events.clear()
        device.handlers[remote.wire] = lambda p, d: [rc.ACK]
        old_default, device.default = device.default, reply
        try:
            sbuf = C.create_string_buffer(start_bytes, info['in_size'])
            handle = remote.start(uid, number, sbuf, info['in_size'], remote.callback, None)
            if handle < 0:
                return None, [], []
            time.sleep(.1)
            buf = C.create_string_buffer(bytes(data), max(4, len(data)))
            ok = send(handle, dtype, buf, len(data) if size is None else size)
            time.sleep(.4)
            remote.stop(handle)
        finally:
            device.default = old_default
        with device.lock:
            sent = [bytes(p) for _, n, p in device.requests if n != remote.wire and n not in rc.cap.OTHER]
        return bool(ok), sent, list(remote.events)
    send_checks, send_bad = [], 0
    for label, structure, buffers in send_inputs(number):
        ok, sent, _events = sdk_send(structure, buffers)
        native = vca.record_packet(spec, structure, buffers)
        equal = ok and len(sent) == 1 and sent[0] == native
        send_bad += not equal
        send_checks.append({'input': label, 'SDK_accepted': bool(ok and sent), 'native_equal': equal,
                            'sdk_sha256': hashlib_sha256(sent[0]) if ok and len(sent) == 1 else None})
    log['send_checks'] = send_checks
    # edges: lengths over the maximum (17), other buffer sizes, other data types, dwSize 0
    edges = []
    rng = random.Random('recordset:%d:refused' % number)
    label, structure, buffers = send_inputs(number)[0]
    for k, buffer in enumerate(send_spec['buffers']):
        over = bytearray(structure); struct.pack_into('<I', over, buffer['len_in'], buffer['max'] + 1)
        big = dict(buffers); big[buffer['ptr_in']] = rng.randbytes(buffer['max'] + 1)
        ok, sent, _e = sdk_send(bytes(over), big)
        try:
            vca.record_packet(spec, bytes(over), big); native_ok = True
        except ValueError:
            native_ok = False
        edges.append({'input': 'over_max_%d' % buffer['len_in'], 'sdk_sent': bool(ok and sent), 'native_accepted': native_ok})
    # dwBufSize below the structure: TRUE and nothing sent; above it: the same packet (the SDK checks
    # dwSize, not dwBufSize); the native call takes the structure bytes, so neither is a native input
    ok, sent, _e = sdk_send(structure + bytes(4), buffers, size=send_spec['size'] - 4)
    edges.append({'input': 'size_%d' % (send_spec['size'] - 4), 'sdk_sent': bool(ok and sent), 'native_accepted': False})
    ok, sent, _e = sdk_send(structure + bytes(4), buffers, size=send_spec['size'] + 4)
    log['larger_buffer_same_packet'] = bool(ok) and sent == [vca.record_packet(spec, structure, buffers)]
    for dtype in (2, 4):
        ok, sent, _e = sdk_send(structure, buffers, dtype=dtype)
        edges.append({'input': 'type_%d' % dtype, 'sdk_sent': bool(ok and sent), 'native_accepted': False})
    for word in (0, send_spec['size'] + 4):
        other = bytearray(structure); struct.pack_into('<I', other, 0, word)
        ok, sent, _e = sdk_send(bytes(other), buffers)
        try:
            vca.record_packet(spec, bytes(other), buffers); native_ok = True
        except ValueError:
            native_ok = False
        edges.append({'input': 'dwsize_%d' % word, 'sdk_sent': bool(ok and sent), 'native_accepted': native_ok})
    log['send_edges'] = edges
    # status items: validated bytes, learned view, checks
    body = bytearray(status_spec['item']); struct.pack_into('!H', body, 0, status_spec['frame_min']); body = bytes(body)

    def run_status(item):
        return remote.item(bytes(item))
    tables = _framed_tables(run_status, body)
    log['status_validated'] = {str(k): t for k, t in tables.items()}
    fixed = [(k, body[k:k + 1].hex()) for k in sorted(tables)]
    learned = base.bc.learn(run_status, status_spec['item'], fixed, 'recordstatus:%d' % number, 'get')
    log['status_learn'] = learned.get('result')
    if learned.get('result') != 'learned' or learned.get('out_size') != status_spec['struct_size']:
        return {'kind': 'remote_records', 'base_row': out_row, 'log': log, 'verified': False}
    spec['status'] = dict(status_spec, view=[list(s) for s in learned['segments']], view_rules=[list(r) for r in learned.get('rules') or []])
    status_checks, status_bad = [], 0
    for label, item in status_inputs(number):
        actual = run_status(item)
        try:
            native = vca.status_view(spec, item)
        except vca.BulkConfigError:
            native = None
        equal = actual is not None and actual == native
        status_bad += not equal
        status_checks.append({'input': label, 'SDK_accepted': actual is not None, 'native_equal': equal,
                              'sdk_sha256': hashlib_sha256(actual) if actual is not None else None})
    below = bytearray(status_spec['item']); struct.pack_into('!H', below, 0, status_spec['frame_min'] - 1)
    try:
        vca.status_view(spec, bytes(below)); native_below = True
    except vca.BulkConfigError:
        native_below = False
    log['frame_below'] = {'sdk_accepted': run_status(bytes(below)) is not None, 'native_accepted': native_below}
    # the whole SET: start, ACK, data, then the camera's status item and end block
    item = status_inputs(number)[0][1]
    ok, sent, events = sdk_send(structure, buffers, reply=[rc.item_block(item), rc.END])
    log['flow'] = {'sent': bool(ok and len(sent) == 1), 'events': [[k, len(d)] for k, d in events]}
    flow_ok = ok and len(sent) == 1 and [k for k, _d in events] == [2, 0] and events[0][1] == vca.status_view(spec, item) and \
        events[1][1] == struct.pack('<I', rc.SUCCESS)
    status_row = {}
    status_ok = rc.statuses(remote, status_row)
    log['statuses'] = status_row['statuses']
    handle, _error, _events, packets = remote.call(None)
    start_packet = base.packet_fields(packets[0]) if len(packets) == 1 else None
    native_start = vca.start_packet(RemoteHeader(), spec)
    request_equal = start_packet is not None and native_start[32:].hex() == start_packet['tail'] and \
        struct.unpack_from('!I', native_start, 12)[0] == start_packet['command']
    log['request_equal'] = request_equal
    verified = (start_ok and not send_bad and not status_bad and request_equal and flow_ok and status_ok and log['larger_buffer_same_packet']
                and all(not e['sdk_sent'] and not e['native_accepted'] for e in edges)
                and not log['frame_below']['sdk_accepted'] and not log['frame_below']['native_accepted']
                and all(c['SDK_accepted'] for c in status_checks + send_checks))
    out_row.update({k: spec[k] for k in ('wire', 'family', 'header_channel', 'in_size')})
    return {'kind': 'remote_records', 'base_row': out_row, 'spec': spec, 'log': log, 'checks': status_checks + send_checks,
            'boundaries': [{'input': e['input'], 'sdk_accepted': e['sdk_sent'], 'native_accepted': e['native_accepted']} for e in edges],
            'differing': send_bad + status_bad, 'request': {'packets': [start_packet]}, 'verified': verified}


def record_item(record, lengths, rng, head_fill=None, extra=0):
    """A wire item: random (or ``head_fill``) head with byte ``nonzero_at`` nonzero, the lengths, random
    buffer bytes, ``extra`` random trailing bytes."""
    import struct
    head = bytearray(rng.randbytes(record['data_at']) if head_fill is None else bytes([head_fill]) * record['data_at'])
    head[record['nonzero_at']] = head[record['nonzero_at']] or 1
    for buffer, n in zip(record['buffers'], lengths):
        struct.pack_into('!I', head, buffer['len_at'], n)
    return bytes(head) + rng.randbytes(sum(lengths) + extra)


def record_inputs(number):
    """Check items of a face-library GET (rebuilt by the tests)."""
    import random
    record = RECORD_SPECS[number]['record']
    maxima = [b['max'] for b in record['buffers']]
    out = []
    for seed in base.CHECK_SEEDS:
        rng = random.Random('record:%d:%d' % (number, seed))
        out.append(('seed%d' % seed, record_item(record, [rng.randrange(600) for _ in maxima], rng, extra=rng.randrange(16))))
    rng = random.Random('record:%d:edges' % number)
    out.append(('zero_lengths', record_item(record, [0] * len(maxima), rng)))
    out.append(('ones_head', record_item(record, [3] * len(maxima), rng, head_fill=0xFF)))
    out.append(('max_lengths', record_item(record, maxima, rng)))
    out.append(('one_byte', record_item(record, [1] * len(maxima), rng, extra=1)))
    return out


def record_edges(number):
    """Edge items whose refusal is compared: byte nonzero_at at 0, each length one over its maximum,
    an item one byte shorter than the SDK's own minimum (228 + lengths)."""
    import random
    record = RECORD_SPECS[number]['record']
    rng = random.Random('record:%d:refused' % number)
    out = []
    item = bytearray(record_item(record, [5] * len(record['buffers']), rng)); item[record['nonzero_at']] = 0
    out.append(('zero_byte', bytes(item)))
    for k, buffer in enumerate(record['buffers']):
        lengths = [0] * len(record['buffers']); lengths[k] = buffer['max'] + 1
        out.append(('over_max_%d' % buffer['len_at'], record_item(record, lengths, rng)))
    lengths = [7] * len(record['buffers'])
    out.append(('short', record_item(record, lengths, rng)[:RECORD_HEAD + sum(lengths) - 1]))
    return out


def record_digest(view):
    """Digest of one record view: the structure, then the buffers in pointer-offset order."""
    import hashlib
    return hashlib.sha256(view['structure'] + b''.join(view['buffers'][k] for k in sorted(view['buffers']))).hexdigest()


class RemoteHeader:
    """Device stand-in for the start packet (32-byte header + tail, as the bench request)."""
    def command(self, number, tail=b''):
        import struct
        return struct.pack('!4I', 32 + len(tail), 0x63000000, 0, number) + bytes(16) + tail


def record_start(bench, row, info, log):
    """Start request of a face-library long connection: (remote, out_row, spec with the learned start
    map, start verdict, SDK start-tail function), or (None, out_row, ...) when it cannot be learned."""
    import struct
    import bulk_remote_capture as rc
    cap = rc.cap
    number = int(row['sdk'])
    remote = rc.Remote(bench.sdk, bench.device, bench.uid, number, info['in_size'])
    handle, error, _e, packets = remote.call(None)
    out_row = {k: v for k, v in row.items() if k not in ('result', 'device_scan', 'std_scan', 'exact_scan', 'other_api')}
    if len(packets) != 1:
        log['start'] = (handle, error)
        return None, out_row, None, False, None
    first = cap.fields(packets[0])
    remote.wire = first['command']
    size = info['in_size']
    fixed = [(0, struct.pack('<I', size).hex())] + list(info['start_fixed'])

    def run_start(data):
        _h, _e, _ev, sent = remote.call(None, data)
        if len(sent) != 1:
            return None
        item = cap.fields(sent[0])
        if (item['command'], item['family'], item['channel_be16']) != (first['command'], first['family'], first['channel_be16']):
            return None
        return sent[0][32:]
    learned = cap.learn(run_start, size, fixed, 'remotestart:%d' % number, 'set')
    log['start_learn'] = learned.get('result')
    if learned.get('result') != 'learned':
        return None, out_row, None, False, None
    inputs = [(label, base.bulk.synthetic_input(number, label, size, fixed)) for label in ('random1', 'random2', 'random3', 'ones', 'zero')]
    start_checks = cap.improve(run_start, learned, inputs, 'set', size, fixed, cap.check(run_start, learned, inputs))
    spec = {'name': row['name'], 'wire': first['command'], 'family': first['family'], 'header_channel': first['channel_be16'],
            'in_size': size, 'start_tail': None, 'start_serialize': [list(x) for x in learned['segments']],
            'start_tail_size': learned['out_size'], 'start_rules': [list(r) for r in learned.get('rules') or []]}
    if info['start_bitmap']:
        spec['start_bitmap'] = dict(info['start_bitmap'])
    log['start_checks'] = start_checks
    return remote, out_row, spec, cap.verdict(learned, start_checks), run_start


def face_records(args, bench, row):
    import ctypes as C
    import random
    import struct
    import bulk_remote_capture as rc
    from localcamhub_app.cameras.hikvision import camera_native_fn_vca_getset as vca
    number = int(row['sdk']); info = RECORD_SPECS[number]; record = info['record']
    log = {}
    remote, out_row, spec, start_ok, run_start = record_start(bench, row, info, log)
    if remote is None:
        return {'kind': 'remote_records', 'base_row': out_row, 'log': log, 'verified': False}
    size = info['in_size']
    spec.update({k: (list(v) if isinstance(v, tuple) else v) for k, v in record.items()})
    # the start bitmap: the SDK tail against the native start tail, values at the edges and random
    bitmap_checks = []
    if info['start_bitmap']:
        bitmap = info['start_bitmap']
        rng = random.Random('facestart:%d' % number)
        for value in [0, 1, 2, 3, 7, 8, 9, 255, 256, 257, 510, 511] + [rng.randrange(512) for _ in range(6)] + [512, 1023, 0xFFFFFFFF]:
            start = bytearray(base.bulk._fixed(rng.randbytes(size), [(0, struct.pack('<I', size).hex())]))
            struct.pack_into('<I', start, bitmap['source'], value)
            sdk_tail = run_start(bytes(start))
            try:
                native = vca.start_bitmap_tail(spec, bytes(start))
            except ValueError:
                native = None
            bitmap_checks.append({'value': value, 'sdk_sent': sdk_tail is not None,
                                  'native_equal': (sdk_tail is None and native is None) or (sdk_tail is not None and bytes(sdk_tail) == native)})
        log['start_bitmap_checks'] = bitmap_checks
    # items: the SDK structure with the pointer fields zeroed and the buffers read through them
    seen = []

    @rc.CALLBACK
    def callback(kind, buffer, length, user):
        data = C.string_at(buffer, length) if buffer and length else b''
        if kind == 2 and len(data) == record['struct_size']:
            structure = bytearray(data)
            buffers, pointers = {}, {}
            for b in record['buffers']:
                n = struct.unpack_from('<I', data, b['len_out'])[0]
                pointer = struct.unpack_from('<Q', data, b['ptr_out'])[0]
                pointers[b['ptr_out']] = pointer
                buffers[b['ptr_out']] = C.string_at(pointer, n) if pointer and n else b''
                structure[b['ptr_out']:b['ptr_out'] + 8] = bytes(8)
            seen.append({'structure': bytes(structure), 'buffers': buffers, 'pointers': pointers})
        remote.events.append((kind, data[:64]))
    default_callback = remote.callback
    remote.callback = callback

    def sdk_view(item):
        seen.clear()
        _h, _e, events, _p = remote.call([rc.ACK, rc.item_block(item), rc.END])
        status = [d for k, d in events if k == 0]
        if len(seen) != 1 or status != [struct.pack('<I', rc.SUCCESS)]:
            return None
        return seen[0]
    checks, bad, pointer_ok = [], 0, True
    for label, item in record_inputs(number):
        actual = sdk_view(item)
        try:
            native = vca.record_view(spec, item)
        except vca.BulkConfigError:
            native = None
        if actual is not None:
            pointer_ok &= all((actual['pointers'][b['ptr_out']] != 0) == (struct.unpack_from('!I', item, b['len_at'])[0] > 0)
                              for b in record['buffers'])
            actual = {'structure': actual['structure'], 'buffers': actual['buffers']}
        equal = actual is not None and native is not None and record_digest(actual) == record_digest(native)
        bad += not equal
        checks.append({'input': label, 'SDK_accepted': actual is not None, 'native_equal': equal,
                       'sdk_sha256': record_digest(actual) if actual is not None else None})
    boundaries = []
    for label, item in record_edges(number):
        actual = sdk_view(item)
        try:
            vca.record_view(spec, item)
            native_ok = True
        except vca.BulkConfigError:
            native_ok = False
        boundaries.append({'input': label, 'sdk_accepted': actual is not None, 'native_accepted': native_ok})
    # the SDK's own minimum is 4 bytes below the native one: it reads past the item (documented)
    lengths = [9] * len(record['buffers'])
    over_read = sdk_view(record_item(record, lengths, random.Random('record:%d:over' % number))[:RECORD_HEAD + sum(lengths)])
    log['sdk_reads_past_item'] = over_read is not None
    # two blocks in one session, delivered in order
    first_item, second_item = record_inputs(number)[0][1], record_inputs(number)[1][1]
    seen.clear()
    remote.call([rc.ACK, rc.item_block(first_item), rc.item_block(second_item), rc.END])
    two = [{'structure': v['structure'], 'buffers': v['buffers']} for v in seen]
    log['two_blocks'] = [record_digest(v) for v in two] == [record_digest(vca.record_view(spec, first_item)),
                                                            record_digest(vca.record_view(spec, second_item))]
    remote.callback = default_callback
    status_row = {}
    status_ok = rc.statuses(remote, status_row)
    log['statuses'] = status_row['statuses']
    log['pointers_follow_lengths'] = pointer_ok
    handle, _error, _events, packets = remote.call(None)
    start_packet = base.packet_fields(packets[0]) if len(packets) == 1 else None
    native_packet = vca.start_packet(RemoteHeader(), spec)
    request_equal = start_packet is not None and native_packet[32:].hex() == start_packet['tail'] and \
        struct.unpack_from('!I', native_packet, 12)[0] == start_packet['command']
    log['request_equal'] = request_equal
    bitmap_ok = all(c['native_equal'] for c in bitmap_checks) and \
        all(c['sdk_sent'] == (c['value'] <= info['start_bitmap']['max']) for c in bitmap_checks)
    verified = (start_ok and not bad and all(c['SDK_accepted'] for c in checks) and pointer_ok and request_equal and bitmap_ok
                and all(not b['sdk_accepted'] and not b['native_accepted'] for b in boundaries)
                and log['two_blocks'] and status_ok and log['statuses']['status13']['error'] == 23 and log['sdk_reads_past_item'])
    out_row.update({k: spec[k] for k in ('wire', 'family', 'header_channel', 'in_size')})
    return {'kind': 'remote_records', 'base_row': out_row, 'spec': spec, 'log': log, 'checks': checks, 'differing': bad,
            'boundaries': boundaries, 'request': {'packets': [start_packet]}, 'verified': verified}


# -- GET_HEATMAP_RESULT (5083) ----------------------------------------------------------------------
# Measured (round 11 ter): the SDK delivers this identifier through GetNextRemoteConfig only with an
# output buffer of at most 168 bytes (the structure size), the lever that also opened VQD; larger
# buffers get nothing, which is why every earlier attempt saw no structure. Start command 0x113429,
# 152-byte start structure, 1001 data blocks (BE32 count, one item), 1000 end block (26: 1003).
# - Item: a 156-byte head, then the picture (BE32 length at 20) and the array (BE16 lines at 36 x
#   BE16 columns at 38 bytes); one byte short of head + picture + array is refused. The first four
#   head bytes: accepted when one of bytes 0, 1, 3 has a value its own table accepts (measured with the
#   others zero: bytes 0 and 3 any nonzero value, byte 1 from 156, byte 2 never), checked on pairs.
# - Structure (168 bytes, dwSize 168): the head fields (two NET_DVR_TIME_EX, three BE32 as LE32, the
#   byte at 40 at 56), the picture length as LE32 at 20 with a pointer at 24, lines / columns as
#   LE16 at 44 / 46 with a pointer at 48; the pointers address an SDK copy of the picture then the
#   array (compared by reading through them, as for the face library).
# - Head byte 40 changes what GetNext streams after the structure (0: picture and array, 0xC0: the
#   structure only, 1: nothing with some heads); only 0 is measured end to end, so the codec holds it.
# - Pictures up to 262,144 bytes and arrays up to 512 x 512 were accepted (larger not measured:
#   refused natively).
HEATMAP_GET, HEATMAP_HEAD, HEATMAP_STRUCT, HEATMAP_MAX = 5083, 156, 168, 262144
HEATMAP_BUFFERS = [{'len': ['be32', 20], 'ptr_out': 24, 'max': HEATMAP_MAX},
                   {'len': ['dims', 36, 38], 'ptr_out': 48, 'max': HEATMAP_MAX}]
HEATMAP_HELD = {40: 0}


def heatmap_item(head, picture, lines, columns, array, extra=b''):
    import struct
    item = bytearray(head)
    struct.pack_into('!I', item, 20, len(picture))
    struct.pack_into('!HH', item, 36, lines, columns)
    for offset, value in HEATMAP_HELD.items():
        item[offset] = value
    if not (item[0] or item[3] or item[1] >= 156):  # the measured first-word rule (verified in the capture)
        item[3] = 1
    return bytes(item) + picture + array + extra


def heatmap_inputs(number):
    """Check items of GET_HEATMAP_RESULT (rebuilt by the tests): random heads, pictures and arrays of
    random sizes, both empty, a larger pair, an all-0xFF head, heads with only byte 0 / byte 3 set."""
    import random
    out = []
    for seed in base.CHECK_SEEDS:
        rng = random.Random('heatmap:%d:%d' % (number, seed))
        lines, columns = rng.randrange(24), rng.randrange(24)
        out.append(('seed%d' % seed, heatmap_item(rng.randbytes(HEATMAP_HEAD), rng.randbytes(rng.randrange(600)), lines, columns,
                                                  rng.randbytes(lines * columns), rng.randbytes(rng.randrange(8)))))
    rng = random.Random('heatmap:%d:edges' % number)
    out.append(('empty', heatmap_item(rng.randbytes(HEATMAP_HEAD), b'', 0, 0, b'')))
    out.append(('larger', heatmap_item(rng.randbytes(HEATMAP_HEAD), rng.randbytes(4096), 64, 64, rng.randbytes(4096))))
    out.append(('ones', heatmap_item(b'\xff' * HEATMAP_HEAD, rng.randbytes(3), 2, 5, rng.randbytes(10))))
    for k, value in ((0, 0x80), (3, 0x01), (1, 156)):
        head = bytearray(HEATMAP_HEAD); head[k] = value
        out.append(('only_byte%d' % k, heatmap_item(bytes(head), rng.randbytes(7), 1, 3, rng.randbytes(3))))
    return out


def heatmap_edges(number):
    """Edge items both sides refuse: one byte short, byte 1 at 155 alone, byte 2 alone, bytes 1 and 2 low."""
    import struct
    first = heatmap_inputs(number)[0][1]
    pic = struct.unpack_from('!I', first, 20)[0]
    lines, columns = struct.unpack_from('!HH', first, 36)
    out = [('short', first[:HEATMAP_HEAD + pic + lines * columns - 1])]
    for label, word in (('byte1_155', bytes([0, 155, 0, 0])), ('byte2_ff', bytes([0, 0, 0xFF, 0])), ('bytes12_low', bytes([0, 1, 0xFF, 0]))):
        one = bytearray(first); one[0:4] = word
        out.append((label, bytes(one)))
    return out


def record_check_inputs(number, spec):
    """The check items of any RECORDS row (rebuilt by the tests)."""
    return heatmap_inputs(number) if number == HEATMAP_GET else record_inputs(number)


def record_check_edges(number, spec):
    return heatmap_edges(number) if number == HEATMAP_GET else record_edges(number)


def heatmap_get(args, bench, row):
    import ctypes as C
    import struct
    import time
    import bulk_remote_capture as rc
    from localcamhub_app.cameras.hikvision import camera_native_fn_vca_getset as vca
    number = int(row['sdk'])
    info = {'in_size': 152, 'start_fixed': [], 'start_bitmap': None}
    log = {}
    remote, out_row, spec, start_ok, _run_start = record_start(bench, row, info, log)
    if remote is None:
        return {'kind': 'remote_records', 'base_row': out_row, 'log': log, 'verified': False}
    device, uid = bench.device, bench.uid
    start_bytes = struct.pack('<I', info['in_size']) + bytes(info['in_size'] - 4)

    def session(blocks, end=rc.END, limit=2.0):
        """GetNext codes and the views read at each 1000 (structure with pointer fields at 0, the
        buffers read through the pointers before the next call)."""
        device.handlers.clear(); device.take()
        device.handlers[remote.wire] = lambda p, d: [rc.ACK] + blocks + [0.05, end]
        sbuf = C.create_string_buffer(start_bytes, info['in_size'])
        handle = remote.start(uid, number, sbuf, info['in_size'], rc.CALLBACK(), None)
        if handle < 0:
            return None, []
        out = C.create_string_buffer(HEATMAP_STRUCT)
        codes, views, deadline = [], [], time.monotonic() + limit
        while time.monotonic() < deadline:
            code = remote.next(handle, out, HEATMAP_STRUCT)
            if code == 1001:
                time.sleep(.003); continue
            codes.append(code)
            if code != 1000:
                break
            data = out.raw[:HEATMAP_STRUCT]
            # a structure starts with its dwSize (the streamed picture / array pieces follow it)
            if len(views) < len(blocks) and struct.unpack_from('<I', data)[0] == HEATMAP_STRUCT:
                structure, buffers = bytearray(data), {}
                pic = struct.unpack_from('<I', data, 20)[0]
                lines, columns = struct.unpack_from('<HH', data, 44)
                for buffer, n in zip(HEATMAP_BUFFERS, (pic, lines * columns)):
                    pointer = struct.unpack_from('<Q', data, buffer['ptr_out'])[0]
                    buffers[buffer['ptr_out']] = C.string_at(pointer, n) if pointer and n else b''
                    structure[buffer['ptr_out']:buffer['ptr_out'] + 8] = bytes(8)
                views.append({'structure': bytes(structure), 'buffers': buffers})
        remote.stop(handle)
        device.take()
        return codes, views

    def sdk_view(item, limit=2.0):
        codes, views = session([rc.item_block(item)], limit=limit)
        return views[0] if codes and codes[-1] == 1002 and len(views) == 1 else None

    def run_head(head):
        view = sdk_view(bytes(head), limit=0.8)
        return view['structure'] if view else None
    body = bytearray(HEATMAP_HEAD); body[3] = 1; body = bytes(body)
    fixed = [(k, body[k:k + 1].hex()) for k in range(4)] + [(k, '%02x' % v) for k, v in HEATMAP_HELD.items()]
    learn_fixed = fixed + [(k, '00') for k in list(range(20, 24)) + list(range(36, 40))]
    learned = base.bc.learn(run_head, HEATMAP_HEAD, learn_fixed, 'heatmap:%d' % number, 'get')
    log.update(learn=learned.get('result'), learner_unmapped=learned.get('unmapped'))
    if learned.get('result') != 'learned' or learned.get('out_size') != HEATMAP_STRUCT:
        return {'kind': 'remote_records', 'base_row': out_row, 'log': log, 'verified': False}
    view = [list(s) for s in learned['segments'] if not any(s[0] <= k < s[0] + s[1] for k in (20, 21, 22, 23, 44, 45, 46, 47))]
    for start, end in ((20, 24), (44, 48)):  # the constant pieces around the length fields kept
        for s in learned['segments']:
            if s[2] == 'c' and s[0] < end and start < s[0] + s[1]:
                for lo, hi in ((s[0], start), (end, s[0] + s[1])):
                    if lo < hi:
                        view.append([lo, hi - lo, 'c', s[3], s[4]])
    view += [[20, 4, 'w', 23, -1], [44, 2, 'w', 37, -1], [46, 2, 'w', 39, -1]]
    # the first word, one byte at a time with the others zero
    tables = {}
    for k in range(4):
        tables[k] = ''.join('1' if run_head(bytes(k) + bytes([v]) + bytes(HEATMAP_HEAD - k - 1)) is not None else '0' for v in range(256))
    log['first_word_tables'] = {str(k): t.count('1') for k, t in tables.items()}
    spec.update(struct_size=HEATMAP_STRUCT, data_at=HEATMAP_HEAD, validated={}, any_of={str(k): t for k, t in tables.items() if '1' in t},
                held={str(k): v for k, v in HEATMAP_HELD.items()}, view=sorted(view), view_rules=[list(r) for r in learned.get('rules') or []],
                buffers=[dict(b) for b in HEATMAP_BUFFERS], biometric=False)
    # the first word on combinations: the SDK against the per-byte tables
    heads = {}
    for value in (0, 1, 0x100, 0x10000, 0x1000000, 0x101, 0xFF00, 0x80000000, 0xFFFFFFFF, 0x00FFFF00, 0x00010100, 0x00FF0000,
                  0x0001FF00, 0x00FF0100, 0x009B0000, 0x009C0000, 0x009BFF00):
        item = bytearray(heatmap_inputs(number)[-1][1]); struct.pack_into('!I', item, 0, value)
        heads[hex(value)] = sdk_view(bytes(item), limit=1.0) is not None
    log['first_word'] = heads
    heads_ok = all(accepted == any(t[value.to_bytes(4, 'big')[int(k)]] == '1' for k, t in spec['any_of'].items())
                   for value, accepted in ((int(k, 16), v) for k, v in heads.items()))
    checks, bad = [], 0
    for label, item in heatmap_inputs(number):
        actual = sdk_view(item)
        try:
            native = vca.record_view(spec, item)
        except vca.BulkConfigError:
            native = None
        equal = actual is not None and native is not None and record_digest(actual) == record_digest(native)
        bad += not equal
        checks.append({'input': label, 'SDK_accepted': actual is not None, 'native_equal': equal,
                       'sdk_sha256': record_digest(actual) if actual is not None else None})
    edges = []
    for label, item in heatmap_edges(number):
        try:
            vca.record_view(spec, item); native_ok = True
        except vca.BulkConfigError:
            native_ok = False
        edges.append({'input': label, 'sdk_accepted': sdk_view(item, limit=1.0) is not None, 'native_accepted': native_ok})
    # two blocks: GetNext streams one continuous sequence, so the second structure is aligned only when
    # the first item has no picture or array
    first, second = dict(heatmap_inputs(number))['empty'], heatmap_inputs(number)[0][1]
    codes, views = session([rc.item_block(first), rc.item_block(second)])
    log['two_blocks_detail'] = {'codes': len(codes or []), 'views': len(views), 'last': (codes or [None])[-1]}
    log['two_blocks'] = bool(codes) and codes[-1] == 1002 and [record_digest(v) for v in views] == \
        [record_digest(vca.record_view(spec, first)), record_digest(vca.record_view(spec, second))]
    ends = {}
    for label, end in (('end1000', rc.END), ('end26', base.oracle.block(26))):
        codes, _v = session([rc.item_block(first)], end=end, limit=1.0)
        ends[label] = codes[-1:] if codes else codes
    log['ends'] = ends
    remote.callback = rc.Remote(bench.sdk, device, uid, number, info['in_size']).callback
    status_row = {}
    rc.statuses(remote, status_row)
    log['statuses'] = status_row['statuses']
    handle, _error, _events, packets = remote.call(None)
    start_packet = base.packet_fields(packets[0]) if len(packets) == 1 else None
    native_start = vca.start_packet(RemoteHeader(), spec)
    request_equal = start_packet is not None and native_start[32:].hex() == start_packet['tail']
    log['request_equal'] = request_equal
    verified = (start_ok and not bad and all(c['SDK_accepted'] for c in checks) and request_equal and log['two_blocks'] and heads_ok
                and all(not e['sdk_accepted'] and not e['native_accepted'] for e in edges) and ends['end1000'] == [1002]
                and log['statuses']['status13']['error'] == 23)
    out_row.update({k: spec[k] for k in ('wire', 'family', 'header_channel', 'in_size')})
    return {'kind': 'remote_records', 'base_row': out_row, 'spec': spec, 'log': log, 'checks': checks, 'differing': bad,
            'boundaries': edges, 'request': {'packets': [start_packet]}, 'verified': verified}


# -- GET_VQD_DIAGNOSE_INFO (6408) --------------------------------------------------------------------
# Measured (round 11 ter): a long connection (start command 0x116232, no start structure) whose data
# blocks have kind 27 and whose end block has kind 26 (empty or BE32 0: GetNext 1002). An item is 64
# bytes: BE16 64 then a zero byte (validated: the structure size), eight BE32 words from 4 as LE32,
# the byte at 36 copied, into a 64-byte structure (dwSize 64). The SDK delivers it through
# GetNextRemoteConfig only with an output buffer of at most 64 bytes (smaller buffers get it in
# pieces, larger ones get nothing: the earlier surveys used 4 KiB and 64 KiB, hence no reaction).
# Several items in one block (BE32 count, items back to back) are delivered in order.
VQD_GET, VQD_ITEM = 6408, 64


def vqd_get(args, bench, row):
    import random
    import struct
    import bulk_remote_capture as rc
    from localcamhub_app.cameras.hikvision import camera_native_bulk_remote as remote_codec
    oracle = base.oracle
    number = int(row['sdk'])
    remote = rc.Remote(bench.sdk, bench.device, bench.uid, number, 0)
    handle, error, _e, packets = remote.call(None)
    out_row = {k: v for k, v in row.items() if k not in ('result', 'device_scan', 'std_scan', 'exact_scan', 'other_api', 'statuses',
                                                          'getnext_statuses')}
    log = {}
    if len(packets) != 1:
        return {'kind': 'remote_view', 'base_row': out_row, 'log': dict(log, start=(handle, error)), 'verified': False}
    start = base.packet_fields(packets[0])
    remote.wire = start['command']

    def session(blocks, out=VQD_ITEM):
        _h, _e, codes, structs = remote.poll([rc.ACK] + blocks + [0.05, oracle.block(26)], out, limit=2.0)
        return codes, structs

    def run(item):
        codes, structs = session([oracle.block(27, struct.pack('!I', 1) + bytes(item))])
        return structs[0] if codes == [1000, 1002] else None
    body = bytearray(VQD_ITEM); struct.pack_into('!H', body, 0, VQD_ITEM); body = bytes(body)
    tables = _framed_tables(run, body)
    log['validated'] = {str(k): t.count('1') for k, t in tables.items()}
    fixed = [(k, body[k:k + 1].hex()) for k in sorted(tables)]
    learned = base.bc.learn(run, VQD_ITEM, fixed, 'vqd:%d' % number, 'get')
    log.update(learn=learned.get('result'), learner_unmapped=learned.get('unmapped'))
    if learned.get('result') != 'learned' or learned.get('out_size') != VQD_ITEM:
        return {'kind': 'remote_view', 'base_row': out_row, 'log': log, 'verified': False}
    spec = {'name': row['name'], 'wire': start['command'], 'family': start['family'], 'header_channel': start['channel_be16'],
            'in_size': 0, 'start_tail': start['tail'], 'start_serialize': None, 'start_tail_size': None, 'start_rules': [],
            'item_size': VQD_ITEM, 'struct_size': VQD_ITEM, 'validated': {k: t for k, t in tables.items()},
            'view': [list(s) for s in learned['segments']], 'view_rules': [list(r) for r in learned.get('rules') or []],
            'multi_item_block': True, 'delivery': 'getnext', 'max_count': None, 'item_stride': VQD_ITEM, 'max_body': None,
            'data_kind': 27, 'end_kind': 26, 'end_payloads': ['', '00000000']}
    inputs = remote_inputs(number, VQD_ITEM, fixed, {str(k): t for k, t in tables.items()})
    checks, bad = [], 0
    for label, item in inputs:
        actual = run(item)
        native = remote_codec.item_view(spec, item)
        equal = actual == native
        bad += not equal
        checks.append({'input': label, 'SDK_accepted': actual is not None, 'native_equal': equal,
                       'sdk_sha256': hashlib_sha256(actual) if actual is not None else None})
    # several items in one block: counts up to the SDK's limit
    many = [base.bulk._fixed(random.Random('vqdmany:%d' % k).randbytes(VQD_ITEM), fixed) for k in range(66)]
    singles = [run(x) for x in many]
    counts = {}
    for count in (2, 3, 64, 65):
        codes, structs = session([oracle.block(27, struct.pack('!I', count) + b''.join(many[:count]))])
        counts[str(count)] = codes == [1000] * count + [1002] and structs == singles[:count]
    log['counts'] = counts
    spec['max_count'] = 64 if counts['2'] and counts['3'] and counts['64'] and not counts['65'] else None
    # two blocks, the end block forms, other blocks
    codes, structs = session([oracle.block(27, struct.pack('!I', 1) + many[0]), oracle.block(27, struct.pack('!I', 1) + many[1])])
    log['two_blocks'] = codes == [1000, 1000, 1002] and structs == singles[:2]
    ends = {}
    for label, end in (('empty', oracle.block(26)), ('zero', oracle.block(26, bytes(4))), ('one', oracle.block(26, struct.pack('!I', 1))),
                       ('end1000', rc.END), ('failed1002', oracle.block(1002)), ('data1001', oracle.block(1001, struct.pack('!I', 1) + many[0]))):
        _h, _e, codes, _s = remote.poll([rc.ACK, end, 0.3], VQD_ITEM, limit=1.5)
        ends[label] = codes
    log['ends'] = ends
    handle13, error13, _c, _s = remote.poll([oracle.frame(1, 13)], VQD_ITEM, limit=1.0)
    log['status13'] = [handle13 >= 0, error13]
    verified = (not bad and not base.has_unmapped(spec['view']) and all(c['SDK_accepted'] for c in checks) and spec['max_count'] == 64
                and log['two_blocks'] and ends['empty'] == [1002] and ends['zero'] == [1002] and error13 == 23
                and all(ends[k] != [1002] for k in ('end1000', 'failed1002', 'data1001')))
    out_row.update({k: spec[k] for k in ('wire', 'family', 'header_channel', 'in_size')}, item_fixed=fixed,
                   validated={str(k): t for k, t in tables.items()}, view=spec['view'], view_rules=spec['view_rules'])
    evidence = ('long connection (NET_DVR_StartRemoteConfig, start command 0x%x, no start structure): start request equal to the SDK; '
                'data blocks of kind 27, end block of kind 26 (empty or BE32 0: GetNext 1002; the 1000 / 1002 / 1001 blocks do not end '
                'it: %s); %d-byte item (BE16 %d then a zero byte, validated) -> %d-byte structure equal to the SDK on %d synthetic items; '
                'the SDK delivers it through GetNextRemoteConfig only with an output buffer of at most %d bytes; up to 64 items in one '
                'block (BE32 count, items back to back) delivered in order, 65 refused; two blocks in order; status 13 -> 23' % (
                    spec['wire'], ', '.join('%s %s' % (k, v) for k, v in ends.items() if k in ('end1000', 'failed1002', 'data1001')),
                    VQD_ITEM, VQD_ITEM, VQD_ITEM, len(checks), VQD_ITEM))
    return {'kind': 'remote_view', 'base_row': out_row, 'spec': spec, 'evidence': evidence, 'log': dict(log, statuses={'ends': ends}),
            'checks': checks, 'differing': bad, 'request': {'packets': [start]}, 'verified': verified}


def hashlib_sha256(data):
    import hashlib
    return hashlib.sha256(data).hexdigest()


def remote_inputs(number, size, fixed, validated):
    """Check items of a framed long-connection GET (rebuilt by the tests): random items, all-0xFF and
    the validated bytes at their other accepted values, the frame and validated bytes held."""
    out = [('seed%d' % seed, base.bulk._fixed(base.bulk.synthetic_body(number, seed, size, 'none'), fixed)) for seed in base.CHECK_SEEDS]
    out.append(('ones', base.bulk._fixed(b'\xff' * size, fixed)))
    out.append(('validated_other', base.bulk.validated_other(out[0][1], validated, fixed)))
    return out


# Per-identifier hooks (other identifiers than the maintenance ones: harmless when the
# maintenance tool is imported in the same process, as in the tests).
base.CUSTOM_REFINE[RULE42_SET] = rule42_set
base.CUSTOM_INPUTS[RULE42_SET] = rule42_inputs
for _number in FRAMED:
    base.CUSTOM_REFINE[_number] = framed_get
base.CUSTOM_INPUTS[DETION_GET] = detion_get_inputs
base.CUSTOM_REFINE[DETION_SET] = detion_set
for _number in REMOTE_FRAMED:
    base.CUSTOM_REFINE[_number] = remote_framed
base.CUSTOM_INPUTS[DETION_SET] = detion_inputs
base.CUSTOM_REFINE[FACE_DETECT_SET] = face_detect_set
for _number in IVMS_VIEWS:
    base.CUSTOM_REFINE[_number] = ivms_get
base.CUSTOM_INPUTS[177] = behavior_inputs
base.CUSTOM_REFINE[VQD_GET] = vqd_get
base.CUSTOM_REFINE[HEATMAP_GET] = heatmap_get
for _number in RECORD_SPECS:
    base.CUSTOM_REFINE[_number] = face_records if 'record' in RECORD_SPECS[_number] else face_record_set
for _number in AID_LAYOUT:
    base.CUSTOM_REFINE[_number] = aid_set
    base.CUSTOM_INPUTS[_number] = aid_inputs
# V41 only: with bit 3 of second login reply byte 64 set the SDK sends 0x115036 instead (another
# form, not measured: refused natively). Found by setting each byte of a zero login body to 0xFF
# (only byte 64 changes the command; byte 73 bit 6 makes the login fail), then each bit of it.
base.SET_FORM_GATES[AID_SET41] = [{'byte': 64, 'bit': 3, 'error': None, 'command': 0x115036}]
base.SET_FORM_VARIANTS[AID_SET41] = (('mul_64_clear', {64: 0}), ('mul_64_clear_86', {64: 0, 86: 0x80}))
base.CUSTOM_REFINE[CAL_GET] = calibration_get
base.CUSTOM_INPUTS[CAL_GET] = calibration_inputs
base.CUSTOM_REFINE[CAL_SET] = calibration_set
base.CUSTOM_INPUTS[CAL_SET] = calibration_set_inputs


def configure():
    """Point the shared pipeline at this block's targets and files (script runs only)."""
    base.TARGETS = TARGETS
    base.FIXTURE = ROOT / 'tests' / 'fixtures' / 'test_fn_vca_getset_sdk_fixtures.json'
    base.LAYOUTS = ROOT / 'localcamhub_app/cameras/hikvision/camera_native_fn_vca_getset_layouts.py'
    base.COVERAGE = ROOT / 'docs' / 'coverage' / 'fn_vca_getset.json'
    base.BLOCKERS = BLOCKERS
    base.REFINE_SCRIPT = str(Path(__file__).resolve())
    base.MODULE_NAME = 'camera_native_fn_vca_getset'
    base.GENERATOR = 'tools/fn_vca_getset_capture.py'


if __name__ == '__main__':
    if sys.argv[1:2] == ['rule42-sequence']:  # child of rule42_set: a fresh SDK process
        import json
        print('RESULT ' + json.dumps(rule42_sequence(sys.argv[2])), flush=True)
        raise SystemExit(0)
    configure()
    raise SystemExit(base.main())
