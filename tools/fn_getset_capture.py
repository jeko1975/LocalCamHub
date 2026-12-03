# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Owner-run original-SDK capture of the maintenance GET/SET identifiers left not_done.

NOT part of the runtime package and never imported by it. Loopback only: the SDK logs in
to the tools/sdk_oracle.py fake device on 127.0.0.1 (synthetic login) and every reply is
synthetic; no camera or other host is contacted. Black-box only: nothing of the DLL is read.

    python tools/fn_getset_capture.py capture --sdk-dir <SDK copy> --journal <dir outside the repo> [--only A,B] [--jobs N]
    python tools/fn_getset_capture.py generate --journal <same dir>

``capture`` first runs the bulk capture of tools/bulk_config_capture.py for each identifier
(its ``one`` child, reused read-only: request form, reply length, index-pattern view or
serialization), then, in a child process of its own, measures what that row could not
explain and checks the result against the SDK:

* GET views (``dvr`` and ``device`` paths): the cells where the learned view differs from
  the SDK on random bodies; for each, the wire bytes that change it (every wire byte flipped
  in turn); a cell with one source is a constant XOR of it when the XOR is the same on four
  random bodies (0 = plain copy), else a 256-entry table from a value sweep; runs of
  unexplained cells next to a string field are re-tried as one longer NUL-terminated field;
  the device-type name substitution of DEVICECFG_V50 is swept as a table;
* checks: eight random bodies, all-0xFF, and random bodies with a NUL written into every
  string field; the row is kept only when the native view (camera_native_fn_getset.apply)
  equals the SDK output on every one.

``generate`` writes camera_native_fn_getset_layouts.py, test_fn_getset_sdk_fixtures.json
(inputs are rebuilt from their labels; only SDK digests are stored) and
docs/coverage/fn_maintenance_getset.json.
"""
from __future__ import annotations
import argparse
import concurrent.futures
import hashlib
import json
import os
from pathlib import Path
import random
import struct
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]
for _path in (ROOT, ROOT / 'tools'):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))
import sdk_oracle as oracle  # noqa: E402
import bulk_config_capture as bc  # noqa: E402  (read-only reuse: bench calls, survey)
from localcamhub_app.cameras.hikvision import camera_native_bulk_config as bulk  # noqa: E402
from localcamhub_app.cameras.hikvision import camera_native_fn_getset as getset  # noqa: E402

FIXTURE = ROOT / 'tests' / 'fixtures' / 'test_fn_getset_sdk_fixtures.json'
LAYOUTS = ROOT / 'localcamhub_app/cameras/hikvision/camera_native_fn_getset_layouts.py'
COVERAGE = ROOT / 'docs' / 'coverage' / 'fn_maintenance_getset.json'
TARGETS = (
    'NET_DVR_SET_USERCFG', 'NET_DVR_GET_SECURITY_CFG', 'NET_DVR_SET_USERCFG_EX', 'NET_DVR_GET_USERCFG_V30', 'NET_DVR_SET_USERCFG_V30',
    'NET_DVR_GET_FUZZY_UPGRADE', 'NET_DVR_SET_EZVIZ_ACCESS_CFG', 'NET_DVR_GET_DEVICECFG_V50',
    'NET_DVR_GET_USERCFG_V51', 'NET_DVR_SET_USERCFG_V51', 'NET_DVR_GET_USERCFG_V52', 'NET_DVR_SET_USERCFG_V52',
    'NET_DVR_GET_SINGLE_SECURITY_QUESTION_CFG', 'NET_DVR_SET_SINGLE_SECURITY_QUESTION_CFG', 'NET_DVR_GET_CLOUDSTORAGE_CFG',
    'NET_DVR_GET_CERT', 'NET_DVR_GET_USERCFG_V40', 'NET_DVR_SET_USERCFG_V40', 'NET_DVR_GET_USER_RIGHT_CFG',
    'NET_DVR_SET_USER_RIGHT_CFG', 'NET_DVR_GET_USERCFG_V50', 'NET_DVR_SET_USERCFG_V50',
    'NET_DVR_GET_CLOUD_URL', 'NET_DVR_GET_IPADDR_FILTERCFG_V50', 'NET_DVR_SET_IPADDR_FILTERCFG_V50',
    'NET_DVR_GET_STREAM_DST_COMPRESSIONINFO', 'NET_DVR_GET_CURRENT_VALID_PORT', 'NET_DVR_SET_PRIVILEGE_PASSWORD',
    'NET_DVR_SET_OPERATION_TIME_CFG', 'NET_DVR_GET_DEV_LOGIN_RET_INFO')
CHECK_SEEDS = (11, 12, 13, 14, 15, 16, 17, 18)
# Hooks for tools reusing this pipeline with their own targets (tools/fn_vca_getset_capture.py):
# the script run as the refine child, per-identifier refine cases (number -> fn(args, bench,
# base_row) -> result dict) and per-identifier extra check inputs (number -> fn(probe) -> list).
REFINE_SCRIPT = __file__
MODULE_NAME = 'camera_native_fn_getset'  # 'module' of the coverage rows
GENERATOR = 'tools/fn_getset_capture.py'
CUSTOM_REFINE = {}
CUSTOM_INPUTS = {}
EXIT_LOGIN_UNAVAILABLE = 3  # capture: the original SDK refused the bench login (as bulk_config_capture)
EXIT_INCOMPLETE = 4  # generate: the journal does not cover every target (nothing written)
EXIT_ADOPTION = 5  # capture: an ADOPTED row is not verified by the bulk tool; generate: an adopted entry was lost
FLIP_SEED = 21
PAIR_SEEDS = (22, 23, 24, 25)


# ------------------------------------------------------------------ bench helpers

class GetShape:
    """What the check inputs of a GET depend on (no bench): rebuilt by the tests. ``body_fixed``:
    reply bytes the SDK validates, held at accepted values in every synthetic body (framed replies)."""
    def __init__(self, info):
        self.number, self.path = int(info['sdk']), info['path']
        self.size, self.header, self.abi = int(info['size']['wire_size']), info['size']['header'], int(info['size']['abi_size'])
        self.body_fixed = [(int(o), v) for o, v in info.get('body_fixed') or []]
        # 'bulk': a row verified by tools/bulk_config_capture.py and adopted here (ADOPTED): its
        # check bodies are that tool's (get_check_inputs), which the SDK digests were taken on.
        self.inputs = info.get('inputs')

    def fix(self, body):
        return bulk._fixed(bytes(body), self.body_fixed) if self.body_fixed else bytes(body)

    def body(self, seed):
        return self.fix(bulk.synthetic_body(self.number, seed, self.size, self.header))


class GetProbe(GetShape):
    """GET of one identifier with a scripted reply body (dvr or device path)."""
    def __init__(self, bench, row):
        super().__init__(row)
        self.bench, self.row = bench, row
        self.wire = int(row['wire'])
        self.channel = 0 if row.get('channel') == 'none' else 1
        if self.path == 'device':
            self.cond = bulk.default_condition(int(row['cond_size']), 1)
            self.out_size = int(row.get('out_size') or self.abi)

    def get(self, body):
        if self.path == 'dvr' and self.row.get('returned_unset'):
            # V40/V50 forms: TRUE without lpBytesReturned and the whole structure written (the
            # bulk capture measured the extent with two fills); one read into a reused buffer.
            import ctypes as C
            if getattr(self, '_buffer', None) is None:
                self._buffer = C.create_string_buffer(max(2 * self.abi, 1 << 20))
            self.bench.reply(self.wire, bytes(body))
            returned = oracle.U32(bc.UNSET)
            ok, _error = self.bench.guarded(lambda: self.bench.get(self.bench.uid, self.number, self.channel, self._buffer, self.bench.gout,
                                                                   C.byref(returned)))
            self.last_packets = self.bench.requests()
            return C.string_at(self._buffer, self.abi) if ok and returned.value == bc.UNSET else None
        if self.path == 'dvr':
            ok, _error, data, packets = self.bench.read(self.number, self.channel, bytes(body), self.wire)
            self.last_packets = packets
            return bytes(data[:self.abi]) if ok and len(data) >= self.abi else None
        ok, _error, data, _status, packets = self.bench.dread(self.number, int(self.row.get('count', 1)), self.cond, bytes(body), self.wire,
                                                              self.out_size, full=True)
        self.last_packets = packets
        return bytes(data[:self.abi]) if ok else None


def has_unmapped(segments):
    """True when any cell is still 'x' (unexplained), also inside switch cases."""
    for segment in segments:
        if segment[2] == 'x':
            return True
        if segment[2] == 'switch' and any(has_unmapped(case) for case in list(segment[4]['cases'].values()) + [segment[4]['default']]):
            return True
    return False


class LoginRefused(Exception):
    pass


def packet_fields(packet):
    """Compared request fields (header bytes 8:12 and 24:30 are bench-specific, not kept)."""
    size, family, _auth, command = struct.unpack_from('!4I', packet)
    return {'command': command, 'family': family, 'size': size, 'channel_be16': struct.unpack_from('!H', packet, 30)[0],
            'tail': bytes(packet[32:]).hex() if len(packet) <= 4096 else {'len': len(packet) - 32, 'sha256': hashlib.sha256(packet[32:]).hexdigest()}}


def native_view(segments, rules, body, size):
    return getset.apply(segments, body, size, rules)


def string_fields(segments):
    return [(s[0], s[1], s[3]) for s in segments if s[2] == 'z']


def nul_bodies(probe, segments):
    """Check inputs: a random body with a NUL written at a random position of every string field."""
    out = []
    fields = [(start, length, origin) for start, length, origin in string_fields(segments) if origin >= len(bulk.header_bytes(probe.header, probe.size))]
    for seed in (31, 32):
        body = bytearray(probe.body(seed)); rng = random.Random('nul:%d:%d' % (probe.number, seed))
        for _start, length, origin in fields:
            body[origin + rng.randrange(length)] = 0
        out.append(('nul%d' % seed, bytes(body)))
    return out


def check_inputs(probe, segments):
    if getattr(probe, 'inputs', None) == 'bulk':
        fixed = [(0, bulk.header_bytes(probe.header, probe.size).hex())] if probe.header != 'none' else []
        return bc.get_check_inputs(probe.number, probe.size, probe.header, fixed)
    inputs = [('seed%d' % seed, probe.body(seed)) for seed in CHECK_SEEDS]
    prefix = bulk.header_bytes(probe.header, probe.size)
    inputs.append(('ones', probe.fix(prefix + b'\xff' * (probe.size - len(prefix)))))
    spec = DTNAME.get(probe.number)
    if spec and any(s[2] == 'dtname' for s in segments):
        for value in (1, 7, 30, 33, 37, 200, 255):
            body = bytearray(probe.body(41)); body[spec['flag']] = 0; body[spec['select']] = value
            inputs.append(('dtname%d' % value, bytes(body)))
    if probe.number in CAMERA_LIKE:
        inputs.append(('camera_like', bytes.fromhex(CAMERA_LIKE[probe.number])))
    if probe.number in YEAR_FIELDS and any(s[2] == 'year100' for s in segments):
        for value in (0, 25, 99, 100, 300):
            body = bytearray(probe.body(42))
            for _start, origin in YEAR_FIELDS[probe.number]:
                struct.pack_into('!H', body, origin, value)
            inputs.append(('year%d' % value, bytes(body)))
    extra = CUSTOM_INPUTS[probe.number](probe) if probe.number in CUSTOM_INPUTS else []
    return inputs + nul_bodies(probe, segments) + user_list_bodies(probe) + extra


def compare(probe, segments, rules, inputs):
    rows, bad = [], set()
    for label, body in inputs:
        actual = probe.get(body)
        if actual is None:
            rows.append({'input': label, 'SDK_accepted': False}); continue
        native = native_view(segments, rules, body, probe.abi)
        diff = [i for i in range(probe.abi) if native[i] != actual[i]]
        bad.update(diff)
        rows.append({'input': label, 'SDK_accepted': True, 'sdk_sha256': hashlib.sha256(actual).hexdigest(), 'native_equal': not diff,
                     'differing': len(diff)})
    return rows, bad


# ------------------------------------------------------------------ GET repair

def flip_sources(probe, cells, base):
    """{cell: [wire offsets whose flip changes it]} (every wire byte after the size word)."""
    import numpy as np
    reference = np.frombuffer(probe.get(base), dtype=np.uint8)
    wanted = np.array(sorted(cells), dtype=np.int64)
    sources = {cell: [] for cell in cells}
    refused = []
    for offset in range(len(bulk.header_bytes(probe.header, probe.size)), probe.size):
        body = bytearray(base); body[offset] ^= 0xFF
        out = probe.get(body)
        if out is None:
            refused.append(offset); continue
        changed = wanted[np.frombuffer(out, dtype=np.uint8)[wanted] != reference[wanted]]
        for cell in changed.tolist():
            sources[cell].append(offset)
    return sources, refused


def xor_constant(pairs, cell, source):
    keys = {body[source] ^ out[cell] for body, out in pairs}
    return keys.pop() if len(keys) == 1 else None


def sweep_table(probe, base, source, cells):
    """{cell: 256-entry table} of cells fed by one wire byte (value sweep on ``base``)."""
    tables = {cell: bytearray(256) for cell in cells}
    for value in range(256):
        body = bytearray(base); body[source] = value
        out = probe.get(body)
        if out is None:
            return None
        for cell in cells:
            tables[cell][value] = out[cell]
    return {cell: bytes(table).hex() for cell, table in tables.items()}


def merge_xor(cells):
    """[(cell, source, key)] -> xor segments over runs of consecutive cells and sources."""
    segments = []
    for cell, source, key in sorted(cells):
        if segments:
            start, length, _kind, origin, keys = segments[-1]
            if start + length == cell and origin + length == source:
                segments[-1] = [start, length + 1, 'xor', origin, keys + '%02x' % key]; continue
        segments.append([cell, 1, 'xor', source, '%02x' % key])
    return segments


def without_cells(segments, cells):
    """Segments with the given cells removed (segments split around them)."""
    out = []
    for start, length, kind, origin, step in segments:
        if kind not in ('x', 'c', 'w', 'z') or not any(start <= cell < start + length for cell in cells):
            out.append([start, length, kind, origin, step]); continue
        run = None
        for index in range(length):
            cell = start + index
            if cell in cells:
                if run:
                    out.append(run); run = None
                continue
            src = origin + (index * step if kind == 'w' else index) if kind in ('w', 'z') else origin
            if run and kind in ('c', 'x'):
                run[1] += 1; continue
            if run and kind in ('w', 'z') and run[3] + run[1] * (step if kind == 'w' else 1) == src:
                run[1] += 1; continue
            if run:
                out.append(run)
            run = [cell, 1, kind, src if kind in ('w', 'z') else origin, step]
        if run:
            out.append(run)
    return out


def string_repair(probe, segments, rules, bad, inputs):
    """Re-try runs of unexplained cells right after a string/copy field and before a NUL
    constant as one NUL-terminated field covering both (kept only when it removes the
    differences on every input)."""
    changed = False
    for index, segment in enumerate(list(segments)):
        start, length, kind, origin, step = segment
        if kind not in ('z', 'w') or (kind == 'w' and step != 1):
            continue
        end = start + length
        run = 0
        while end + run in bad:
            run += 1
        if not run and not (kind == 'w' and any(start <= cell < end for cell in bad)):
            continue
        candidate = [s for s in segments if not (start <= s[0] < end + run)] + [[start, length + run, 'z', origin, 1]]
        candidate.sort(key=lambda s: s[0])
        _rows, still = compare(probe, candidate, rules, inputs)
        if not (still & set(range(start, end + run))):
            segments[:] = candidate; changed = True
    return changed


def repair_get(probe, row, log):
    segments = [list(s) for s in row['view']]; rules = [tuple(r) for r in row.get('view_rules') or ()]
    for round_ in range(4):
        inputs = check_inputs(probe, segments)
        _rows, bad = compare(probe, segments, rules, inputs)
        log.setdefault('differing_per_round', []).append(len(bad))
        if not bad:
            break
        if string_repair(probe, segments, rules, bad, inputs):
            continue
        before = len(bad)
        segments = repair_cells(probe, segments, rules, bad, inputs, log)
        _rows, bad = compare(probe, segments, rules, inputs)
        if len(bad) >= before:
            break
    return segments, rules


def repair_cells(probe, segments, rules, bad, inputs, log):
    base = probe.body(FLIP_SEED)
    sources, refused = flip_sources(probe, bad, base)
    log['flip_refused'] = len(refused)
    pairs = [(probe.body(seed), probe.get(probe.body(seed))) for seed in PAIR_SEEDS]
    pairs = [(body, out) for body, out in pairs if out is not None]
    xors, by_source, multi = [], {}, []
    for cell, found in sorted(sources.items()):
        if len(found) == 1:
            key = xor_constant(pairs, cell, found[0])
            if key is not None:
                xors.append((cell, found[0], key)); continue
            by_source.setdefault(found[0], []).append(cell)
        else:
            multi.append(cell)
    log.update(xor_cells=len(xors), table_cells=sum(len(v) for v in by_source.values()), multi_source_cells=len(multi))
    fixed = set(cell for cell, _s, _k in xors)
    tables = []
    for source, cells in sorted(by_source.items()):
        swept = sweep_table(probe, base, source, cells)
        if swept:
            for cell, table in swept.items():
                tables.append([cell, 1, 't', source, table]); fixed.add(cell)
    segments = without_cells(segments, fixed) + merge_xor(xors) + tables
    segments.sort(key=lambda s: (s[0], s[2] == 'dtname'))
    log['unresolved_multi_sample'] = multi[:40]
    return segments


# ------------------------------------------------------------------ SET repair

class SetShape:
    """What the check inputs of a SET depend on (no bench): rebuilt by the tests."""
    def __init__(self, info):
        self.number, self.path = int(info['sdk']), info['path']
        self.abi, self.body_size = int(info['abi_size']), int(info['body_size'])
        self.fixed = [(int(offset), value) for offset, value in info.get('fixed') or []]
        if self.path == 'device':
            self.cond = bulk.default_condition(int(info['cond_size']), 1)
            self.cond_fixed = [(o, v) for o, v in self.fixed if o < len(self.cond)]
            self.fixed = [(o - len(self.cond), v) for o, v in self.fixed if o >= len(self.cond)]


    def source(self, abi):
        return bytes(abi) if self.path == 'dvr' else self.cond + bytes(abi)

    def refix(self, source):
        if self.path == 'dvr':
            return bulk._fixed(source, self.fixed)
        cut = len(self.cond)
        return bulk._fixed(source[:cut], self.cond_fixed) + bulk._fixed(source[cut:], self.fixed)

    def struct(self, label):
        return bulk.synthetic_input(self.number, label, self.abi, self.fixed)

    @property
    def source_size(self):
        return self.abi + (len(self.cond) if self.path == 'device' else 0)

    def is_fixed(self, offset):
        """``offset`` in source space (condition + structure on the device path)."""
        if self.path == 'device':
            if offset < len(self.cond):
                return any(o <= offset < o + len(bytes.fromhex(v)) for o, v in self.cond_fixed)
            offset -= len(self.cond)
        return any(o <= offset < o + len(bytes.fromhex(v)) for o, v in self.fixed)


def set_inputs(probe, segments):
    """Source-space check inputs (condition + structure on the device path): random sources
    (random conditions too), all-0xFF and zero structures, NULs in every string field."""
    inputs = [('random%d' % s, random_source(probe, s)) for s in CHECK_SEEDS]
    inputs += [(label, probe.source(probe.struct(label))) for label in ('ones', 'zero')]
    for seed in (31, 32):
        data = bytearray(random_source(probe, seed)); rng = random.Random('setnul:%d:%d' % (probe.number, seed))
        for _start, length, origin in string_fields(segments):
            if not probe.is_fixed(origin):
                data[origin + rng.randrange(length)] = 0
        inputs.append(('nul%d' % seed, probe.refix(bytes(data))))
    return inputs + (CUSTOM_INPUTS[probe.number](probe) if probe.number in CUSTOM_INPUTS else [])


def set_compare(probe, segments, rules, inputs):
    rows, bad = [], set()
    for label, data in inputs:
        actual = probe.put_source(data)
        if actual is None:
            rows.append({'input': label, 'SDK_accepted': False}); continue
        native = getset.apply(segments, bytes(data), probe.body_size, rules)
        diff = [i for i in range(len(actual)) if i >= len(native) or native[i] != actual[i]] + list(range(len(actual), len(native)))
        bad.update(diff)
        rows.append({'input': label, 'SDK_accepted': True, 'sdk_sha256': hashlib.sha256(actual).hexdigest(), 'native_equal': not diff,
                     'differing': len(diff)})
    return rows, bad


class SetProbe(SetShape):
    """SET of one identifier: structure bytes -> the request tail the SDK sends (dvr or
    device path; for ``device`` the serialized source is condition + structure)."""
    def __init__(self, bench, row):
        super().__init__(row)
        self.bench, self.row = bench, row
        self.channel = 0 if row.get('channel') == 'none' else 1
        self.skip = 32 + (4 if row.get('channel') in ('tail_be32', 'header_and_tail_be32') else
                          len(bytes.fromhex(row['tail_template'])) if row.get('channel') == 'tail_at' else 0)

    def put(self, abi, cond=None):
        if self.path == 'dvr':
            _ok, _error, packets = self.bench.write(self.number, self.channel, bytes(abi))
            self.last_packets = packets
            return bytes(packets[0][self.skip:]) if len(packets) == 1 else None
        _ok, _error, _status, packets = self.bench.dwrite(self.number, int(self.row.get('count', 1)), cond or self.cond, bytes(abi))
        self.last_packets = packets
        return bytes(packets[0][32:]) if len(packets) == 1 else None

    def put_source(self, source):
        """SET with a whole serialized source (condition + structure on the device path)."""
        if self.path == 'dvr':
            return self.put(source)
        cut = len(self.cond)
        return self.put(source[cut:], bulk._fixed(bytes(source[:cut]), self.cond_fixed))

class CondProbe(SetShape):
    """Condition structure of a device-path GET -> the request tail (the SET machinery on the
    condition: source = condition, output = tail)."""
    def __init__(self, bench, row):
        self.number, self.path = int(row['sdk']), 'dvr'
        self.abi, self.body_size = int(row['cond_size']), int(row['tail_size'])
        self.fixed = [(int(o), v.hex() if isinstance(v, bytes) else v) for o, v in bulk.condition_fixed(self.abi)]
        self.bench, self.row = bench, row

    def struct(self, label):
        return bulk.synthetic_input(self.number, 'random' + label[6:] if label.startswith('random') else label, self.abi, self.fixed)

    def put(self, cond, _unused=None):
        _ok, _error, _out, _status, packets = self.bench.dread(self.number, int(self.row.get('count', 1)), bytes(cond), None, None)
        self.last_packets = packets
        return bytes(packets[0][32:]) if len(packets) == 1 else None

    def put_source(self, source):
        return self.put(bulk._fixed(bytes(source), self.fixed))


def random_source(probe, seed):
    """Random structure, and on the device path a random condition (fixed bytes kept)."""
    data = probe.source(probe.struct('random%d' % seed))
    if probe.path == 'device':
        cut = len(probe.cond)
        cond = bulk._fixed(random.Random('setcond:%d:%d' % (probe.number, seed)).randbytes(cut), probe.cond_fixed)
        data = cond + data[cut:]
    return data


def set_flip_sources(probe, cells, base):
    reference = probe.put_source(base)
    sources = {cell: [] for cell in cells}
    for offset in range(probe.source_size):
        if probe.is_fixed(offset):
            continue
        data = bytearray(base); data[offset] ^= 0xFF
        out = probe.put_source(bytes(data))
        if out is None:
            continue
        for cell in cells:
            if cell < len(out) and out[cell] != reference[cell]:
                sources[cell].append(offset)
    return sources


def set_impulse(probe, offset, value):
    zero = probe.source(probe.struct('zero'))
    data = bytearray(zero); data[offset] = value
    return probe.put_source(zero), probe.put_source(bytes(data))


def repair_set_cells(probe, segments, rules, bad, log):
    """Cells of the SET tail that differ: OR words first (every source byte set alone to 1 on
    the zero structure; a word whose impulses are single bits is ``word |= byte << k``), then
    for the other cells the source bytes found by flipping each byte of a random structure:
    one source -> constant XOR (same on four random structures) or a 256-entry table."""
    shift = 0
    xors, tables, fixed, by_source = [], [], set(), {}
    word_segments, word_cells = [], set()
    zero_tail = probe.put_source(probe.source(probe.struct('zero')))
    impulses = getattr(probe, 'impulses', None)
    if impulses is None:
        impulses = {}
        for offset in range(probe.source_size):
            if not probe.is_fixed(offset):
                _a, out = set_impulse(probe, offset, 1)
                if out is not None and out != zero_tail:
                    impulses[offset] = out
        probe.impulses = impulses
    word_pairs = [random_source(probe, s) for s in PAIR_SEEDS]
    word_pairs = [(data, probe.put_source(data)) for data in word_pairs]
    word_pairs = [(data, out) for data, out in word_pairs if out is not None]
    for start in sorted({cell - cell % 4 for cell in bad}):
        parts, other = [], False
        for offset, out in sorted(impulses.items()):
            if out[start:start + 4] == zero_tail[start:start + 4]:
                continue
            delta = int.from_bytes(out[start:start + 4], 'big') ^ int.from_bytes(zero_tail[start:start + 4], 'big')
            if delta & (delta - 1) == 0:
                parts.append([start, 4, 'orw', offset, delta.bit_length() - 1])
            else:
                other = True
        candidate = [[start, 4, 'wc', int.from_bytes(zero_tail[start:start + 4], 'big'), 1]] + parts
        if len(parts) > 1 and not other and all(getset.apply(candidate, data, len(out))[start:start + 4] == out[start:start + 4]
                                                for data, out in word_pairs):
            word_segments += candidate
            word_cells.update(range(start, start + 4))
            log.setdefault('orw_words', []).append([start, len(parts)])
    rest = set(bad) - word_cells
    base = random_source(probe, FLIP_SEED)
    sources = set_flip_sources(probe, rest, base) if rest else {}
    pairs = [random_source(probe, s) for s in PAIR_SEEDS]
    pairs = [(data, probe.put_source(data)) for data in pairs]
    pairs = [(data, out) for data, out in pairs if out is not None]
    for cell, found in sorted(sources.items()):
        if len(found) == 1:
            key = xor_constant(pairs, cell, found[0] + shift)
            if key is not None:
                xors.append((cell, found[0] + shift, key)); continue
            by_source.setdefault(found[0], []).append(cell)
    for source, cells in sorted(by_source.items()):
        table = {cell: bytearray(256) for cell in cells}
        ok = True
        for value in range(256):
            data = bytearray(base); data[source] = value
            out = probe.put_source(bytes(data))
            if out is None:
                ok = False; break
            for cell in cells:
                table[cell][value] = out[cell]
        if ok:
            for cell in cells:
                tables.append([cell, 1, 't', source + shift, bytes(table[cell]).hex()]); fixed.add(cell)
    fixed.update(cell for cell, _s, _k in xors)
    fixed |= word_cells
    log.update(set_xor_cells=len(xors), set_table_cells=len(tables), set_words=len(word_segments))
    kept = [s for s in without_cells(segments, fixed) if s[2] in ('x', 'c', 'w', 'z') or not any(s[0] <= c < s[0] + s[1] for c in fixed)]
    segments = kept + word_segments + merge_xor(xors) + tables
    segments.sort(key=lambda s: s[0])
    return segments


def repair_set(probe, row, log):
    segments = [list(s) for s in row['serialize']]; rules = [tuple(r) for r in row.get('serialize_rules') or ()]
    for _round in range(4):
        inputs = set_inputs(probe, segments)
        _rows, bad = set_compare(probe, segments, rules, inputs)
        log.setdefault('differing_per_round', []).append(len(bad))
        if not bad:
            break
        before = len(bad)
        segments = repair_set_cells(probe, segments, rules, bad, log)
        _rows, bad = set_compare(probe, segments, rules, inputs)
        if len(bad) >= before:
            break
    return segments, rules


# ------------------------------------------------------------------ STD request with a value table

TYPE_TABLE = {6506: {'offset': 4}}  # GET_CLOUD_URL: condition DWORD 4 selects the cloud type in the URL
SYNTHETIC_XML = b'<?xml version="1.0" encoding="UTF-8"?>\r\n<CloudURL version="2.0"><url>http://example.invalid/synthetic</url></CloudURL>\r\n'


def std_type_table(bench, row, log):
    """XML-mode GET whose request text holds a name chosen by a numeric condition field:
    the field swept 0..300 plus large values, other condition bytes perturbed, the reply
    passthrough and the status-13 error measured."""
    number, size = row['sdk'], int(row['cond_size'])
    offset = TYPE_TABLE[number]['offset']

    def run(cond):
        ok, error, xml, packets = bench.std(number, cond, 65536, False, 1)
        parsed = bc.parse_tunnel(packets[0][32:]) if len(packets) == 1 else None
        return ok, error, parsed, packets
    table, refused, forms = {}, {}, set()
    for value in list(range(0, 301)) + [0xFFFF, 0x10000, 0x7FFFFFFF, 0xFFFFFFFF]:
        cond = bytearray(bulk.default_condition(size, 1)); struct.pack_into('<I', cond, offset, value)
        ok, error, parsed, packets = run(bytes(cond))
        if parsed is None:
            refused[value] = [ok, error, len(packets)]; continue
        line, body = parsed
        forms.add((packets[0][4:8].hex(), struct.unpack_from('!I', packets[0], 12)[0], struct.unpack_from('!H', packets[0], 30)[0], body.hex()))
        table[value] = line.decode('latin-1')
    prefix = os.path.commonprefix(list(table.values())); suffix = os.path.commonprefix([v[::-1] for v in table.values()])[::-1]
    names = {value: line[len(prefix):len(line) - len(suffix)] for value, line in table.items()}
    # other condition bytes: do they change the request?
    others = []
    for index in range(size):
        if offset <= index < offset + 4:
            continue
        cond = bytearray(bulk.default_condition(size, 1)); cond[index] ^= 0x5A
        ok, error, parsed, _packets = run(bytes(cond))
        others.append([index, ok, error, parsed[0].decode('latin-1') if parsed else None])
    wire = next(iter(forms))[1] if forms else None
    reply = oracle.frame(7, 1, struct.pack('<3I', 12 + len(SYNTHETIC_XML), 0, 1) + SYNTHETIC_XML)
    ok, error, xml, _p = bench.std(number, bulk.default_condition(size, 1), 65536, False, 1, body=reply[16:], wire=wire)
    passthrough = {'SDK_bool': ok, 'SDK_error': error, 'xml_equal': xml[:len(SYNTHETIC_XML) + 1] == SYNTHETIC_XML + b'\0'}
    ok, error, _xml, _p = bench.std(number, bulk.default_condition(size, 1), 65536, False, 1, body=b'', wire=wire, status=13)
    log.update(entries=len(names), refused=len(refused))
    cond = bytearray(bulk.default_condition(size, 1)); struct.pack_into('<I', cond, offset, min(table))
    _ok, _error, _parsed, packets = run(bytes(cond))
    sample = {'value': min(table), 'packet': packet_fields(packets[0])} if packets else None
    return {'prefix': prefix, 'suffix': suffix, 'names': {str(k): v for k, v in names.items()}, 'lines': {str(k): v for k, v in table.items()},
            'sample': sample, 'refused': {str(k): v for k, v in refused.items()},
            'forms': sorted(list(f) for f in forms), 'other_bytes': others, 'passthrough': passthrough, 'status13_error': None if ok else error,
            'offset': offset, 'cond_size': size}


SWITCH = {16005: {'select': 4, 'region': (8, 24)}}  # SET_OPERATION_TIME_CFG: union selected by the mode byte


def mode_switch(probe, segments, log):
    """SET whose tail region depends on a mode byte: the values that write into the region
    (sweep 0..255 on a random structure), then an index-pattern map of the region per value."""
    spec = SWITCH.get(probe.number)
    if spec is None:
        return segments
    import maintenance_sdk_capture as mcap
    select, (start, end) = spec['select'], spec['region']
    writing = []
    for value in range(256):
        data = bytearray(random_source(probe, 51)); data[select] = value
        out = probe.put_source(probe.refix(bytes(data)))
        if out is not None and out[start:end] != bytes(end - start):
            writing.append(value)
    cases = {}
    fixed = [(o, v) for o, v in probe.fixed] + [(select, '%02x' % 0)]
    for value in writing:
        held = [(o, v) for o, v in probe.fixed] + [(select, '%02x' % value)]
        patterns = bc.patterns_fixed(probe.source_size, 'switch:%d:%d' % (probe.number, value), held)
        outputs = [probe.put_source(item) for item in patterns]
        if any(item is None for item in outputs):
            log['switch_pattern_rejected'] = value; return segments
        learned, _unmapped = mcap.infer(patterns, outputs, len(outputs[0]))
        cases[str(value)] = [list(s) for s in learned if start <= s[0] < end]
    log.update(switch_values=writing)
    del fixed
    kept = without_cells(segments, set(range(start, end)))
    kept = [s for s in kept if not (start <= s[0] < end)]
    return sorted(kept + [[start, end - start, 'c', 0, 1], [start, end - start, 'switch', select,
                                                            {'cases': cases, 'default': [[start, end - start, 'c', 0, 1]]}]],
                  key=lambda s: s[0])


def switch_inputs(probe):
    spec = SWITCH.get(probe.number)
    if spec is None:
        return []
    out = []
    for value in (0, 1, 2, 3, 4, 5, 6, 7, 9, 200):
        for seed in (61, 62):
            data = bytearray(random_source(probe, seed)); data[spec['select']] = value
            out.append(('mode%d_%d' % (value, seed), probe.refix(bytes(data))))
    return out


# Camera-shaped check bodies: the GET_DEVICECFG_V50 reply read from a C90 on 2026-11-28 (owner's
# read-only physical check) with the device name, serial number and model replaced by synthetic
# text of the same length; versions and dates kept. No identifier of the camera is left.
CAMERA_LIKE = {3801: ('000000b442454e43482043414d0000000000000000000000000000000000000000000000000000580000000153594e54'
                      '48455449432d53455249414c2d3030303153594e5448455449432d53455249414c2d30303031530000000000050300080019'
                      '051d00070000001905090000000000000000000001010100011f020101000000010000800000012100004d4f44454c2d5359'
                      '4e5448455449432d303030310000000000000000000000000000000000000000')}
YEAR_FIELDS = {3801: [(138, 104)]}  # (structure LE16, wire BE16): date word with a two-digit year


def year_fields(probe, segments, log):
    """Date words whose year the SDK widens: the wire BE16 swept 0..300 and a few large values;
    the threshold below which 2000 is added (every value checked)."""
    for start, origin in YEAR_FIELDS.get(probe.number, ()):
        base = bytearray(probe.body(FLIP_SEED)); results = {}
        for value in list(range(0, 301)) + [1999, 2000, 4096, 0x7fff, 0x8000, 0xffff]:
            body = bytearray(base); struct.pack_into('!H', body, origin, value)
            out = probe.get(bytes(body))
            results[value] = struct.unpack_from('<H', out, start)[0] if out else None
        added = [v for v, o in results.items() if o == v + 2000]
        threshold = max(added) + 1 if added else 0
        if all(o == (v + 2000 if v < threshold else v) for v, o in results.items()):
            segments = [s for s in segments if not (s[2] == 'year100' and s[0] == start)] + [[start, 2, 'year100', origin, threshold]]
            log.setdefault('year_fields', []).append([start, origin, threshold])
        else:
            log.setdefault('year_fields_unclear', []).append([start, origin])
    return segments


def login_cells(sdk_dir, row, segments, rules):
    """Structure cells the SDK takes from the second login reply: the same reply under the
    synthetic login and the complement / multiply pattern logins of tools/session_sdk_capture.py;
    a cell that differs is mapped to the login byte both patterns agree on; then every login's
    output is compared with the native view plus those cells."""
    import session_sdk_capture as session
    number, wire = int(row['sdk']), int(row['wire'])
    shape = GetShape(row)
    inputs = [('seed%d' % CHECK_SEEDS[0], shape.body(CHECK_SEEDS[0]))]
    if number in CAMERA_LIKE:
        inputs.append(('camera_like', bytes.fromhex(CAMERA_LIKE[number])))
    sdk = oracle.Sdk.load(sdk_dir)
    outputs = {}
    for label, body in login_bodies():
        login = {'synthetic': oracle.SyntheticLogin(), 'complement': session.PatternLogin('complement'), 'mul': session.PatternLogin('mul')}[label]
        device = oracle.FakeDevice(None, login=login)
        with sdk.login(device) as uid:
            bench = bc.Bench(sdk, device, uid)
            probe = GetProbe(bench, row)
            outputs[label] = (body, {name: probe.get(data) for name, data in inputs})
        device.close()
    reference = outputs['synthetic'][1][inputs[0][0]]
    cells = {}
    complement, mul = outputs['complement'], outputs['mul']
    for index in range(len(reference)):
        a, b = complement[1][inputs[0][0]][index], mul[1][inputs[0][0]][index]
        if a == reference[index] and b == reference[index]:
            continue
        found = [k for k in range(len(complement[0])) if complement[0][k] == a and mul[0][k] == b]
        cells[str(index)] = found[0] if len(found) == 1 else None
    checks = []
    for label, (body, outs) in outputs.items():
        for name, data in inputs:
            native = bytearray(getset.apply(segments, data, len(reference), rules))
            for target, source in cells.items():
                if source is not None:
                    native[int(target)] = body[source]
            actual = outs[name]
            checks.append({'login': label, 'input': name, 'sdk_sha256': hashlib.sha256(actual).hexdigest() if actual else None,
                           'native_equal': actual == bytes(native)})
    return {'cells': cells, 'checks': checks, 'verified': all(v is not None for v in cells.values()) and all(c['native_equal'] for c in checks)}


DTNAME = {3801: {'flag': 140, 'select': 123, 'field': (172, 64)}}


def device_type_names(probe, segments, log):
    """GET_DEVICECFG_V50: the SDK writes a device-type name into the model field when its
    first wire byte is 0. Measured: the selecting wire byte, the table (sweep 0..255) and the
    field length (cells zeroed after the name)."""
    spec = DTNAME.get(probe.number)
    if spec is None:
        return segments
    start, length = spec['field']
    base = bytearray(probe.body(FLIP_SEED)); base[spec['flag']] = 0
    table, plain = {}, probe.get(bytes(base[:spec['select']] + b'\0' + base[spec['select'] + 1:]))
    for value in range(256):
        body = bytearray(base); body[spec['select']] = value
        out = probe.get(bytes(body))
        field = out[start:start + length]
        copy = native_view(segments, (), bytes(body), probe.abi)[start:start + length]
        if field != copy:
            name = field.split(b'\0', 1)[0]
            table[str(value)] = name.hex()
    log['dtname_entries'] = len(table); log['dtname_plain_for_0'] = plain is not None
    return segments + [[start, length, 'dtname', spec['flag'], {'flag': spec['flag'], 'select': spec['select'], 'table': table}]]


VALID_PORT = 9300  # GET_CURRENT_VALID_PORT: NETCFG_V30 request, then 0x11610d


def valid_port_body(seed, size=1064, word=3):
    """Random second reply of GET_CURRENT_VALID_PORT with the validated word at 8 (rebuilt by the tests)."""
    data = bytearray(random.Random('validport:%d' % seed).randbytes(size)); struct.pack_into('!I', data, 8, word)
    return bytes(data)


def valid_port(bench):
    """GET_CURRENT_VALID_PORT: GetDVRConfig sends 0x110000 (the NETCFG_V30 request), then 0x11610d.
    Measured: both replies' statuses, the first reply's minimum body, the second reply's accepted
    lengths and validated word, the structure the SDK writes (two output fills) on random bodies."""
    import ctypes as C
    get = bench.get
    netcfg = bulk.synthetic_body(VALID_PORT, 0, 492, 'u32')

    body = valid_port_body

    def call(first, second, size=4096, fill=0):
        bench.device.handlers.clear()
        bench.device.handlers[0x110000] = lambda p, d: first
        bench.device.handlers[0x11610d] = lambda p, d: second
        out = C.create_string_buffer(bytes([fill]) * 4096, 4096); returned = oracle.U32(bc.UNSET)
        ok, error = bench.guarded(lambda: get(bench.uid, VALID_PORT, 0, out, size, C.byref(returned)))
        packets = bench.requests(.01)
        return ok, error, out.raw, returned.value, [packet_fields(p) for p in packets]
    result = {}
    ok, error, out0, returned, packets = call(oracle.frame(1, 1, netcfg), oracle.frame(1, 1, body(0)))
    _ok, _e, out1, _r, _p = call(oracle.frame(1, 1, netcfg), oracle.frame(1, 1, body(0)), fill=0xff)
    written = [i for i in range(4096) if out0[i] == out1[i]]
    result.update(ok=ok, error=error, returned_untouched=returned == bc.UNSET, extent=max(written) + 1 if written else 0,
                  holes=[i for i in range(max(written) + 1 if written else 0) if out0[i] != out1[i]], requests=packets)
    first = {}
    for label, reply in (('status13', oracle.frame(1, 13)), ('status0', oracle.frame(1, 0)), ('status2', oracle.frame(1, 2)),
                         ('close', None), ('bare_ack', oracle.frame(1, 1))):
        ok, error, _o, _r, packets = call(reply, oracle.frame(1, 1, body(0)))
        first[label] = [ok, error, len(packets)]
    for size in (1, 4, 8, 16, 100, 491, 492, 493, 1024):
        ok, error, out, _r, _p = call(oracle.frame(1, 1, netcfg[:size] if size <= 492 else netcfg + bytes(size - 492)), oracle.frame(1, 1, body(0)))
        first['body%d' % size] = [ok, error, out[:6].hex() if ok else None]
    for seed in (1, 2):
        ok, error, out, _r, _p = call(oracle.frame(1, 1, bulk.synthetic_body(VALID_PORT, seed, 492, 'u32')), oracle.frame(1, 1, body(0)))
        first['netcfg_seed%d' % seed] = [ok, error, out[:6].hex() if ok else None]
    result['first_reply'] = first
    second = {}
    for label, reply in (('status13', oracle.frame(1, 13)), ('status0', oracle.frame(1, 0)), ('status2', oracle.frame(1, 2)),
                         ('close', None), ('bare_ack', oracle.frame(1, 1))):
        ok, error, _o, _r, _p = call(oracle.frame(1, 1, netcfg), reply)
        second[label] = [ok, error]
    lengths = {}
    for size in list(range(4, 1200, 4)) + [9, 10, 11, 13, 1113]:
        ok, error, _o, _r, _p = call(oracle.frame(1, 1, netcfg), oracle.frame(1, 1, body(0, size) if size >= 12 else bytes(size)))
        lengths[size] = [ok, error]
    second['lengths'] = lengths
    second['word8'] = {v: list(call(oracle.frame(1, 1, netcfg), oracle.frame(1, 1, body(0, word=v)))[:2])
                       for v in list(range(0, 16)) + [256, 0x10000, 0x1000000, 0xFFFFFFFF]}
    result['second_reply'] = second
    result['out_sizes'] = {n: list(call(oracle.frame(1, 1, netcfg), oracle.frame(1, 1, body(0)), size=n)[:2]) for n in (0, 1, 4, 6, 4096)}
    result['checks'] = []
    for seed in range(1, 9):
        data = body(seed, 1000 + 8 * seed)
        ok, error, out, _r, _p = call(oracle.frame(1, 1, netcfg), oracle.frame(1, 1, data))
        result['checks'].append({'input': 'validport%d' % seed, 'size': len(data), 'ok': ok, 'output': out[:6].hex() if ok else None})
    bench.device.handlers.clear()
    return result


# GET_USERCFG_V40 / V50 / V51 (round 9 bis): the 7,812-byte GET_USERCFG_V30 reply (BE32 size
# word, 32 users of 244 bytes) -> dwSize, dwMaxUserNum 0, 32 user elements of ``stride`` bytes
# (V51: 256 zero bytes after them). Element layout from the single-bit study (user_list_study,
# every bit of user 0 and samples of the others): user name and password XOR 73 8B 55 44; the
# BE32 rights word -> 32 flag bytes (same cells as GET_USERCFG_V30); eight 16-byte channel
# bitmaps (only their first 8 bytes are read) -> eight 512-entry LE32 lists of channel numbers,
# ascending, 0xFFFFFFFF after them; V51 has a ninth list left zero; the IPv4 address as text
# (octets reversed); the IPv6 address as text (camera_native_fn_getset.ipv6_text); 10 bytes
# copied; a BE32 bit field -> 32 flag bytes.
# number: (element stride, offset of the fields after the lists, dwSize written by the SDK; V50
# writes 536,840 in dwSize but only 536,584 bytes)
USER_LISTS = {6187: (16768, 0, 536584), 6246: (16768, 0, 536840), 4181: (19760, 2048, 632584)}
# Login gate (bisection over the complement login, then a 256-value sweep): when bit 7 of byte 78
# of the second login reply is set the SDK refuses V40/V50 locally with 17 (nothing sent) and
# sends another request (0x110032, not measured) for V51.
USER_LIST_GATE = {'byte': 78, 'bit': 7}
USER_LIST_GATE_ERRORS = {6187: 17, 6246: 17, 4181: None}
USER_WIRE, USER_COUNT, USER_KEY = 244, 32, '738b5544'
# rights word (wire user offsets 48..51) -> flag cells of the element (offset from the element)
USER_RIGHT_CELLS = [(51, bit, 48 + bit) for bit in range(8)] + [(50, bit, 56 + bit) for bit in range(4)] + \
    [(50, bit, 76 + bit) for bit in range(4, 8)] + [(49, bit, 84 + bit) for bit in range(8)] + [(48, bit, 92 + bit) for bit in range(8)]


def user_list_view(number, abi_size):
    """The measured view of GET_USERCFG_V40/V50/V51 (camera_native_fn_getset.apply segments)."""
    stride, shift, dwsize = USER_LISTS[number]
    segments = [[i, 1, 'c', value, 1] for i, value in enumerate(struct.pack('<I', dwsize)) if value]
    for user in range(USER_COUNT):
        wire, cell = 4 + USER_WIRE * user, 8 + stride * user
        segments.append([cell, 48, 'xor', wire, USER_KEY * 12])
        segments += [[cell + target, 1, 'bit', wire + source, bit] for source, bit, target in USER_RIGHT_CELLS]
        for k in range(8):
            segments.append([cell + 112 + 2048 * k, 2048, 'c', 255, 1])
            segments.append([cell + 112 + 2048 * k, 2048, 'clist', wire + 52 + 16 * k, 8])
        segments.append([cell + shift + 16496, 16, 'v4', wire + 183, -1])
        segments.append([cell + shift + 16512, 128, 'v6sdk', wire + 184, 16])
        segments.append([cell + shift + 16640, 10, 'w', wire + 204, 1])
        segments += [[cell + shift + 16652 + bit, 1, 'bit', wire + 219 - bit // 8, bit % 8] for bit in range(32)]
    return segments


# GETs reading the same 7,812-byte user-list reply: GET_USERCFG_V30 too (its IPv6 fields use the
# SDK's text form, v6sdk, checked on the same edge cases)
USER_LIST_WIRE_ROWS = frozenset(USER_LISTS) | {1006}


def drop_covered(segments):
    """Segments of the base kinds lying wholly inside a v6sdk field: camera_native_fn_getset.apply
    writes the v6sdk fields after them, so they never reach the output (dead leftovers of the
    cell repair of the IPv6 text)."""
    fields = [(s[0], s[0] + s[1]) for s in segments if s[2] == 'v6sdk']
    return [s for s in segments if s[2] in getset.EXTRA_KINDS or not any(a <= s[0] and s[0] + s[1] <= b for a, b in fields)]


def user_list_bodies(probe):
    """Extra check inputs of the user-list rows: sparse random bodies (80% zero bytes: short
    channel lists and IPv6 zero runs) and IPv6 edge cases in the user address fields."""
    if probe.number not in USER_LIST_WIRE_ROWS:
        return []
    prefix = bulk.header_bytes(probe.header, probe.size)
    out = []
    for seed in (51, 52, 53):
        rng = random.Random('userlist:%d:%d' % (probe.number, seed))
        body = bytearray(rng.randbytes(probe.size)); body[:len(prefix)] = prefix
        for i in range(len(prefix), probe.size):
            if rng.random() < .8:
                body[i] = 0
        out.append(('sparse%d' % seed, bytes(body)))
    for seed, addresses in enumerate((IPV6_EDGES[:USER_COUNT], IPV6_EDGES[USER_COUNT:])):
        body = bytearray(probe.body(54 + seed))
        for user, raw in enumerate(addresses):
            body[4 + USER_WIRE * user + 184:4 + USER_WIRE * user + 200] = bytes.fromhex(raw)
        out.append(('ipv6edge%d' % seed, bytes(body)))
    return out


# IPv6 addresses whose text has special forms (mapped, compatible, zero runs, ISATAP-like):
# 16 bytes each; the second half of the list completes 64 slots with random zero-run addresses.
IPV6_EDGES = ['0' * 32, '0' * 31 + '1', '0' * 31 + '2', '0' * 20 + 'ffff01020304', '0' * 24 + '01020304', '0' * 16 + 'ffff000001020304',
              '0001' + '0' * 28, '0001' + '0' * 24 + '0001', '000100000000000100000000000000' + '01', '0001000000000001000000000001' + '0001',
              '00010000000100000000000100000001', '0001000200030004000500060007' + '0000', 'fe80' + '0' * 16 + '5efe01020304',
              'fe80' + '0' * 12 + '02005efe01020304', '0' * 28 + '0102', '0' * 20 + 'ffff00000102', '0064ff9b' + '0' * 16 + '01020304',
              '0000' + '0001' + '0' * 24, '00000000' + '0001' + '0' * 20, 'abcd00000000ef01' + '0' * 16, '0' * 20 + '5efe01020304',
              '0' * 16 + '02005efe01020304', '0' * 24 + '00010000', '0' * 20 + 'ffff00000000', '0' * 20 + 'ffff00000001',
              '0' * 16 + 'ffff000000000001', 'f' * 32, '0' * 28 + 'ffff', '0' * 24 + 'ffff0000', '0' * 20 + 'fffe01020304',
              'fe80' + '0' * 12 + '02005efe00000000', 'fe80' + '0' * 12 + '01005efe01020304']
_edges = random.Random('ipv6edges')
while len(IPV6_EDGES) < 2 * USER_COUNT:
    _raw = bytearray(_edges.randbytes(16))
    for _word in range(8):
        if _edges.random() < .5:
            _raw[2 * _word:2 * _word + 2] = b'\0\0'
    IPV6_EDGES.append(_raw.hex())


# Login variants of the gate checks (second login reply bodies: synthetic, the multiply /
# complement patterns of tools/session_sdk_capture.py, and single bytes changed in them).
LOGIN_VARIANTS = (('synthetic', None), ('mul', {}), ('complement', None), ('complement_gate_clear', {78: 0x31}),
                  ('mul_78', {78: 0x80}), ('mul_86', {86: 0x80}))
# Bit 7 of login reply byte 86 set: the SDK sends a transformed SET tail (measured on SET_USERCFG,
# SET_USERCFG_EX, SET_EZVIZ_ACCESS_CFG, SET_PRIVILEGE_PASSWORD and SET_USERCFG_V40/V50/V51: same
# command and size, different bytes): not measured, refused natively. GETs are unaffected.
GATE_86 = {'byte': 86, 'bit': 7, 'error': None}
# Per-identifier login reply bits under which the SDK sends another request form for a SET
# (number -> [gate with 'command', the form it sends instead]; measured by setting each byte of a
# zero second login body to 0xFF, then each bit), and the extra login variants of its checks (the
# gate bit clear, alone and with byte 86 bit 7): registered by the block tools.
SET_FORM_GATES, SET_FORM_VARIANTS = {}, {}


def variant_login(label, variants=LOGIN_VARIANTS):
    import session_sdk_capture as session
    overrides = dict(variants)[label]
    if label == 'synthetic':
        return oracle.SyntheticLogin()
    kind = 'complement' if label.startswith('complement') else 'mul'
    return session.PatternLogin(kind, overrides=overrides or {})


def variant_body(label, login):
    return dict(login_bodies()).get(label) or login.body()


def first_gate(reply, gates):
    return next((gate for gate in gates if reply[gate['byte']] >> gate['bit'] & 1), None)


def user_list_logins(sdk_dir, row, segments):
    """The user-list GETs under the LOGIN_VARIANTS logins. With bit 7 of login byte 78 clear the
    output must equal the view (also with bit 7 of byte 86 set); with it set the SDK must refuse
    (17, nothing sent) for V40/V50 and not send the measured request for V51 (it sends 0x110032:
    not measured, refused natively)."""
    import ctypes as C
    number = int(row['sdk']); shape = GetShape(row)
    body = shape.body(CHECK_SEEDS[0])
    gates = [dict(USER_LIST_GATE, error=USER_LIST_GATE_ERRORS[number])]
    sdk = oracle.Sdk.load(sdk_dir)
    checks = []
    for label, _overrides in LOGIN_VARIANTS:
        login = variant_login(label); reply = variant_body(label, login)
        gate = first_gate(reply, gates)
        device = oracle.FakeDevice(None, login=login)
        with sdk.login(device) as uid:
            bench = bc.Bench(sdk, device, uid)
            probe = GetProbe(bench, row)
            bench.reply(probe.wire, body)
            buffer = C.create_string_buffer(max(2 * probe.abi, 1 << 20)); returned = oracle.U32(bc.UNSET)
            ok, error = bench.guarded(lambda: bench.get(uid, number, probe.channel, buffer, bench.gout, C.byref(returned)))
            commands = [struct.unpack_from('!I', p, 12)[0] for p in bench.requests()]
            actual = C.string_at(buffer, probe.abi) if ok and returned.value == bc.UNSET else None
        device.close()
        native = getset.apply(segments, body, probe.abi)
        if gate is None:
            good = ok and commands == [int(row['wire'])] and actual == native
        elif gate['error'] is not None:
            good = not ok and not commands and error == gate['error']
        else:
            good = not ok and int(row['wire']) not in commands
        checks.append({'login': label, 'login_body': reply.hex(), 'gate': gate, 'ok': ok, 'error': error, 'commands': commands,
                       'sdk_sha256': hashlib.sha256(actual).hexdigest() if actual else None, 'expected': good})
    return {'cells': {}, 'gates': gates, 'checks': checks, 'verified': all(c['expected'] for c in checks)}


# SET_USERCFG_V40/V50/V51 -> paired GET: measured as the inverse of the verified GET view
# (structures the GET produces from its check inputs, dwSize as the GET writes it).
# SET_USERCFG_V30 -> GET_USERCFG_V30 the same way (its verified, learned view).
USER_LIST_SETS = {6188: 6187, 6247: 6246, 4182: 4181, 1007: 1006}
USER_LIST_ABI = {6187: 536584, 6246: 536584, 4181: 632584, 1006: 25348}
USER_LIST_NAMES = {6187: 'GET_USERCFG_V40', 6246: 'GET_USERCFG_V50', 4181: 'GET_USERCFG_V51', 1006: 'GET_USERCFG_V30'}
# login gates of the inverse SETs: bit 7 of login byte 78 set -> V50: 17 locally; V40/V51 send
# 0x110033 (or refuse with 835 for some logins): not measured, refused natively; SET_USERCFG_V30 is
# not gated by it (measured); bit 7 of byte 86 set -> another tail for all four
USER_LIST_SET_GATES = {6188: [dict(USER_LIST_GATE, error=None), GATE_86], 6247: [dict(USER_LIST_GATE, error=17), GATE_86],
                       4182: [dict(USER_LIST_GATE, error=None), GATE_86], 1007: [GATE_86]}
USER_LIST_SET_REQUEST = {'path': 'dvr', 'wire': 0x110031, 'family': 0x63000000, 'channel': 'none'}  # measured (seed_set, bulk survey)


def inverse_view(get_number):
    """The verified GET view an inverse SET is measured against."""
    if get_number in USER_LISTS:
        return user_list_view(get_number, USER_LIST_ABI[get_number])
    return [list(s) for s in getset.GETS[get_number]['view']]
# Duplicate user names -> SDK error 79, nothing sent (camera_native_fn_getset.check_unique_names):
# first element, element stride, users, compared span (name 32 + password 16)
UNIQUE_NAMES = {125: {'first': 4, 'stride': 328, 'count': 16, 'span': 48, 'error': 79},
                203: {'first': 4, 'stride': 340, 'count': 16, 'span': 48, 'error': 79},
                6188: {'first': 8, 'stride': 16768, 'count': 32, 'span': 48, 'error': 79},
                6247: {'first': 8, 'stride': 16768, 'count': 32, 'span': 48, 'error': 79},
                4182: {'first': 8, 'stride': 19760, 'count': 32, 'span': 48, 'error': 79},
                1007: {'first': 4, 'stride': 792, 'count': 32, 'span': 48, 'error': 79}}


def user_list_get_shape(get_number):
    return GetShape({'sdk': get_number, 'path': 'dvr', 'size': {'wire_size': 7812, 'header': 'u32', 'abi_size': USER_LIST_ABI[get_number]}})


def native_set_outcome(rule, structure, serialize):
    """('error', 79) / ('refused', reason) / ('tail', bytes) as camera_native_fn_getset would answer."""
    try:
        getset.check_unique_names({'unique_names': rule} if rule else {}, structure)
    except getset.BulkConfigError as error:
        return ('error', error.sdk_error)
    except ValueError:
        return ('refused', 'not_compared')
    try:
        return ('tail', serialize(structure))
    except ValueError:
        return ('refused', 'not_compared')


def outcome_matches(native, ok, error, packets, wire):
    """The SDK answer agrees with the native outcome: same local error with nothing sent, same
    tail, or (native refusal of a case not compared) anything."""
    if native[0] == 'refused':
        return True
    if native[0] == 'error':
        return not ok and error == native[1] and not packets
    return bool(ok) and len(packets) == 1 and struct.unpack_from('!I', packets[0], 12)[0] == wire and bytes(packets[0][32:]) == native[1]


def set_login_checks(sdk_dir, number, wire, gates, write, native_tail, variants=LOGIN_VARIANTS):
    """``write(bench)`` -> (ok, error, packets) under every LOGIN_VARIANTS login; expected: the
    first set gate decides (local error with nothing sent; or the measured request not sent; or,
    for byte 86, the same command with another tail), otherwise the native tail."""
    sdk = oracle.Sdk.load(sdk_dir); checks = []
    for label, _overrides in variants:
        login = variant_login(label, variants); reply = variant_body(label, login)
        device = oracle.FakeDevice(None, login=login)
        with sdk.login(device) as uid:
            ok, error, packets = write(bc.Bench(sdk, device, uid))
        device.close()
        commands = [struct.unpack_from('!I', p, 12)[0] for p in packets]
        tail = bytes(packets[0][32:]) if len(packets) == 1 else None
        gate = first_gate(reply, gates)
        if gate is None:
            expected = bool(ok) and commands == [wire] and tail == native_tail
        elif gate['byte'] == GATE_86['byte']:
            expected = bool(ok) and commands == [wire] and tail != native_tail
        elif gate['error'] is not None:
            expected = not ok and error == gate['error'] and not commands
        else:
            expected = wire not in commands
        checks.append({'login': label, 'login_body': reply.hex(), 'gate': gate, 'ok': bool(ok), 'error': error, 'commands': commands,
                       'tail_sha256': hashlib.sha256(tail).hexdigest() if tail else None, 'expected': expected})
    return checks


def user_list_set_inputs(number):
    """Check inputs of an inverse SET: the structures the paired GET view produces from its check
    inputs, then from the seed body with the NAME_CASES user names written (XOR-ed) on the wire."""
    get_number = USER_LIST_SETS[number]
    shape = user_list_get_shape(get_number); view = inverse_view(get_number)
    inputs = [(label, getset.apply(view, body, shape.abi)) for label, body in check_inputs(shape, view)]
    key = bytes.fromhex(USER_KEY); seed_body = shape.body(CHECK_SEEDS[0])
    for label, pairs in NAME_CASES(UNIQUE_NAMES[number]):
        body = bytearray(seed_body)
        for user, plain in pairs:
            plain = plain.ljust(48, b'\0')[:48]
            body[4 + USER_WIRE * user:4 + USER_WIRE * user + 48] = bytes(plain[i] ^ key[i % 4] for i in range(48))
        inputs.append((label, getset.apply(view, bytes(body), shape.abi)))
    return inputs


def user_list_set(sdk_dir, bench, row):
    """SetDVRConfig of GET-produced structures (every GET check input, and named-user cases built
    from wire bodies): the outcome must equal the native one (camera_native_fn_getset.invert_view,
    duplicate names -> 79), on channels 1 and 2 for the first input; then the login gates."""
    row = dict(row, **{k: v for k, v in USER_LIST_SET_REQUEST.items() if row.get(k) is None})
    number = int(row['sdk']); get_number = USER_LIST_SETS[number]; wire = int(row['wire'])
    shape = user_list_get_shape(get_number); view = inverse_view(get_number)
    prefix = bulk.header_bytes(shape.header, shape.size); rule = UNIQUE_NAMES[number]
    serialize = lambda structure: getset.invert_view(view, structure, shape.size, prefix)

    inputs = user_list_set_inputs(number)
    checks, first = [], None
    for label, structure in inputs:
        native = native_set_outcome(rule, structure, serialize)
        for channel in ((1, 2) if first is None else (1,)):
            ok, error, packets = bench.write(number, channel, structure)
            if first is None and channel == 1:
                first = packets
            tail = bytes(packets[0][32:]) if ok and len(packets) == 1 else None
            checks.append({'input': label, 'channel': channel, 'SDK_accepted': bool(ok), 'error': error,
                           'commands': [struct.unpack_from('!I', p, 12)[0] for p in packets],
                           'tail_sha256': hashlib.sha256(tail).hexdigest() if tail else None, 'native': native[0],
                           'native_equal': outcome_matches(native, ok, error, packets, wire)})
    gates = USER_LIST_SET_GATES[number]
    structure = inputs[0][1]
    login_checks = set_login_checks(sdk_dir, number, wire, gates, lambda other: other.write(number, 1, structure), serialize(structure))
    verified = all(c['native_equal'] for c in checks) and all(c['expected'] for c in login_checks) \
        and sum(1 for c in checks if c['native'] == 'tail') >= len(CHECK_SEEDS)
    return {'kind': 'set_inverse', 'get': get_number, 'base_row': row, 'checks': checks, 'unique_names': rule,
            'login': {'gates': gates, 'checks': login_checks},
            'request': {'input': 'seed%d' % CHECK_SEEDS[0], 'packets': [packet_fields(p) for p in first or []]}, 'verified': verified}


def NAME_CASES(rule):
    """(label, [(user, plain name + password bytes)]) of the duplicate-name checks."""
    last, nul = rule['count'] - 1, bytes(1)
    return [('dup_0_1', [(0, b'abc'), (1, b'abc')]), ('dup_0_last', [(0, b'abc'), (last, b'abc')]),
            ('dup_password_differs', [(0, b'abc' + nul * 29 + b'pw'), (1, b'abc' + nul * 29 + b'qq')]),
            ('dup_after_nul', [(0, b'abc' + nul + b'x'), (1, b'abc' + nul + b'y')]),
            ('case_differs', [(0, b'ABC'), (1, b'abc')]), ('full_name_password_differs', [(0, b'x' * 32 + b'a'), (1, b'x' * 32 + b'b')]),
            ('all_empty', [(user, b'') for user in range(rule['count'])]),
            ('full_48_equal', [(0, b'x' * 32 + b'y' * 16), (1, b'x' * 32 + b'y' * 16)])]


def set_extra_checks(sdk_dir, bench, row, segments, rules):
    """Verified set_serialize rows: duplicate names (UNIQUE_NAMES rows) and the byte-86 login gate,
    on random structures of the row (camera_native_fn_getset.apply of the learned serialization)."""
    number = int(row['sdk']); wire = int(row['wire'])
    shape = SetShape(row); data = random_source(shape, CHECK_SEEDS[0])
    cut = len(shape.cond) if row.get('path') == 'device' else 0
    rule = UNIQUE_NAMES.get(number)
    spec = bc.layout_set(dict(row, serialize=[list(s) for s in segments], serialize_rules=[list(r) for r in rules]))
    if row.get('channel') == 'tail_at':
        spec.update(tail_template=row['tail_template'], channel_offset=row['channel_offset'])

    def serialize(structure):
        body = getset.apply(segments, data[:cut] + structure, int(row['body_size']), rules)
        if row.get('path') == 'device':
            return bulk.request(bc._Stub(), spec, 1, body, cond=data[:cut])[32:]
        return bulk.request(bc._Stub(), spec, 1, body)[32:]

    def write(other, structure):
        if row.get('path') == 'device':
            ok, error, _status, packets = other.dwrite(number, 1, data[:cut], structure)
            return ok, error, packets
        return other.write(number, 1, structure)
    out = {'checks': []}
    if rule:
        for label, pairs in NAME_CASES(rule):
            structure = bytearray(data[cut:])
            for user, plain in pairs:
                start = rule['first'] + rule['stride'] * user
                structure[start:start + 48] = plain.ljust(48, b'\0')[:48]
            structure = bytes(structure)
            native = native_set_outcome(rule, structure, serialize)
            ok, error, packets = write(bench, structure)
            out['checks'].append({'input': label, 'SDK_accepted': bool(ok), 'error': error, 'native': native[0],
                                  'native_equal': outcome_matches(native, ok, error, packets, wire)})
        out['unique_names'] = rule
    structure = data[cut:]
    form_gates = [{k: gate[k] for k in ('byte', 'bit', 'error')} for gate in SET_FORM_GATES.get(number, ())]
    variants = LOGIN_VARIANTS + tuple(SET_FORM_VARIANTS.get(number, ()))
    out['login_checks'] = set_login_checks(sdk_dir, number, wire, form_gates + [GATE_86], lambda other: write(other, structure),
                                           serialize(structure), variants)
    # another request form under a form gate: the measured command must not be sent
    plain = [c for c in out['login_checks'] if c['gate'] is None or c['gate'] in form_gates]
    gated = [c for c in out['login_checks'] if c['gate'] == GATE_86]
    native_sha = hashlib.sha256(serialize(structure)).hexdigest()
    # the byte-86 gate is kept only when the SDK changed the tail under it; otherwise the tail
    # under those logins must be the native one too
    if all(c['expected'] for c in gated):
        out['gates'] = form_gates + [GATE_86]
    else:
        out['gates'] = form_gates
        regated = [dict(c, gate=None, expected=c['ok'] and c['commands'] == [wire] and c['tail_sha256'] == native_sha) for c in gated]
        plain = plain + regated
        out['login_checks'] = [c for c in out['login_checks'] if c['gate'] is None or c['gate'] in form_gates] + regated
    out['verified'] = all(c['native_equal'] for c in out['checks']) and all(c['expected'] for c in plain)
    return out


def user_list_study(probe, segments):
    """Single-bit study: from the zero body, every bit of wire user 0 and of the first bytes of
    users 1, 15 and 31 set alone; the SDK structure must equal the view each time."""
    import numpy as np
    prefix = bulk.header_bytes(probe.header, probe.size)
    zero = prefix + bytes(probe.size - len(prefix))
    bits = [(4 + i, bit) for i in range(USER_WIRE) for bit in range(8)]
    bits += [(4 + USER_WIRE * user + i, bit) for user in (1, 15, 31) for i in range(0, USER_WIRE, 7) for bit in (0, 7)]
    differing, refused = 0, 0
    for offset, bit in [(None, None)] + bits:
        body = bytearray(zero)
        if offset is not None:
            body[offset] |= 1 << bit
        actual = probe.get(bytes(body))
        if actual is None:
            refused += 1; continue
        native = native_view(segments, (), bytes(body), probe.abi)
        differing += int(np.count_nonzero(np.frombuffer(actual, np.uint8) != np.frombuffer(native, np.uint8)) > 0)
    return {'bodies': len(bits) + 1, 'differing_bodies': differing, 'refused': refused}
# -- SETs whose structure size is what SetDeviceConfig reads (guard page) ---------------------------
# Measured: SET_IPADDR_FILTERCFG_V50 accepts any dwInParamBufferSize and serializes bytes past a small
# buffer (the bulk survey's 4-byte structure), so its learned map read stray memory. The structure
# (dwSize = its size) is placed right before a PAGE_NOACCESS page; the smallest size that does not
# fault and sends one request is the extent the SDK reads (binary search on 4-byte steps up to 1 MiB;
# technique of tools/bulk_config_capture.py device_read_extent, reimplemented here): 1,048 bytes,
# condition 4 bytes, request 1,084 bytes. The map is then learned on condition + structure.
GUARDED_SETS = {6760: {'cond_size': 4}}
GUARD_LIMIT, GUARD_PAGE = 1 << 20, 4096


def device_read_extent(bench, number, cond_size, count=1):
    """Bytes SetDeviceConfig reads from the parameter buffer (None when even GUARD_LIMIT faults)."""
    import ctypes as C
    kernel = C.WinDLL('kernel32', use_last_error=True)
    kernel.VirtualAlloc.restype = C.c_void_p
    kernel.VirtualAlloc.argtypes = [C.c_void_p, C.c_size_t, C.c_uint32, C.c_uint32]
    kernel.VirtualProtect.argtypes = [C.c_void_p, C.c_size_t, C.c_uint32, C.POINTER(C.c_uint32)]
    kernel.VirtualFree.argtypes = [C.c_void_p, C.c_size_t, C.c_uint32]
    base = kernel.VirtualAlloc(None, GUARD_LIMIT + GUARD_PAGE, 0x3000, 0x04)  # MEM_COMMIT | MEM_RESERVE, PAGE_READWRITE
    if not base:
        return None
    try:
        old = C.c_uint32()
        if not kernel.VirtualProtect(base + GUARD_LIMIT, GUARD_PAGE, 0x01, C.byref(old)):  # PAGE_NOACCESS
            return None
        end = base + GUARD_LIMIT
        cond = C.create_string_buffer(bulk.default_condition(cond_size, 1) if cond_size else b'', max(cond_size, 4))

        def sends(size):
            C.memset(end - size, 0, size)
            C.memmove(end - size, struct.pack('<I', size), 4)
            bench.device.handlers.clear()
            status = C.create_string_buffer(4096)
            _ok, error = bench.guarded(lambda: bench.dput(bench.uid, number, count, cond, cond_size, status, C.c_void_p(end - size), size))
            return error != 'fault' and len(bench.requests()) == 1
        if not sends(GUARD_LIMIT):
            return None
        low, high = 4, GUARD_LIMIT
        while high - low > 4:
            middle = (low + high) // 2 // 4 * 4
            if sends(middle):
                high = middle
            else:
                low = middle
        return high if sends(high) and not sends(high - 4) else None
    finally:
        kernel.VirtualFree(base, 0, 0x8000)  # MEM_RELEASE


def device_set_validated(probe, source):
    """{source offset: 256-entry acceptance table} for the structure bytes the SDK validates: 64-byte
    blocks set to 0x01 on ``source``, then each byte of a refused block at 1 / 0x80 / 0xFF."""
    cut = len(probe.cond)
    tables = {}
    for block in range(cut + 4, len(source), 64):
        trial = bytearray(source); trial[block:block + 64] = b'\x01' * min(64, len(source) - block)
        if probe.put_source(bytes(trial)) is not None:
            continue
        for k in range(block, min(block + 64, len(source))):
            if any(probe.put_source(source[:k] + bytes([v]) + source[k + 1:]) is None for v in (1, 0x80, 0xFF)):
                tables[k] = ''.join('1' if probe.put_source(source[:k] + bytes([v]) + source[k + 1:]) is not None else '0'
                                    for v in range(256))
    return tables


def guarded_set(args, bench, row):
    """SET of a measured read extent: guard-page size, validated bytes, learned map on condition +
    structure, the generic repair and comparison, login checks."""
    number = int(row['sdk'])
    cond_size = GUARDED_SETS[number]['cond_size']
    log = {}
    abi = device_read_extent(bench, number, cond_size)
    log['read_extent'] = abi
    row = dict(row, path='device', count=1, cond_size=cond_size, header_channel='none')
    for key in ('result', 'device_shape', 'device_scan', 'exact_scan', 'std_scan', 'first_structure', 'serialize', 'serialize_rules',
                'serialize_unmapped', 'refined', 'verified_get_input'):
        row.pop(key, None)
    if not abi:
        return {'kind': 'set_serialize', 'base_row': row, 'log': log, 'verified': False}
    row['abi_size'] = abi
    row['fixed'] = [[o, v.hex() if isinstance(v, bytes) else v] for o, v in bulk.condition_fixed(cond_size)] + \
        [[cond_size, struct.pack('<I', abi).hex()]]
    row['body_size'] = 0
    probe = SetProbe(bench, row)
    zero = probe.refix(probe.source(bytes(abi)))
    first = probe.put_source(zero)
    log['first'] = [packet_fields(p) for p in probe.last_packets]
    if first is None:
        return {'kind': 'set_serialize', 'base_row': row, 'log': log, 'verified': False}
    fields = packet_fields(probe.last_packets[0])
    row.update(wire=fields['command'], family=fields['family'], body_size=len(first))
    probe = SetProbe(bench, row)
    tables = device_set_validated(probe, zero)
    log['validated'] = {str(k): t.count('1') for k, t in tables.items()}
    row['validated'] = {str(k): t for k, t in tables.items()}
    row['fixed'] = row['fixed'] + [[k, '%02x' % zero[k]] for k in sorted(tables)]
    probe = SetProbe(bench, row)
    learned = bc.learn(probe.put_source, probe.source_size, [(int(o), v) for o, v in row['fixed']], 'guarded-set:%d' % number,
                       direction='set')
    log.update(learn=learned.get('result'), learner_unmapped=learned.get('unmapped'))
    if learned.get('result') != 'learned':
        return {'kind': 'set_serialize', 'base_row': row, 'log': log, 'verified': False}
    segments, rules = repair_set(probe, {'serialize': [list(s) for s in learned['segments']],
                                         'serialize_rules': learned.get('rules') or []}, log)
    checks, bad = set_compare(probe, segments, rules, set_inputs(probe, segments))
    probe.put_source(random_source(probe, CHECK_SEEDS[0]))
    request = {'input': 'random%d' % CHECK_SEEDS[0], 'packets': [packet_fields(p) for p in probe.last_packets]}
    unmapped = has_unmapped(segments)
    verified = not bad and not unmapped and all(c.get('SDK_accepted') for c in checks)
    result = {'kind': 'set_serialize', 'base_row': row, 'log': log, 'serialize': segments, 'serialize_rules': [list(r) for r in rules],
              'checks': checks, 'differing': len(bad), 'unmapped': unmapped, 'request': request, 'verified': verified}
    if verified:
        result['extra'] = set_extra_checks(args.sdk_dir, bench, row, segments, rules)
        result['verified'] = result['extra']['verified']
    return result


for _number in GUARDED_SETS:
    CUSTOM_REFINE[_number] = guarded_set

# GET_IPADDR_FILTERCFG_V50, measured: GetDeviceConfig with an empty condition writes the 1,048-byte
# structure of a 1,048-byte reply (u32 size word) except bytes 6..23, which it never writes (two
# output fills, zero and random replies): the caller's buffer keeps them. The view is learned and
# compared on a zeroed output buffer, so those bytes are 0, as in a caller's zero-initialised buffer.
HOLE_GETS = {6759: {'wire_size': 1048, 'abi': 1048, 'holes': (6, 24)}}


def hole_get(args, bench, row):
    number = int(row['sdk']); info = HOLE_GETS[number]
    row = dict(row, path='device', count=1, cond_size=0, out_size=info['abi'])
    for key in ('result', 'unwritten_holes', 'out_size_unchecked'):
        row.pop(key, None)
    row['size'] = {'result': 'accepted', 'wire_size': info['wire_size'], 'header': 'u32', 'abi_size': info['abi'], 'how': 'measured_holes'}
    probe = GetProbe(bench, row)
    fixed = [(k, bulk.header_bytes('u32', info['wire_size'])[k:k + 1].hex()) for k in range(4)]
    learned = bc.learn(probe.get, info['wire_size'], fixed, 'hole-get:%d' % number, 'get')
    log = {'learn': learned.get('result'), 'learner_unmapped': learned.get('unmapped'), 'holes': list(info['holes'])}
    if learned.get('result') != 'learned':
        return {'kind': 'get_view', 'base_row': row, 'log': log, 'verified': False}
    row.update(view=[list(s) for s in learned['segments']], view_rules=learned.get('rules') or [])
    result = get_view_refine(bench, row)
    result['log'] = dict(result.get('log') or {}, holes=log)
    result['base_row'] = row
    return result


for _number in HOLE_GETS:
    CUSTOM_REFINE[_number] = hole_get

# -- GETs that carry no data ("zero view") --------------------------------------------------------
# GET_CLOUDSTORAGE_CFG, measured (round 11 ter bis): GetDeviceConfig (condition 72, output 508)
# accepts a reply of status 1 within a length range and then writes the 508 bytes, all zero, whatever
# the reply holds (output filled with 0xEE first): no field reaches the structure. Any other status
# ends the call with an SDK error. The native view returns the zero structure for the accepted
# lengths and the measured error for every other status; a real device may answer in a form the
# bench did not find (the coverage says so). Owner decision 2026-12-01: compared "without data", as
# GET_ALARM_INFO in camera_native_fn_longconn.
ZERO_GETS = {5058: {'cond_size': 72, 'abi': 508}}
ZERO_LENGTHS = 1024  # reply lengths 0..1,023 tried
ZERO_STATUSES = tuple(range(0, 65)) + (100, 255, 256, 1000, 1001, 1002, 65536)
ZERO_CHECK_LENGTHS = (0, 4, 64, 128, 255, 256)


def zero_inputs(number):
    """(label, body) of the check replies of a zero-view GET: zero, random and all-0x01 bodies."""
    import random
    inputs = []
    for length in ZERO_CHECK_LENGTHS:
        rng = random.Random('zero:%d:%d' % (number, length))
        inputs += [('zero%d' % length, bytes(length)), ('random%d' % length, rng.randbytes(length)),
                   ('ones%d' % length, b'\1' * length)]
    return inputs


def zero_get(args, bench, row):
    import collections
    number = int(row['sdk']); info = ZERO_GETS[number]
    cond = bulk.default_condition(info['cond_size'], 1); wire = int(row['wire'])

    def call(body, status=1):
        ok, error, out, _st, packets = bench.dread(number, 1, cond, body, wire, out_size=info['abi'], status=status, fill=0xEE, full=True)
        return ok, error, out[:info['abi'] + 64], packets
    lengths, outcomes = [], collections.Counter()
    for length in range(ZERO_LENGTHS):
        ok, error, out, _p = call(random.Random('zero-length:%d' % length).randbytes(length))
        outcomes['%s:%s' % (ok, error)] += 1
        if ok:
            lengths.append(length)
            if out[:info['abi']] != bytes(info['abi']) or out[info['abi']:] != b'\xee' * 64:
                return {'kind': 'get_zero', 'verified': False, 'log': {'written_data_at_length': length}}
    accepted = [lengths[0], lengths[-1]] if lengths and lengths == list(range(lengths[0], lengths[-1] + 1)) else None
    statuses = {}
    for status in ZERO_STATUSES:
        found = set()
        for body in (b'', bytes(16), random.Random('zero-status:%d' % status).randbytes(256)):
            ok, error, out, _p = call(body, status)
            found.add((ok, error, out[:info['abi']] == b'\xee' * info['abi']))
        statuses[status] = sorted(found)
    status_errors = {s: v[0][1] for s, v in statuses.items() if s != 1 and len(v) == 1 and v[0][0] is False and v[0][2]}
    checks = []
    for label, body in zero_inputs(number):
        ok, error, out, _p = call(body)
        checks.append({'input': label, 'SDK_accepted': bool(ok), 'sdk_sha256': hashlib.sha256(out[:info['abi']]).hexdigest() if ok else None,
                       'native_equal': bool(ok) and out[:info['abi']] == bytes(info['abi'])})
    ok, error, out, packets = call(bytes(16))
    verified = bool(accepted) and accepted[0] == 0 and statuses[1] == [(True, 0, False)] and \
        len(status_errors) == len(ZERO_STATUSES) - 1 and all(c['native_equal'] for c in checks) and len(packets) == 1
    return {'kind': 'get_zero', 'verified': verified, 'base_row': row,
            'zero': {'lengths': accepted, 'status_errors': {str(k): v for k, v in status_errors.items()}, 'abi': info['abi'],
                     'cond_size': info['cond_size']},
            'checks': checks, 'request': {'input': 'zero16', 'packets': [packet_fields(p) for p in packets]},
            'log': {'length_outcomes': dict(outcomes), 'statuses': {str(k): v for k, v in statuses.items()}}}


for _number in ZERO_GETS:
    CUSTOM_REFINE[_number] = zero_get

# SETs whose bulk survey timed out: the structure size is that of the paired GET (NET_DVR_USER_V30)
SEED_SETS = {1007: 25348}


def seed_set(bench, row, abi_size, log):
    """Request form and index-pattern serialization of a SET the bulk survey did not finish:
    SetDVRConfig with the measured structure size (dwSize first), channels 1 and 2 compared."""
    import maintenance_sdk_capture as mcap
    number = int(row['sdk']); fixed = [(0, struct.pack('<I', abi_size).hex())]
    zero = bulk._fixed(bytes(abi_size), fixed)
    sent = {}
    for channel in (1, 2):
        _ok, _error, packets = bench.write(number, channel, zero)
        sent[channel] = packets
    if len(sent[1]) != 1 or len(sent[2]) != 1:
        log['seed'] = 'no_single_request'; return row
    first, second = sent[1][0], sent[2][0]
    if first[32:] != second[32:] or first[30:32] != second[30:32]:
        log['seed'] = 'channel_dependent'; return row

    def run(data):
        _ok, _error, packets = bench.write(number, 1, bytes(data))
        return bytes(packets[0][32:]) if len(packets) == 1 else None
    patterns = bc.patterns_fixed(abi_size, 'seedset:%d' % number, fixed)
    outputs = [run(item) for item in patterns]
    if any(item is None for item in outputs) or len({len(item) for item in outputs}) != 1:
        log['seed'] = 'pattern_rejected'; return row
    segments, unmapped = mcap.infer(patterns, outputs, len(outputs[0]))
    log['seed'] = {'unmapped': unmapped, 'body_size': len(outputs[0])}
    return dict(row, path='dvr', wire=struct.unpack_from('!I', first, 12)[0], family=struct.unpack_from('!I', first, 4)[0], channel='none',
                abi_size=abi_size, body_size=len(outputs[0]), fixed=[[0, fixed[0][1]]], serialize=[list(s) for s in segments], serialize_rules=[])
LOGIN_INFO = 16777200  # GET_DEV_LOGIN_RET_INFO: answered locally from the login reply


def login_info(sdk_dir):
    """GetDVRConfig(GET_DEV_LOGIN_RET_INFO) on three logins whose second reply body differs
    (synthetic, and the complement / multiply patterns of tools/session_sdk_capture.py):
    no request is sent; the written extent (two output fills), the output against the
    native camera_native_session_api.device_info_v40 of the same body, the dwOutBufferSize
    and channel arguments."""
    import ctypes as C
    import session_sdk_capture as session
    from localcamhub_app.cameras.hikvision import camera_native_session_api as session_api
    sdk = oracle.Sdk.load(sdk_dir)
    get = sdk.fn('NET_DVR_GetDVRConfig', [oracle.I32, oracle.U32, oracle.I32, C.c_void_p, oracle.U32, C.POINTER(oracle.U32)], oracle.I32)
    plain = oracle.SyntheticLogin()
    logins = [('synthetic', plain, None), ('complement', session.PatternLogin('complement'), None), ('mul', session.PatternLogin('mul'), None)]
    rows = []
    for label, login, _ in logins:
        if label == 'synthetic':
            body = bytearray(plain.info_size); body[:4] = plain.session_id; body[4:4 + len(plain.serial)] = plain.serial
            body[53] = plain.count; body[54] = plain.first; body = bytes(body)
        else:
            body = login.body()
        device = oracle.FakeDevice(None, login=login)
        row = {'login': label, 'body_sha256': hashlib.sha256(body).hexdigest()}
        with sdk.login(device) as uid:
            calls = []
            for size in (0, 1, 4, 343, 344, 4096):
                for channel in (0, 1, 5):
                    outs = []
                    for fill in (0x00, 0xA5):
                        buffer = C.create_string_buffer(bytes([fill]) * 8192, 8192); returned = oracle.U32(0xAAAAAAAA)
                        ok = get(uid, LOGIN_INFO, channel, buffer, size, C.byref(returned))
                        outs.append((bool(ok), 0 if ok else sdk.last_error(), returned.value, buffer.raw))
                    (ok, error, returned, first), (_ok2, _e2, _r2, second) = outs
                    written = [i for i in range(8192) if first[i] == second[i]]
                    extent = max(written) + 1 if written else 0
                    holes = [i for i in range(extent) if first[i] != second[i]]
                    native = session_api.device_info_v40(body)
                    calls.append({'size': size, 'channel': channel, 'ok': ok, 'error': error, 'returned_untouched': returned == 0xAAAAAAAA,
                                  'extent': extent, 'holes': len(holes), 'equals_device_info_v40': first[:extent] == native if ok else None,
                                  'sha256': hashlib.sha256(first[:extent]).hexdigest() if ok else None})
            row['calls'] = calls
            row['requests'] = [hex(struct.unpack_from('!I', p, 12)[0]) for p in device.take() if struct.unpack_from('!I', p, 12)[0] not in (oracle.LOGIN, oracle.LOGOUT)]
        device.close()
        rows.append(row)
    good = all(not row['requests'] and all((c['ok'] and c['extent'] == 344 and not c['holes'] and c['equals_device_info_v40'] and c['returned_untouched'])
                                           if c['size'] else (not c['ok'] and c['error'] == 17) for c in row['calls'] if c['size'] != 1)
               for row in rows)
    return {'kind': 'login_info', 'rows': rows, 'verified': good}


def get_view_refine(bench, base_row):
    """GET with a bulk view: repair, compare on the check inputs, record the request (also called
    by block hooks that build the bulk row themselves)."""
    probe = GetProbe(bench, base_row)
    if probe.path == 'dvr' and base_row.get('returned_unset'):
        bench.returned_unset = True
    log = {}
    if probe.number in USER_LISTS:
        # user lists (round 9 bis): the view measured by the single-bit study
        segments, rules = user_list_view(probe.number, probe.abi), []
        log['user_list_study'] = user_list_study(probe, segments)
    else:
        segments, rules = repair_get(probe, base_row, log)
        segments = device_type_names(probe, segments, log)
        segments = year_fields(probe, segments, log)
        if probe.number in USER_LIST_WIRE_ROWS:
            # round 9 bis: IPv6 text as the SDK writes it (the bulk 'v6' is Python's form)
            segments = drop_covered([[s[0], s[1], 'v6sdk', s[3], 16] if s[2] == 'v6' else s for s in segments])
    checks, bad = compare(probe, segments, rules, check_inputs(probe, segments))
    probe.get(probe.body(CHECK_SEEDS[0]))
    study = log.get('user_list_study') or {}
    return {'request': {'input': 'seed%d' % CHECK_SEEDS[0], 'packets': [packet_fields(p) for p in probe.last_packets]},
            'kind': 'get_view', 'log': log, 'view': segments, 'view_rules': [list(r) for r in rules], 'checks': checks,
            'verified': not bad and not has_unmapped(segments) and all(c.get('SDK_accepted') for c in checks)
            and not study.get('differing_bodies') and not study.get('refused'), 'differing': len(bad), 'unmapped': has_unmapped(segments)}


def refine(args):
    """Child: one identifier, the bulk row on stdin; JSON result on stdout."""
    base_row = json.loads(sys.stdin.read())
    result = {'name': args.item, 'base_result': base_row.get('result')}
    if base_row.get('sdk') == LOGIN_INFO:
        try:
            result.update(login_info(args.sdk_dir))
        except oracle.LoginUnavailable as error:
            result = {'login_unavailable': str(error)}
        sys.stdout.write('\nRESULT ' + json.dumps(result) + '\n'); sys.stdout.flush(); os._exit(0)
    try:
        with oracle.bench(argparse.Namespace(sdk_dir=args.sdk_dir, sdk_log_dir=None)) as (sdk, device, uid):
            sdk.fn('NET_DVR_SetRecvTimeOut', [oracle.U32], oracle.I32)(1000)
            bench = bc.Bench(sdk, device, uid); device.take()
            if base_row.get('direction') == 'GET' and base_row.get('path') == 'device' and base_row.get('result') == 'condition_serialize_mismatch':
                # the condition -> request tail map first (user names travel XOR-ed), then the reply view
                cprobe, clog = CondProbe(bench, base_row), {}
                cseg, crules = repair_set(cprobe, {'serialize': base_row['cond_serialize'], 'serialize_rules': base_row.get('cond_rules') or []}, clog)
                cchecks, cbad = set_compare(cprobe, cseg, crules, set_inputs(cprobe, cseg))
                result['cond'] = {'log': clog, 'checks': cchecks, 'verified': not cbad and not has_unmapped(cseg)}
                if result['cond']['verified']:
                    base_row = dict(base_row, cond_serialize=cseg, cond_rules=[list(r) for r in crules])
                    bench.dout = int(base_row['out_size'])
                    bc.device_get_reply(bench, base_row, base_row['sdk'], int(base_row['wire']), bulk.default_condition(int(base_row['cond_size']), 1))
                    result['base_row'] = base_row
            if base_row.get('sdk') == VALID_PORT:
                found = valid_port(bench)
                result.update(kind='valid_port', measured=found)
            if base_row.get('sdk') in SEED_SETS and not base_row.get('serialize') and base_row.get('sdk') not in USER_LIST_SETS:
                seed_log = {}
                base_row = seed_set(bench, base_row, SEED_SETS[base_row['sdk']], seed_log)
                result['seed'] = seed_log
                if base_row.get('serialize'):
                    result['base_row'] = base_row
            if base_row.get('sdk') in CUSTOM_REFINE:
                result.update(CUSTOM_REFINE[base_row['sdk']](args, bench, base_row))
            elif base_row.get('sdk') in USER_LIST_SETS:
                result.update(user_list_set(args.sdk_dir, bench, base_row))
            elif base_row.get('sdk') in TYPE_TABLE:
                log = {}
                found = std_type_table(bench, base_row, log)
                good = bool(found['names']) and len(found['forms']) == 1 and found['passthrough']['SDK_bool'] and found['passthrough']['xml_equal']
                result.update(kind='std_type_table', log=log, std=found, verified=good)
            elif base_row.get('direction') == 'GET' and base_row.get('path') in ('dvr', 'device') and base_row.get('view') \
                    and (base_row.get('size') or {}).get('result') == 'accepted':
                result.update(get_view_refine(bench, base_row))
            elif base_row.get('direction') == 'SET' and base_row.get('path') in ('dvr', 'device') and base_row.get('serialize') \
                    and base_row.get('abi_size') and base_row.get('body_size'):
                probe = SetProbe(bench, base_row)
                log = {}
                segments, rules = repair_set(probe, base_row, log)
                segments = mode_switch(probe, segments, log)
                checks, bad = set_compare(probe, segments, rules, set_inputs(probe, segments) + switch_inputs(probe))
                probe.put_source(random_source(probe, CHECK_SEEDS[0]))
                result['request'] = {'input': 'random%d' % CHECK_SEEDS[0], 'packets': [packet_fields(p) for p in probe.last_packets]}
                result.update(kind='set_serialize', log=log, serialize=segments, serialize_rules=[list(r) for r in rules], checks=checks,
                              verified=not bad and not has_unmapped(segments) and all(c.get('SDK_accepted') for c in checks), differing=len(bad),
                              unmapped=has_unmapped(segments))
                if result['verified']:
                    # round 9 bis: duplicate user names and the byte-86 login gate
                    result['extra'] = set_extra_checks(args.sdk_dir, bench, base_row, segments, rules)
                    result['verified'] = result['extra']['verified']
            else:
                result.setdefault('kind', 'unchanged')
        if result.get('kind') == 'get_view' and result.get('verified'):
            # cells the SDK takes from the login reply (own logins, after the bench session); a
            # block hook may have rebuilt the bulk row (framed replies)
            base_row = result.get('base_row') or base_row
            if base_row.get('sdk') in USER_LISTS:
                result['login'] = user_list_logins(args.sdk_dir, base_row, result['view'])
                result['verified'] = result['login']['verified']
            else:
                result['login'] = login_cells(args.sdk_dir, base_row, result['view'], [tuple(r) for r in result['view_rules']])
                if result['login']['cells'] and not result['login']['verified']:
                    result['verified'] = False
    except oracle.LoginUnavailable as error:
        result = {'login_unavailable': str(error)}
    sys.stdout.write('\nRESULT ' + json.dumps(result) + '\n')
    sys.stdout.flush(); os._exit(0)


# ------------------------------------------------------------------ capture / generate

def target_info(name):
    """{'sdk', 'family', 'direction'} of an identifier from the inventory, whatever its coverage."""
    data = json.loads(bc.INVENTORY.read_text(encoding='utf-8'))
    for item in data['configuration_commands']:
        if item['name'] == name and item.get('reference_identifiers'):
            direction = 'GET' if '_GET_' in name else 'SET'
            return {'sdk': int(item['reference_identifiers'][0], 0), 'family': item.get('family'), 'direction': direction}
    raise SystemExit('Unknown identifier: %s' % name)


def _child(command, payload, timeout):
    try:
        done = subprocess.run(command, input=json.dumps(payload), capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        return {'result': 'timeout'}
    marker = [line for line in done.stdout.splitlines() if line.startswith('RESULT ')]
    if not marker:
        return {'result': 'child_failed', 'exit_code': done.returncode, 'stderr_tail': done.stderr[-400:]}
    return json.loads(marker[-1][7:])


# -- Rows verified by tools/bulk_config_capture.py and adopted here ----------------------------------
# The bulk tool verified them first (its own refinements, e.g. xor_fields of its round 19); this
# tool takes its verified row as a get_view instead of refining it again. capture keeps an adopted
# journal entry (also with --redo) and rebuilds a lost one from the bulk tool's row (base()), which
# must come back verified; generate refuses to write when an adopted entry lost its mark.
ADOPTED = {
    'NET_DVR_GET_USER_RIGHT_CFG': 'bulk_config round 19 (xor_fields: user-name field of the condition XOR 73 8B 55 44)',
}


def adopt(name, row):
    """The refined journal entry of an ADOPTED name from the bulk tool's verified GET row."""
    checks = list(row.get('checks') or []) + list(row.get('cond_checks') or [])
    if row.get('name') != name or row.get('result') != 'verified' or not row.get('checks') or \
            not all(c.get('native_equal') for c in checks):
        raise ValueError('%s: the bulk tool did not verify this row (result %r): not adopted.' % (name, row.get('result')))
    if row.get('direction', 'GET') != 'GET' or not row.get('requests_ch1'):
        raise ValueError('%s: only GET rows with a recorded request can be adopted.' % name)
    note = ('adopted from %s (tools/bulk_config_capture.py): the reply framing is %d bytes (%s size word), the condition -> '
            'request tail map equal on %d conditions (%s)' % (
                ADOPTED[name], row['size']['wire_size'], row['size']['header'], len(row.get('cond_checks') or []),
                ', '.join(c['input'] for c in row.get('cond_checks') or []) or 'none'))
    return {'name': name, 'kind': 'get_view', 'verified': True, 'base_result': row['result'], 'adopted': note,
            'view': row['view'], 'view_rules': row['view_rules'], 'checks': row['checks'],
            'request': {'input': 'seed1', 'packets': [row['requests_ch1'][0]]}, 'base_row': row}


def adopted_lost(journal):
    """ADOPTED names whose refined journal entry is missing or no longer carries the adoption."""
    lost = []
    for name in ADOPTED:
        path = Path(journal) / 'refined' / (name + '.json')
        entry = json.loads(path.read_text(encoding='utf-8')) if path.is_file() else {}
        if not entry.get('adopted') or entry.get('kind') != 'get_view':
            lost.append(name)
    return lost


def capture(args):
    journal = Path(args.journal).resolve()
    if ROOT in journal.parents or journal == ROOT:
        raise SystemExit('The journal must be outside the repository.')
    (journal / 'base').mkdir(parents=True, exist_ok=True); (journal / 'refined').mkdir(parents=True, exist_ok=True)
    names = [n for n in TARGETS if not args.only or n in args.only.split(',')]
    bench_args = ['--sdk-dir', args.sdk_dir]

    def base(name):
        path = journal / 'base' / (name + '.json')
        if path.is_file() and not args.redo_base:
            return json.loads(path.read_text(encoding='utf-8'))
        info = target_info(name)
        pair = journal / 'base' / (bc.pair_name(name) + '.json')
        get_row = json.loads(pair.read_text(encoding='utf-8')) if info['direction'] == 'SET' and pair.is_file() else None
        result = _child([sys.executable, '-W', 'ignore', str(ROOT / 'tools' / 'bulk_config_capture.py'), 'one'] + bench_args + ['--item', name],
                        get_row, 1500)
        if 'login_unavailable' in result:
            raise LoginRefused(result['login_unavailable'])
        row = dict(result.get('row', result), name=name, sdk=info['sdk'], family_group=info['family'], direction=info['direction'])
        path.write_text(json.dumps(row) + '\n', encoding='utf-8')
        return row

    def one(name):
        path = journal / 'refined' / (name + '.json')
        if name in ADOPTED:
            if name not in adopted_lost(journal):  # kept, also with --redo
                return name, json.loads(path.read_text(encoding='utf-8'))
            result = adopt(name, base(name))
            path.write_text(json.dumps(result) + '\n', encoding='utf-8')
            return name, result
        row = base(name)
        if path.is_file() and not args.redo:
            return name, json.loads(path.read_text(encoding='utf-8'))
        result = _child([sys.executable, '-W', 'ignore', REFINE_SCRIPT, 'refine'] + bench_args + ['--item', name], row, 7200)
        if 'login_unavailable' in result:
            raise LoginRefused(result['login_unavailable'])
        path.write_text(json.dumps(result) + '\n', encoding='utf-8')
        return name, result
    try:
        for direction in ('GET', 'SET'):
            batch = [n for n in names if ('_GET_' in n) == (direction == 'GET')]
            with concurrent.futures.ThreadPoolExecutor(max_workers=args.jobs) as pool:
                for name, result in pool.map(one, batch):
                    print('%-48s %s %s' % (name, result.get('base_result', result.get('result')), result.get('verified', result.get('kind'))), flush=True)
    except LoginRefused as error:
        print('NOT CAPTURED: bench login refused: %s' % error, file=sys.stderr)
        return EXIT_LOGIN_UNAVAILABLE
    except ValueError as error:  # adopt(): the bulk row is not verified (an old base row: --redo-base)
        print('NOT CAPTURED: %s' % error, file=sys.stderr)
        return EXIT_ADOPTION
    return 0


def main():
    parser = argparse.ArgumentParser(description=__doc__.split('\n')[0])
    sub = parser.add_subparsers(dest='mode', required=True)
    run = sub.add_parser('capture'); run.add_argument('--sdk-dir', required=True); run.add_argument('--journal', required=True)
    run.add_argument('--only'); run.add_argument('--jobs', type=int, default=3); run.add_argument('--redo', action='store_true')
    run.add_argument('--redo-base', action='store_true')
    run = sub.add_parser('refine'); run.add_argument('--sdk-dir', required=True); run.add_argument('--item', required=True)
    run = sub.add_parser('generate'); run.add_argument('--journal', required=True); run.add_argument('--allow-partial', action='store_true')
    args = parser.parse_args()
    if args.mode == 'generate':
        return generate(args)
    return {'capture': capture, 'refine': refine}[args.mode](args)


def write_all(outputs):
    """Write every (path, text) to a temporary file next to it, then replace them all; when
    anything fails before the replacements no target changes (temporary files removed)."""
    temporaries = []
    try:
        for path, text in outputs:
            temporary = path.with_name(path.name + '.partial')
            temporary.write_text(text, encoding='utf-8', newline='\n'); temporaries.append((temporary, path))
    except BaseException:
        for temporary, _path in temporaries:
            temporary.unlink(missing_ok=True)
        raise
    for temporary, path in temporaries:
        os.replace(temporary, path)


def login_bodies():
    """Second login reply bodies of the login_info measurement (synthetic values only)."""
    import session_sdk_capture as session
    plain = oracle.SyntheticLogin()
    body = bytearray(plain.info_size); body[:4] = plain.session_id; body[4:4 + len(plain.serial)] = plain.serial
    body[53] = plain.count; body[54] = plain.first
    return [('synthetic', bytes(body)), ('complement', session.PatternLogin('complement').body()), ('mul', session.PatternLogin('mul').body())]


def _digests(checks):
    return [{'input': c['input'], 'sdk_sha256': c.get('sdk_sha256')} for c in checks]


def _same_packet(native, captured):
    fields = packet_fields(native)
    return all(fields[key] == captured[key] for key in ('command', 'family', 'size', 'channel_be16', 'tail'))


SECRET_NOTE = 'synthetic structures only; user names and passwords travel XOR-ed with the constant 73 8B 55 44'


def generate(args):
    journal = Path(args.journal)
    gets, sets, stds, remotes, records, fixture, coverage = {}, {}, {}, {}, {}, {}, []
    missing = [name for name in TARGETS if not (journal / 'base' / (name + '.json')).is_file()
               or not (journal / 'refined' / (name + '.json')).is_file()]
    if missing and not getattr(args, 'allow_partial', False):
        print('Journal incomplete (%d identifiers not captured: %s): nothing written.' % (len(missing), ', '.join(missing)), file=sys.stderr)
        return EXIT_INCOMPLETE
    lost = [name for name in adopted_lost(journal) if name in TARGETS and name not in missing]
    if lost:
        print('Adopted rows lost in the journal (%s): run capture to rebuild them; nothing written.' % ', '.join(lost), file=sys.stderr)
        return EXIT_ADOPTION
    for name in sorted(TARGETS, key=lambda item: '_GET_' not in item):  # GETs first: inverse SETs need their view
        base_path, refined_path = journal / 'base' / (name + '.json'), journal / 'refined' / (name + '.json')
        if name in missing:
            # --allow-partial: an identifier not captured yet stays not_done with its blocker
            coverage.append({'name': name, 'kind': 'command', 'status': 'not_done', 'module': MODULE_NAME,
                             'evidence': 'original SDK queried on the loopback bench only',
                             'blocker': BLOCKERS.get(name) or 'not captured on the bench yet'})
            continue
        base = json.loads(base_path.read_text(encoding='utf-8')); refined = json.loads(refined_path.read_text(encoding='utf-8'))
        base = refined.get('base_row') or base
        number, kind = int(base['sdk']), refined.get('kind')
        row = {'name': name, 'sdk': number, 'kind': kind, 'base_result': base.get('result'), 'verified': bool(refined.get('verified'))}
        evidence = blocker = None
        if kind == 'get_view' and refined.get('verified') and not has_unmapped(refined['view']):
            spec = bc.layout_get(dict(base, view=drop_covered(refined['view']), view_rules=refined['view_rules']))
            login = refined.get('login') or {}
            if login.get('cells'):
                spec['login_cells'] = {int(k): v for k, v in login['cells'].items()}
                bodies = dict(login_bodies())
                row['login_checks'] = [dict(c, body=bodies[c['login']].hex()) for c in login['checks']]
            if login.get('gates'):
                spec['login_gates'] = [{k: gate[k] for k in ('byte', 'bit', 'error')} for gate in login['gates']]
                row['login_gate_checks'] = login['checks']
            channel = 0 if base.get('channel') == 'none' else 1
            native = getset._request(bc._Stub(), spec, channel)
            captured = refined['request']['packets']
            row['request_equal'] = len(captured) == 1 and _same_packet(native, captured[0])
            if row['request_equal']:
                gets[number] = spec
                shape = {'sdk': number, 'path': base['path'], 'size': base['size']}
                if base.get('body_fixed'):
                    shape['body_fixed'] = base['body_fixed']
                if refined.get('adopted'):
                    shape['inputs'] = 'bulk'
                row.update(shape=shape, checks=_digests(refined['checks']),
                           request=captured[0], spec_sha256=hashlib.sha256(repr(spec).encode()).hexdigest())
                kinds = sorted({s[2] for s in refined['view']} - {'w', 'c'})
                evidence = ('%s GET: request equal to the SDK (command, family, size, header channel, tail); reply %d bytes (%s size word) -> '
                            '%d-byte structure equal to the SDK on %d synthetic bodies (random, all-0xFF%s%s); '
                            'conversions %s (case %s of %s)' % (
                                base['path'], spec['wire_size'], spec['header'], spec['abi_size'], len(refined['checks']),
                                '' if refined.get('adopted') else ', NULs in every string field',
                                ', device-type names' if number in DTNAME else '', ', '.join(kinds) or 'copies only', name,
                                'tools/bulk_config_capture.py' if refined.get('adopted') else 'tools/fn_getset_capture.py'))
                if base.get('body_fixed'):
                    evidence += ('; reply bytes the SDK validates (each byte set to 1/0x80/0xFF, full table where refused): %s, held in '
                                 'every check body and refused natively at other values' % ', '.join(
                                     '%d=%s' % (int(k), '/'.join('%02x' % v for v in range(256) if t[v] == '1'))
                                     for k, t in sorted((base.get('validated') or {}).items(), key=lambda item: int(item[0]))))
                if number in USER_LISTS:
                    study = (refined.get('log') or {}).get('user_list_study') or {}
                    gate = spec['login_gates'][0]
                    evidence += ('; also equal on %d single-bit bodies (every bit of user 0, samples of users 1/15/31), sparse bodies and '
                                 '64 IPv6 edge addresses; channel bitmaps -> LE32 lists, IPv4/IPv6 as text, names and passwords XOR '
                                 '73 8B 55 44; login gate: bit %d of login reply byte %d set -> %s' % (
                                     study.get('bodies', 0), gate['bit'], gate['byte'],
                                     'SDK error %d, nothing sent' % gate['error'] if gate['error'] else
                                     'the SDK sends 0x110032 (not measured): refused natively')) +                         '; bit 7 of login byte 86 set: same output (6 logins compared)'
                if refined.get('adopted'):
                    evidence += '; ' + refined['adopted']
                if spec.get('login_cells'):
                    evidence += ('; structure bytes %s are taken from the login reply bytes %s, equal on 3 logins (synthetic, complement, '
                                 'multiply patterns) and on a camera-shaped body' % ('/'.join(str(k) for k in spec['login_cells']),
                                                                                   '/'.join(str(v) for v in spec['login_cells'].values())))
        elif kind == 'set_serialize' and refined.get('verified') and not has_unmapped(refined['serialize']):
            spec = bc.layout_set(dict(base, serialize=refined['serialize'], serialize_rules=refined['serialize_rules']))
            if base.get('channel') == 'tail_at':
                # constant request block with the channel as BE32 at one offset, before the body
                spec.update(tail_template=base['tail_template'], channel_offset=base['channel_offset'])
            extra = refined.get('extra') or {}
            if extra.get('gates'):
                spec['login_gates'] = [{k: gate[k] for k in ('byte', 'bit', 'error')} for gate in extra['gates']]
            if extra.get('unique_names'):
                spec['unique_names'] = extra['unique_names']
            shape = SetShape(base)
            data = random_source(shape, CHECK_SEEDS[0])
            tail = getset.apply(spec['serialize'], data, spec['body_size'], spec.get('serialize_rules', ()))
            channel = 0 if base.get('channel') == 'none' else 1
            if spec['path'] == 'device':
                cut = len(shape.cond)
                native = bulk.request(bc._Stub(), spec, 1, tail, cond=data[:cut])
            else:
                native = bulk.request(bc._Stub(), spec, channel, tail)
            captured = refined['request']['packets']
            row['request_equal'] = len(captured) == 1 and _same_packet(native, captured[0])
            if row['request_equal']:
                sets[number] = spec
                row.update(shape={'sdk': number, 'path': base['path'], 'abi_size': base['abi_size'], 'body_size': base['body_size'],
                                  'fixed': base.get('fixed'), 'cond_size': base.get('cond_size')},
                           checks=_digests(refined['checks']), request=captured[0], spec_sha256=hashlib.sha256(repr(spec).encode()).hexdigest())
                kinds = sorted({s[2] for s in refined['serialize']} - {'w', 'c'})
                evidence = ('%s SET: request (command, family, size, header channel, tail) equal to the SDK; %d-byte structure -> %d-byte tail '
                            'equal on %d synthetic inputs (random structures%s, all-0xFF, zero, NULs in string fields%s); conversions %s' % (
                                base['path'], spec['abi_size'], spec['body_size'], len(refined['checks']),
                                ' and random conditions' if spec['path'] == 'device' else '', ', every mode value' if number in SWITCH else '',
                                ', '.join(kinds) or 'copies only'))
                if spec.get('unique_names'):
                    evidence += '; duplicate user names -> SDK error 79, nothing sent (8 name cases)'
                if extra:
                    for gate in SET_FORM_GATES.get(number, ()):
                        evidence += ('; bit %d of login byte %d set -> the SDK sends 0x%x instead (another request form, not measured: '
                                     'refused natively)' % (gate['bit'], gate['byte'], gate['command']))
                    evidence += ('; bit 7 of login byte 86 set -> the SDK sends another tail (refused natively)'
                                 if any(g['byte'] == GATE_86['byte'] for g in spec.get('login_gates') or ())
                                 else '; same tail with bit 7 of login byte 86 set') + ' (%d logins compared)' % len(extra['login_checks'])
                row['extra_checks'] = extra
        elif kind == 'set_inverse' and refined.get('verified'):
            get_number = refined['get']
            shape = user_list_get_shape(get_number)
            if get_number not in gets:
                raise SystemExit('%s: the paired GET view was not generated: nothing written.' % name)
            view = [list(s) for s in gets[get_number]['view']]
            spec = {'name': name, 'path': 'dvr', 'wire': int(base['wire']), 'family': int(base['family']), 'channel': 'none',
                    'abi_size': shape.abi, 'body_size': shape.size, 'inverse_get': get_number,
                    'login_gates': [{k: gate[k] for k in ('byte', 'bit', 'error')} for gate in refined['login']['gates']],
                    'unique_names': refined['unique_names']}
            structure = getset.apply(view, shape.body(CHECK_SEEDS[0]), shape.abi)
            tail = getset.invert_view(view, structure, shape.size, bulk.header_bytes(shape.header, shape.size))
            captured = refined['request']['packets']
            row['request_equal'] = len(captured) == 1 and _same_packet(bulk.request(bc._Stub(), spec, 0, tail), captured[0])
            if row['request_equal']:
                sets[number] = spec
                row.update(shape={'sdk': number, 'get': get_number}, set_checks=[{k: c[k] for k in ('input', 'channel', 'tail_sha256', 'error', 'native')}
                                                                                 for c in refined['checks']],
                           request=captured[0], login_gate_checks=refined['login']['checks'], spec_sha256=hashlib.sha256(repr(spec).encode()).hexdigest())
                gates = []
                for gate in spec['login_gates']:
                    if gate['byte'] == GATE_86['byte']:
                        gates.append('bit 7 of byte 86 set -> another tail (refused natively)')
                    else:
                        gates.append('bit %d of byte %d set -> %s' % (gate['bit'], gate['byte'], 'SDK error %d, nothing sent' % gate['error']
                                                                       if gate['error'] else 'the SDK does not send 0x110031 (0x110033, not '
                                                                       'measured): refused natively'))
                evidence = ('dvr SET as the inverse of the verified %s view: SetDVRConfig of the structures that GET produces from its %d '
                            'check inputs (dwSize as the GET writes it) sends %s with the wire body the view reads, the bytes the view '
                            'ignores at zero (camera_native_fn_getset.invert_view), equal on every input and on channels 1 and 2; '
                            'structures no GET produces are refused natively; duplicate user names -> SDK error 79, nothing sent (8 '
                            'name cases); login gates (6 logins compared): %s' % (
                                USER_LIST_NAMES[get_number], len({c['input'] for c in refined['checks']}), hex(spec['wire']), '; '.join(gates)))
        elif kind == 'std_type_table' and refined.get('verified'):
            found = refined['std']
            form = found['forms'][0]
            spec = {'name': name, 'direction': 'GET', 'path': 'std', 'wire': form[1], 'family': int(form[0], 16), 'cond_size': found['cond_size'],
                    'prefix': found['prefix'], 'suffix': found['suffix'], 'names': found['names'], 'select_offset': found['offset'],
                    'status13_error': found['status13_error']}
            native = getset.std_typed_request(bc._Stub(), number, found['sample']['value'], spec)
            row['request_equal'] = _same_packet(native, found['sample']['packet'])
            if row['request_equal'] and form[2] == 0 and form[3] == '':
                stds[number] = spec
                row.update(lines=found['lines'], sample=found['sample'], refused=sorted(int(k) for k in found['refused']),
                           passthrough=found['passthrough'], other_bytes=found['other_bytes'])
                evidence = ('GetSTDConfig XML mode: condition byte %d selects the URL name (%s), every other value 0..300 and large values '
                            '-> 17 locally; request tunnel block equal to the SDK; reply XML copied unchanged after the 12-byte descriptor; '
                            'status 13 -> %s' % (found['offset'], ', '.join('%s %s' % kv for kv in sorted(found['names'].items(), key=lambda kv: int(kv[0]))),
                                                 found['status13_error']))
        elif kind == 'get_zero' and refined.get('verified'):
            zero = refined['zero']
            spec = bc.layout_get(dict(base, view=[[0, zero['abi'], 'c', 0, 1]], view_rules=[],
                                      size={'wire_size': 0, 'header': 'none', 'abi_size': zero['abi']}))
            spec['zero_view'] = {'lengths': list(zero['lengths']),
                                 'status_errors': {int(k): v for k, v in sorted(zero['status_errors'].items(), key=lambda kv: int(kv[0]))}}
            captured = refined['request']['packets']
            row['request_equal'] = len(captured) == 1 and _same_packet(getset._request(bc._Stub(), spec, 1), captured[0])
            if row['request_equal']:
                gets[number] = spec
                row.update(shape={'sdk': number, 'path': base['path'], 'zero': True}, checks=_digests(refined['checks']),
                           request=captured[0], status_errors=zero['status_errors'], lengths=zero['lengths'],
                           spec_sha256=hashlib.sha256(repr(spec).encode()).hexdigest())
                evidence = ('%s GET without data (zero view): request equal to the SDK; a reply of status 1 and %d..%d bytes makes the SDK '
                            'write the %d-byte structure ALWAYS ALL ZERO, whatever the reply holds (output filled with 0xEE first; %d check '
                            'replies: zero, random, all 0x01): NO FIELD IS MAPPED; the native view returns the same zero structure; '
                            'longer replies refused as the SDK does; every other status of %d tried (0, 2..64, 100, 255, 256, 1000..1002, '
                            '65536; empty, 16- and 256-byte bodies) ends with the SDK error measured for it (table zero_view.status_errors); '
                            'a real device may answer in another form, which the bench did not find (owner decision 2026-12-01: compared '
                            '"without data", as GET_ALARM_INFO)' % (base['path'], zero['lengths'][0], zero['lengths'][1], zero['abi'],
                                                                   len(refined['checks']), len(zero['status_errors'])))
                blocker = ('compared WITHOUT DATA: the structure is always all zero and no field is mapped (the SDK copies nothing '
                           'from any accepted reply); a real device may answer in another form, which the bench did not find')
        elif kind == 'valid_port':
            m = refined['measured']
            native_ok = all(getset.valid_port_view(valid_port_body(int(c['input'][9:]), c['size'])).hex() == c['output'] for c in m['checks'] if c['ok'])
            good = (m['ok'] and m['extent'] == 6 and not m['holes'] and m['returned_untouched'] and native_ok and all(c['ok'] for c in m['checks'])
                    and [r['command'] for r in m['requests']] == [getset.VALID_PORT_FIRST, getset.VALID_PORT_SECOND]
                    and all(r['tail'] == '' and r['channel_be16'] == 0 for r in m['requests']))
            row.update(verified=good, measured=m)
            if good:
                evidence = ('GetDVRConfig sends 0x110000 (NETCFG_V30) then 0x11610d, both without a tail; first reply body of 4..492 bytes '
                            '(content ignored), second of 12..1,112 bytes with BE32 3 at 8; the SDK writes 6 bytes (80 00 00 00 + LE16 of the '
                            'BE16 at 6); statuses 13/0/2/close -> 23/9/2/9; equal on 8 random second replies (camera_native_fn_getset.read_valid_port)')
        elif kind == 'remote_view' and refined.get('verified') and not has_unmapped(base['view']):
            # long-connection GET (block hooks): the spec in camera_native_bulk_remote's layout form
            if refined.get('spec'):  # the hook measured the whole spec (block kinds, several items per block)
                spec = dict(refined['spec'], validated={int(k): v for k, v in refined['spec']['validated'].items()},
                            view=drop_covered(refined['spec']['view']))
            else:
                spec = {'name': name, 'wire': int(base['wire']), 'family': int(base['family']), 'header_channel': int(base['header_channel']),
                        'in_size': int(base['in_size']), 'start_tail': base['start_tail'], 'start_serialize': None, 'start_tail_size': None,
                        'start_rules': [], 'item_size': int(base['item_size']), 'struct_size': int(base['struct_size']),
                        'validated': {int(k): v for k, v in base['validated'].items()}, 'view': drop_covered(base['view']),
                        'view_rules': base['view_rules'], 'multi_item_block': False, 'delivery': 'callback', 'max_count': None,
                        'item_stride': None, 'max_body': None}
            remotes[number] = spec
            row.update(shape={'sdk': number, 'item_size': spec['item_size'], 'item_fixed': base['item_fixed'],
                              'validated': base['validated']}, checks=_digests(refined['checks']),
                       request=refined['request']['packets'][0], statuses=refined['log']['statuses'],
                       spec_sha256=hashlib.sha256(repr(spec).encode()).hexdigest())
            evidence = refined.get('evidence') or (
                'long connection (NET_DVR_StartRemoteConfig, start command 0x%x, no start structure): start request equal to the '
                'SDK; %d-byte item framed with BE16 (length - 4) at 0 -> %d-byte structure equal to the SDK on %d synthetic items '
                '(random, all-0xFF, validated bytes at other accepted values); validated item bytes %s; statuses 1000/1002/23 as '
                'the generic survey; two blocks in one session delivered in order; the data callback reports the length 0x%x '
                '(the structure is read as %d bytes); several items in one block not measured: refused natively' % (
                    spec['wire'], spec['item_size'], spec['struct_size'], len(refined['checks']),
                    ', '.join(str(k) for k in sorted(spec['validated'])), refined['log']['raw_lengths'][0], spec['struct_size']))
        elif kind == 'remote_records' and refined.get('verified'):
            # face-library long-connection GETs (block hook): start map + record layout, read by the block module
            spec = dict(refined['spec'])
            records[number] = spec
            row.update(shape={'sdk': number}, checks=_digests(refined['checks']), boundaries=refined['boundaries'],
                       request=refined['request']['packets'][0], statuses=refined['log']['statuses'],
                       spec_sha256=hashlib.sha256(repr(spec).encode()).hexdigest())
            bitmap = spec.get('start_bitmap')
            if refined.get('evidence'):  # the hook states what it measured
                evidence = refined['evidence']
            elif 'send' in spec:
                send = spec['send']
                rlog = refined['log']
                evidence = ('long-connection SET (NET_DVR_StartRemoteConfig, start command 0x%x): %d-byte start structure -> %d-byte request '
                            'tail equal to the SDK on 5 synthetic structures; NET_DVR_SendRemoteConfig (data type 3, the %d-byte structure, '
                            'buffers read through its pointers: %s) -> data packet equal to the SDK on %d inputs; refused on both sides: '
                            '%s; status items (BE16 >= %d at 0) -> %d-byte structure equal to the SDK on %d items; the whole exchange '
                            '(start, ACK, data, status item, end block) gives the data callback and status 1000 as natively; statuses '
                            '1000/1002/23 as the generic survey' % (
                                spec['wire'], spec['in_size'], spec['start_tail_size'], send['size'],
                                ', '.join('length LE32 at %d, up to %d bytes' % (b['len_in'], b['max']) for b in send['buffers']),
                                len(rlog['send_checks']), ', '.join(b['input'] for b in refined['boundaries']),
                                spec['status']['frame_min'], spec['status']['struct_size'], len(refined['checks']) - len(rlog['send_checks'])))
            elif 'view' in spec:
                rlog = refined['log']
                evidence = ('long connection (NET_DVR_StartRemoteConfig, start command 0x%x): %d-byte start structure -> %d-byte request '
                            'tail equal to the SDK on 5 synthetic structures; the SDK delivers the structure through GetNextRemoteConfig only '
                            'with an output buffer of at most %d bytes; item = %d-byte head (learned view; first word accepted per byte: %s) '
                            'then the buffers (%s) -> %d-byte structure (pointers to an SDK copy of the buffers) equal to the SDK on %d items, '
                            'pointer fields compared as 0 and the buffers read through them; refused on both sides: %s; head byte(s) %s held '
                            'at the measured value; two blocks in order; end block 1000 (26: %s); one item per block' % (
                                spec['wire'], spec['in_size'], spec['start_tail_size'], spec['struct_size'], spec['data_at'],
                                ', '.join('%s: %d values' % (k, v) for k, v in sorted(rlog['first_word_tables'].items())),
                                ', '.join('%s %s, up to %d bytes' % (b['len'][0], b['len'][1:], b['max']) for b in spec['buffers']),
                                spec['struct_size'], len(refined['checks']), ', '.join(b['input'] for b in refined['boundaries']),
                                ', '.join(sorted(spec.get('held', {}))), rlog['ends']['end26']))
            else:
                evidence = ('long connection (NET_DVR_StartRemoteConfig, start command 0x%x): %d-byte start structure -> %d-byte request '
                            'tail equal to the SDK on 5 synthetic structures%s; item = 228-byte head (byte %d nonzero, 32 bytes at 4 copied, '
                            'BE32 buffer lengths) then the buffers from byte %d (%s) -> %d-byte structure (LE32 lengths, pointers to copies '
                            'of the buffers) equal to the SDK on %d synthetic items, pointer fields compared as 0 and the buffers read '
                            'through them; refusals equal on %d edge items (byte %d zero, a length over its maximum, item shorter than head '
                            '+ buffers); the SDK also accepts items up to 4 bytes shorter and reads past them: refused natively; statuses '
                            '1000/1002/23 as the generic survey; one item per block' % (
                                spec['wire'], spec['in_size'], spec['start_tail_size'],
                                ('; the LE32 at %d (0..%d, larger refused with 17) sets bit max(v, 1) - 1 of the %d-byte bitmap at tail '
                                 '%d, equal on %d values' % (bitmap['source'], bitmap['max'], bitmap['size'], bitmap['tail'],
                                                             len(refined['log']['start_bitmap_checks']))) if bitmap else '',
                                spec['nonzero_at'], spec['data_at'],
                                ', '.join('BE32 at %d, up to %d bytes' % (b['len_at'], b['max']) for b in spec['buffers']),
                                spec['struct_size'], len(refined['checks']), len(refined['boundaries']), spec['nonzero_at']))
        elif kind == 'login_info' and refined.get('verified'):
            bodies = dict(login_bodies())
            row['logins'] = []
            for item in refined['rows']:
                body = bodies[item['login']]
                if hashlib.sha256(body).hexdigest() != item['body_sha256']:
                    raise SystemExit('login body changed: ' + item['login'])
                row['logins'].append({'login': item['login'], 'body': body.hex(), 'calls': item['calls'], 'requests': item['requests']})
            evidence = ('answered locally without any request: NET_DVR_DEVICEINFO_V40 (344 bytes) equal to '
                        'camera_native_session_api.device_info_v40 of the login reply body on 3 logins, any channel; dwOutBufferSize 0 -> 17, '
                        'any other size writes all 344 bytes; lpBytesReturned untouched (camera_native_fn_getset.dev_login_ret_info)')
        row['log'] = refined.get('log')
        if evidence is None:
            blocker = BLOCKERS.get(name) or 'bench result %s; not reproduced byte for byte' % base.get('result')
            if refined.get('cond'):
                row['cond'] = {'verified': refined['cond']['verified'], 'checks': _digests(refined['cond']['checks'])}
        fixture[name] = row
        coverage.append({'name': name, 'kind': 'command', 'status': 'sdk_compared' if evidence else 'not_done', 'module': MODULE_NAME,
                         'evidence': ((evidence + '; ' + SECRET_NOTE) if evidence and bulk.secret_bearing(name) else evidence)
                         or 'original SDK queried on the loopback bench only', **({'blocker': blocker} if blocker else {})})
    for number, spec in sets.items():
        pair = spec.get('inverse_get')
        if pair in USER_LISTS and [tuple(x) for x in gets[pair]['view']] != [tuple(x) for x in user_list_view(pair, USER_LIST_ABI[pair])]:
            raise SystemExit('%s: the paired GET view is not the measured one: nothing written.' % spec['name'])
    coverage.sort(key=lambda item: TARGETS.index(item['name']))
    out = ['# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception',
           '"""GENERATED by %s generate from the capture journal. Do not edit by hand.' % GENERATOR,
           '', 'Specs in the camera_native_bulk_config layout form (segments as in camera_native_fn_getset.apply); only',
           'rows whose every check matched the original SDK byte for byte on the loopback bench.', '"""', '', 'GETS = {']
    out += ['    %d: %r,' % (k, v) for k, v in sorted(gets.items())] + ['}', '', 'SETS = {']
    out += ['    %d: %r,' % (k, v) for k, v in sorted(sets.items())] + ['}', '', 'STD_TABLES = {']
    out += ['    %d: %r,' % (k, v) for k, v in sorted(stds.items())] + ['}', '']
    if remotes:
        # long-connection GETs (camera_native_bulk_remote layout form), read by the block module
        out += ['REMOTES = {'] + ['    %d: %r,' % (k, v) for k, v in sorted(remotes.items())] + ['}', '']
    if records:
        # face-library long-connection GETs (record layout), read by the block module
        out += ['RECORDS = {'] + ['    %d: %r,' % (k, v) for k, v in sorted(records.items())] + ['}', '']
    data = {'reference_sdk': 'HCNetSDK V6.1.9.4', 'loopback_peer_only': True, 'synthetic_only': True,
            'check_seeds': CHECK_SEEDS, 'rows': fixture}
    write_all([(LAYOUTS, '\n'.join(out)), (FIXTURE, json.dumps(data, indent=1, sort_keys=True) + '\n'),
               (COVERAGE, json.dumps(coverage, indent=1, ensure_ascii=False) + '\n')])
    print('gets', sorted(gets), 'sets', sorted(sets), 'stds', sorted(stds), 'remotes', sorted(remotes), 'records', sorted(records))
    print('sdk_compared', sum(1 for c in coverage if c['status'] == 'sdk_compared'), 'of', len(coverage))
    return 0


_REFUSED = ('every bulk shape refused locally with 17 (GetDVRConfig 4..64 KiB, GetDeviceConfig condition 0..2048 x output 4..16 KiB, '
            'Get/SetSTDConfig condition 0..1024 in both data types, StartRemoteConfig, GetDeviceStatus)')
_USER_LIST = ('GetDVRConfig sends 0x110030 (the GET_USERCFG_V30 request), accepts the 7,812-byte reply and writes a %s-byte structure; '
              'about 47,000 cells differ from the learned view on random bodies; flipping each of the 7,812 wire bytes leaves about '
              '42,000 of them fed by several wire bytes (rights and channels expanded from bitmaps into arrays) and only table/copy '
              'cells otherwise: the expansion was not modelled, so the view is not reproduced (the user names and passwords inside are '
              'the XOR-ed fields of GET_USERCFG_V30); round 8: with the bitmap_lists detector of the bulk codec (reused read-only) 32 '
              'index lists are found, but about 57,000 cells still differ on random bodies: the user arrays are not modelled')
BLOCKERS = {
    'NET_DVR_GET_USERCFG_V40': _USER_LIST % '536,584',
    'NET_DVR_GET_USERCFG_V50': _USER_LIST % '536,584',
    'NET_DVR_GET_USERCFG_V51': _USER_LIST % '632,584',
    'NET_DVR_GET_USERCFG_V52': _REFUSED + '; no request found',
    'NET_DVR_SET_USERCFG_V52': _REFUSED + '; no request found',
    'NET_DVR_GET_SINGLE_SECURITY_QUESTION_CFG': _REFUSED + '; no request found',
    'NET_DVR_SET_SINGLE_SECURITY_QUESTION_CFG': _REFUSED + '; no request found',
    'NET_DVR_SET_USERCFG_V30': ('round 8: SetDVRConfig with the 25,348-byte NET_DVR_USER_V30 answers at once (the earlier timeout came '
                                'from the bulk survey scan, not from the SDK): request 0x110031, 7,812-byte tail; index patterns and the '
                                'cell repair reproduce the 32 rights words, but 2,048 cells (64 per user, the user name and password '
                                'fields: XOR with a string rule) still differ on random structures: not generated'),
    'NET_DVR_SET_USERCFG_V40': 'SetDVRConfig sends 0x110031 with a 7,812-byte tail (user names XOR-ed with 73 8B 55 44) but the SDK '
                               'refused the index patterns (validated bytes): serialization not learned',
    'NET_DVR_SET_USERCFG_V50': 'SetDVRConfig sends 0x110031 (same form as SET_USERCFG_V40) but the SDK refused the index patterns: '
                               'serialization not learned',
    'NET_DVR_SET_USERCFG_V51': 'SetDVRConfig sends 0x110031 (same form as SET_USERCFG_V40) but the SDK refused the index patterns: '
                               'serialization not learned',
    'NET_DVR_GET_SECURITY_CFG': 'GetDVRConfig sends 0x2000b, and after a bare ACK falls back to 0x113043 (status 13 on the first -> 23, '
                                'status 2 -> 2); replies to 0x113043 of 0..256 bytes -> 6, 300 bytes and more -> 43, with every size word '
                                '(none, BE32, BE16, BE32-4): no accepted length for random content (the expected length depends on the content)',
    'NET_DVR_GET_FUZZY_UPGRADE': 'reply boundary 365 bytes: error 6 below, 43 above, with every size word and single-byte change of the '
                                 'first 40 bytes (bulk capture): content validated beyond the scan',
    'NET_DVR_GET_CURRENT_VALID_PORT': 'GetDVRConfig sends 0x110000 (NETCFG_V30, 492-byte reply) and then 0x11610d; replies to 0x11610d of '
                                      '0..1,112 bytes (zero and random content, none/BE32 size word) -> FALSE with error 0, 1,113 and more -> 43; '
                                      'status 0 -> 9, 2 -> 2, 13 -> 23: the accepted content was not found',
    'NET_DVR_GET_CLOUDSTORAGE_CFG': 'GetDeviceConfig (condition 72, output 508, request 0x113439) accepts replies of 0..256 bytes and returns '
                                    'TRUE, but the 508-byte structure stays all zero for every body (random or zero, none/BE32 size word); '
                                    '500 bytes and more -> 43: the reply content never reaches the structure (another reply form)',
    'NET_DVR_GET_IPADDR_FILTERCFG_V50': 'GetDeviceConfig with an empty condition accepts a 1,048-byte reply but ignores dwOutBufferSize and '
                                        'leaves bytes unwritten inside the extent it writes (two output fills): no stable structure to reproduce',
    'NET_DVR_SET_IPADDR_FILTERCFG_V50': 'SetDeviceConfig accepted only with a 4-byte structure, then serializes 1,052 bytes read beyond it '
                                        '(input size unchecked): the structure the SDK reads was not delimited; serialization not reproduced',
    'NET_DVR_GET_USER_RIGHT_CFG': 'condition -> request tail reproduced (BE32 1, then the 80-byte condition with the user-name field '
                                  'XOR-ed with 73 8B 55 44; equal on 12 random conditions), but no reply was accepted: 156 bytes -> FALSE '
                                  'with error 0 (152 -> 6, 160 -> 43) for zero, random and every single-byte change of the first 40 bytes '
                                  'on three bases, and status DWORD sweeps at offsets 0/4/8',
}


ISAPI_NOTE = ('; round 8: on the ISAPI login mode (loopback HTTP fake) Get/SetDVRConfig and Get/SetDeviceConfig with sizes 0..4096 '
              '(step 4) answered 17 or 23 and sent no HTTP request')
for _name in ('NET_DVR_GET_USERCFG_V52', 'NET_DVR_SET_USERCFG_V52', 'NET_DVR_GET_SINGLE_SECURITY_QUESTION_CFG',
              'NET_DVR_SET_SINGLE_SECURITY_QUESTION_CFG', 'NET_DVR_GET_SECURITY_CFG', 'NET_DVR_GET_FUZZY_UPGRADE',
              'NET_DVR_GET_CURRENT_VALID_PORT', 'NET_DVR_GET_CLOUDSTORAGE_CFG'):
    BLOCKERS[_name] += ISAPI_NOTE


PLAUSIBLE_NOTE = ('; round 9: replies of every length 4..1,196 (step 4, none/BE32 size word) with plausible content (all 0x01, BE32 1, '
                  'BE16 8000, random values 0..3) were refused the same way')
BLOCKERS['NET_DVR_GET_SECURITY_CFG'] += PLAUSIBLE_NOTE
BLOCKERS['NET_DVR_GET_CLOUDSTORAGE_CFG'] += ('; round 9: plausible content (all 0x01, BE32 1, BE16 8000, random 0..3) of 4..256 bytes: the '
                                             'structure still stays all zero')
BLOCKERS['NET_DVR_GET_FUZZY_UPGRADE'] += ('; round 9: replies of every length 4..799 with zero, 0x01, BE32 1 and random 0..3 content, '
                                          'none/BE32 size word: only 6 or 43')
# round 9 bis (2026-11-30): the GET_PLAYPLAN_TEMPLATE lever (dwOutBufferSize 1 MiB, eight random
# seeds per length, then the validated-byte bisection) on the GETs still open
_R9B = '; round 9 bis: '
BLOCKERS['NET_DVR_GET_SECURITY_CFG'] += (_R9B + 'dwOutBufferSize 1 MiB and 8 random seeds per length (none/BE32 size word) for every '
                                         'length 4..1,399 of the 0x113043 reply: 6 up to 260 bytes, 43 from 261, none accepted')
BLOCKERS['NET_DVR_GET_FUZZY_UPGRADE'] += (_R9B + 'dwOutBufferSize 1 MiB and 8 random seeds per length 4..1,023 (none/BE32 size '
                                          'word): 6 below 365, 43 from 365, none accepted')
BLOCKERS['NET_DVR_GET_CLOUDSTORAGE_CFG'] += (_R9B + 'output 64 KiB, 1 MiB or 4 MiB -> 17 locally (the SDK wants exactly 508); 8 random '
                                             'seeds per length 4..256 (none/BE32): the structure still stays all zero; 500 and more -> 43')
BLOCKERS['NET_DVR_GET_USER_RIGHT_CFG'] += (_R9B + 'output 64 KiB, 1 MiB or 4 MiB -> 17 locally (exactly 152 required); 64 random seeds '
                                           'per length 140..171 (none/BE32): 156 bytes -> FALSE with error 0, shorter -> 6, longer -> 43')
for _name in ('NET_DVR_GET_USERCFG_V52', 'NET_DVR_GET_SINGLE_SECURITY_QUESTION_CFG'):
    BLOCKERS[_name] += (_R9B + 'GetDVRConfig and GetDeviceConfig (conditions 0, 4, 72, 80, 512 bytes) with output 64 KiB, 1 MiB and '
                        '4 MiB: 17 locally, nothing sent')
for _name in ('NET_DVR_GET_USERCFG_V52', 'NET_DVR_SET_USERCFG_V52', 'NET_DVR_GET_SINGLE_SECURITY_QUESTION_CFG',
              'NET_DVR_SET_SINGLE_SECURITY_QUESTION_CFG'):
    BLOCKERS[_name] += ('; round 9 bis: also 17 with nothing sent under the multiply, complement and all-zero login reply bodies '
                        '(sizes 4..64 KiB, conditions 0..128): no login capability bit unlocks them')
    # round 10 (2026-11-30): every single bit of the second login reply (bytes 4..251) flipped alone
    BLOCKERS[_name] += ('; round 10: every bit of the second login reply flipped alone (bytes 4..251 on the all-zero body, '
                        'bytes 40..120 also on the multiply body; Get/SetDVRConfig and Get/SetDeviceConfig, sizes 4 KiB, 64 KiB, '
                        '1 MiB): always 17 with nothing sent (byte 73 bit 6 makes the login itself fail with 154)')
_R10 = '; round 10: '
BLOCKERS['NET_DVR_GET_SECURITY_CFG'] += (_R10 + 'at 252..260 bytes, 256 random seeds and 32 typed bodies each (levels 0..3, flags '
                                         '0/1, BE32/LE32 small values) with five size words (none, BE32, LE32, BE16, BE32-4), as '
                                         'the reply to 0x2000b and to the 0x113043 fallback: always 6; reply header words 2 and 4 '
                                         'varied (0/1/2/family; 0, 1, 16, length, length+16, -1, family) on lengths 4..396: 6 or 43')
BLOCKERS['NET_DVR_GET_FUZZY_UPGRADE'] += (_R10 + 'at 360..364 bytes the same 1,920 bodies per length: always 6; reply header '
                                          'words 2 and 4 varied: 6 or 43')
BLOCKERS['NET_DVR_GET_CLOUDSTORAGE_CFG'] += (_R10 + 'dwOutBufferSize 4..2,048 (step 4) with replies of the same length and +4 '
                                             '(none/BE32/LE32 size word, 8 seeds): 17 for every size but 508, where those '
                                             'lengths give 43; reply header words 2 and 4 varied on 4..256 bytes: still all zero')
BLOCKERS['NET_DVR_GET_USER_RIGHT_CFG'] += (_R10 + 'dwOutBufferSize 4..2,048 (step 4) with replies of the same length and +4 '
                                           '(none/BE32/LE32 size word, 8 seeds): 17 for every size but 152 (6 or FALSE with 0); '
                                           'reply header words 2 and 4 varied on 4..396 bytes: 6, 0 or 43, never TRUE')
BLOCKERS['NET_DVR_GET_IPADDR_FILTERCFG_V50'] += (_R9B + 'GetDVRConfig and GetDeviceConfig with output 64 KiB, 1 MiB and 4 MiB: 17 '
                                                 'with every condition size tried (0..512): the larger buffer gives no other shape')
_R11T = '; round 11 ter (2026-12-01): '
_DEVTYPES = ('login reply byte 52 (byDVRType, low byte of wDevType) 0..255 and byte 51 0..255, and wDevType (bytes 66 / 67) '
             'on every value 0..1,023, each high byte with low bytes 0/1/2/3/0x30/0x80/0xFF and the first 200 values of six '
             'equal ranges, one fresh login each: always 17 with nothing sent')
for _name in ('NET_DVR_GET_USERCFG_V52', 'NET_DVR_SET_USERCFG_V52', 'NET_DVR_GET_SINGLE_SECURITY_QUESTION_CFG',
              'NET_DVR_SET_SINGLE_SECURITY_QUESTION_CFG'):
    BLOCKERS[_name] += (_R11T + 'with the input (the SET structure, the GET / SET condition) placed right before a PAGE_NOACCESS page '
                        'and 0 or 4 bytes readable, declared sizes 4..1 MiB, Get/SetDVRConfig and Get/SetDeviceConfig: 17 at once, '
                        'no fault and nothing sent, so the refusal comes before the SDK reads any input; ' + _DEVTYPES +
                        '. EXHAUSTED AT THE BENCH (rounds 1-11 ter, 2026-12-01): refused before any input is read, under every '
                        'login bit and device type tried; a further step needs a real device trace or vendor documentation')
BLOCKERS['NET_DVR_GET_SECURITY_CFG'] += (_R11T + 'at the last length answered 6 (260 bytes) and the first answered 43 (261), every '
                                         'byte of a zero body set alone to every value 1..255 (132,855 replies to the 0x113043 '
                                         'fallback): the outcome never changed, so the SDK decides 6 / 43 on the reply length '
                                         'alone and accepts no length of this one-frame reply. EXHAUSTED AT THE BENCH (rounds 1-11 '
                                         'ter, 2026-12-01): no accepted reply length exists for this form; a further step needs a '
                                         'real device trace or vendor documentation')
BLOCKERS['NET_DVR_GET_FUZZY_UPGRADE'] += (_R11T + 'at the last length answered 6 (364 bytes) and the first answered 43 (365), every '
                                          'byte of a zero body set alone to every value 1..255 (185,895 replies): the outcome never '
                                          'changed, so the SDK decides 6 / 43 on the reply length alone and accepts no length. '
                                          'EXHAUSTED AT THE BENCH (rounds 1-11 ter, 2026-12-01): no accepted reply length exists for '
                                          'this form; a further step needs a real device trace or vendor documentation')
BLOCKERS['NET_DVR_GET_CLOUDSTORAGE_CFG'] += (_R11T + 'with the output filled with 0xEE, every accepted reply (frame status 1, 4..256 '
                                             'bytes: zero, random, all 0x01, the request tail echoed, BE32 / LE32 508 or the length '
                                             'first; also split over two frames) makes the SDK write the 508 bytes, all zero: the reply '
                                             'content is never copied; frame status 0 and 2..64 (and 100, 255, 256, 1000..1002, 65536) '
                                             'give mapped errors without writing. EXHAUSTED AT THE BENCH (rounds 1-11 ter, 2026-12-01): '
                                             'the SDK returns a zeroed structure for every accepted reply; whether a device answers in '
                                             'another form needs a real device trace')


if __name__ == '__main__':
    raise SystemExit(main())
