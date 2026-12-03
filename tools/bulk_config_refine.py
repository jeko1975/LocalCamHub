# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Second-pass learners of tools/bulk_config_capture.py: value-dependent conversions.

NOT part of the runtime package. After the index-pattern map of a GET view or SET
serialization failed its checks, ``refine`` looks at the cells where the SDK output
differs from the native one and explains them with targeted black-box probes:

* bit fields: the bit a structure byte sets is decided by its lowest bit, by
  "nonzero" or by "equal to 1" (chosen on the inputs already compared, no new call);
* IPv4/IPv6 text fields the SDK converts to binary on the wire (source offset found
  on the inputs, confirmed with one probe, byte order measured);
* strings copied up to their NUL with the rest of the field zeroed (field bounds
  found by NUL probes and a binary search);
* single bytes passed through a value table (256-value sweep of the source byte);
* GET floats computed in single precision (wire BE16/BE32 / 10^n).

Every refinement is kept only when the re-check on all inputs improves; the row is
generated only when every compared input matches byte for byte.
"""
from __future__ import annotations
import struct

from localcamhub_app.cameras.hikvision import camera_native_bulk_config as bulk

MAX_TABLE_CELLS = 24
DIVISORS = (1000, 10000, 100, 10, 1000000, 1)


def _mismatch(segments, inputs, actuals, out_size, rules):
    """{label: set(cells)} of compared inputs whose native output differs."""
    found = {}
    for label, data in inputs:
        actual = actuals.get(label)
        if actual is None:
            continue
        try:
            native = bulk.apply(segments, data, out_size, rules)
        except ValueError:
            continue
        cells = {i for i in range(min(len(actual), len(native))) if actual[i] != native[i]}
        if cells:
            found[label] = cells
    return found


def _score(segments, inputs, actuals, out_size, rules):
    return sum(len(v) for v in _mismatch(segments, inputs, actuals, out_size, rules).values())


def _covering(segments, cell):
    for index, segment in enumerate(segments):
        if segment[0] <= cell < segment[0] + segment[1]:
            return index, segment
    return None, None


def _replace(segments, start, length, added):
    """Cut [start, start+length) out of every segment (copies stay copies) and add ``added``."""
    out = []
    end = start + length
    for segment in segments:
        s0, n, kind, origin, step = segment
        e0 = s0 + n
        if e0 <= start or s0 >= end or kind in ('pack', 'bl', 'b1', 'tor'):
            out.append(list(segment)); continue
        if kind not in ('w', 'c', 'x', 'z'):
            if s0 >= start and e0 <= end:
                continue  # fully replaced
            return None
        for lo, hi in ((s0, min(e0, start)), (max(s0, end), e0)):
            if lo < hi:
                if kind in ('w', 'z'):
                    out.append([lo, hi - lo, kind, origin + (lo - s0) * step, step])
                else:
                    out.append([lo, hi - lo, kind, origin, step])
    out.extend([list(item) for item in added])
    return sorted(out, key=lambda s: (s[0], s[2] in ('pack', 'bl', 'b1', 'orw')))


# ------------------------------------------------------------------ bit fields

def _bit_variants(segments):
    """Per-bit forms of the learned bit fields, one per measured semantics."""
    words = [s for s in segments if s[2] in ('wc', 'orw')]
    bits = [s for s in segments if s[2] == 'pack']
    if not words and not bits:
        return []
    variants = []
    if words:
        # Sequential "clear bit n, OR byte << n" per source, both processing orders.
        for kind in ('sbd', 'sba'):
            variants.append(sorted([list(s) if s[2] != 'orw' else [s[0], s[1], kind, s[3], s[4]] for s in segments],
                                   key=lambda s: (s[0], s[2] in ('pack', 'bl', 'b1', 'sbd', 'sba'))))
    for semantic in ('bl', 'pack', 'b1'):
        out = [list(s) for s in segments if s[2] not in ('wc', 'orw', 'pack')]
        consts = {}
        for start, length, _kind, origin, _step in [s for s in segments if s[2] == 'wc']:
            for k, byte in enumerate(origin.to_bytes(length, 'big')):
                consts[start + k] = byte
        flags = []
        for start, length, _kind, origin, step in [s for s in segments if s[2] == 'orw']:
            cell = start + length - 1 - step // 8
            flags.append([cell, 1, semantic, origin, step % 8])
            consts.setdefault(cell, 0)
        for start, _length, _kind, origin, step in bits:
            flags.append([start, 1, semantic, origin, step])
        for cell, value in consts.items():
            out = _replace(out, cell, 1, [[cell, 1, 'or', value, 1]])
            if out is None:
                break
        if out is not None:
            variants.append(sorted(out + flags, key=lambda s: (s[0], s[2] in ('pack', 'bl', 'b1'))))
    return variants


# ------------------------------------------------------------------ IP text

def _v4(data, origin):
    try:
        return bulk.ipv4_text_value(data[origin:origin + bulk.IPV4_FIELD])
    except ValueError:
        return None


def _v6(data, origin):
    try:
        return bulk.ipv6_text_value(data[origin:origin + bulk.IPV6_FIELD])
    except ValueError:
        return None


def _runs(cells):
    runs = []
    for cell in sorted(cells):
        if runs and cell == runs[-1][1] + 1:
            runs[-1][1] = cell
        else:
            runs.append([cell, cell])
    return runs


def ip_text(run, segments, inputs, actuals, mismatch, in_size, fixed):
    """Explain mismatched constant cells as IPv4/IPv6 text converted to binary."""
    added = []
    data_of = dict(inputs)
    cells = set()
    for label, found in mismatch.items():
        cells |= {c for c in found if (_covering(segments, c)[1] or [0, 0, 'x'])[2] in ('c', 'x')}
    tried = set()
    for width, parse, kind in ((4, _v4, 'a4'), (16, _v6, 'a6')):
        for cell in sorted(cells):
            for wire in range(max(0, cell - width + 1), cell + 1):
                if wire in tried:
                    continue
                candidates = None
                for label, found in mismatch.items():
                    actual = actuals[label]
                    if wire + width > len(actual) or not found & set(range(wire, wire + width)):
                        continue
                    target = actual[wire:wire + width]
                    data = data_of[label]
                    here = set()
                    for origin in range(0, in_size - 1):
                        value = parse(data, origin)
                        if value is not None and target in (value, value[::-1]):
                            here.add((origin, 1 if target == value[::-1] and target != value else 0))
                    candidates = here if candidates is None else candidates & here
                if not candidates:
                    continue
                for origin, order in sorted(candidates):
                    probe = bytearray(bulk._fixed(bytes(in_size), fixed))
                    text = b'1.2.3.4' if kind == 'a4' else b'1:2:3:4:5:6:7:8'
                    if origin + len(text) + 1 > in_size:
                        continue
                    probe[origin:origin + len(text) + 1] = text + b'\0'
                    out = run(bytes(probe))
                    value = bytes((1, 2, 3, 4)) if kind == 'a4' else bytes.fromhex('00010002000300040005000600070008')
                    if out is not None and out[wire:wire + width] in (value, value[::-1]):
                        order = 1 if out[wire:wire + width] == value[::-1] else 0
                        added.append([wire, width, kind, origin, order]); tried |= set(range(wire, wire + width))
                        break
                if wire in tried:
                    break
    return added


# ------------------------------------------------------------------ strings

def strings(run, segments, inputs, actuals, mismatch, in_size, fixed, direction):
    """Explain zeroed copy cells as NUL-terminated strings; returns new 'z' segments."""
    data_of = dict(inputs)
    added = []
    done = set()
    for label, found in mismatch.items():
        actual = actuals[label]; data = data_of[label]
        for a, z in _runs(c for c in found if actual[c] == 0):
            if a in done:
                continue
            index, segment = _covering(segments, a)
            if segment is None or segment[2] != 'w' or segment[4] != 1:
                continue
            s0, n, _kind, origin, _step = segment
            src_a = origin + (a - s0)
            nul = [q for q in range(origin, src_a) if data[q] == 0]
            if not nul:
                continue
            base = bytearray(data)
            base[origin:origin + n] = b'A' * n
            base = bulk._fixed(bytes(base), fixed)

            def zeroes(p, cell):
                probe = bytearray(base); probe[p] = 0
                out = run(bytes(probe))
                return None if out is None else out[cell] == 0
            q = nul[-1]
            cell_after = s0 + (q + 1 - origin)
            if zeroes(q, cell_after) is not True:
                continue
            low, high = origin, q
            while low < high:  # smallest NUL position that still zeroes the cell after q
                middle = (low + high) // 2
                if zeroes(middle, cell_after):
                    high = middle
                else:
                    low = middle + 1
            start = low
            probe = bytearray(base); probe[start] = 0
            out = run(bytes(probe))
            if out is None:
                continue
            end = s0 + (start - origin) + 1
            while end < s0 + n and out[end] == 0:
                end += 1
            first = s0 + (start - origin)
            if end - first < 2:
                continue
            added.append([first, end - first, 'z', start, 1]); done |= set(range(first, end))
    return added


# ------------------------------------------------------------------ value tables

def tables(run, segments, inputs, actuals, mismatch, fixed):
    data_of = dict(inputs)
    added = []; seen = set()
    for label, found in mismatch.items():
        data = data_of[label]
        for cell in sorted(found):
            if cell in seen or len(seen) >= MAX_TABLE_CELLS:
                continue
            _index, segment = _covering(segments, cell)
            if segment is None or segment[2] not in ('w', 't'):
                continue
            source = segment[3] + (cell - segment[0]) * segment[4] if segment[2] == 'w' else segment[3]
            seen.add(cell)
            table = bytearray(256)
            for value in range(256):
                probe = bytearray(data); probe[source] = value
                out = run(bulk._fixed(bytes(probe), fixed))
                if out is None:
                    break
                table[value] = out[cell]
            else:
                if bytes(table) != bytes(range(256)):
                    added.append([cell, 1, 't', source, bytes(table).hex()])
    return added


# ------------------------------------------------------------------ OR tables

BIT_KINDS = ('orw', 'wc', 'pack', 'bl', 'b1', 'or', 'tor', 'sba', 'sbd')
MAX_TOR_SOURCES = 96
MAX_SEARCH_CELLS = 16


def _cells_of(segment):
    return set(range(segment[0], segment[0] + segment[1]))


def _find_sources(run, data, base, cell, limit=8):
    """Structure bytes that change output ``cell`` between ``base`` and ``data``,
    found by bisection on the set of differing bytes (heuristic; the checks decide)."""
    reference = run(base)
    if reference is None:
        return set()
    found = set()
    current = bytearray(base)
    for _ in range(limit):
        target = run(bytes(data))
        now = run(bytes(current))
        if target is None or now is None or target[cell] == now[cell]:
            break
        pool = [k for k in range(len(data)) if data[k] != current[k]]
        while len(pool) > 1:
            half = pool[:len(pool) // 2]
            trial = bytearray(current)
            for k in half:
                trial[k] = data[k]
            out = run(bytes(trial))
            if out is None:
                return found
            pool = half if out[cell] != now[cell] else pool[len(pool) // 2:]
        if not pool:
            break
        found.add(pool[0]); current[pool[0]] = data[pool[0]]
    return found


def or_tables(run, segments, inputs, actuals, mismatch, in_size, fixed):
    """Explain mismatched bit-field cells as an OR of per-source tables: every
    structure byte feeding the cell is swept 0..255 on the zero structure and its
    contribution recorded ('tor': cell |= table[byte]); the cell's zero-structure value
    is kept as constant ('or'). Returns the new segment list or None."""
    data_of = dict(inputs)
    bad = set()
    for found in mismatch.values():
        bad |= found
    words = set()
    sources = set()
    for segment in segments:
        if segment[2] in BIT_KINDS and _cells_of(segment) & bad:
            words |= _cells_of(segment)
    lone = sorted(cell for cell in bad - words if (_covering(segments, cell)[1] or [0, 0, 'x'])[2] == 'c')
    words |= set(lone[:MAX_SEARCH_CELLS])  # constants that vary with some byte: sources searched below
    if not words:
        return None
    for segment in segments:
        if segment[2] in BIT_KINDS and _cells_of(segment) & words and segment[2] not in ('or', 'wc'):
            sources.add(segment[3])
    base = bulk._fixed(bytes(in_size), fixed)
    zero = run(base)
    if zero is None:
        return None
    held = set()
    for offset, value in fixed:
        held |= set(range(offset, offset + len(bytes.fromhex(value) if isinstance(value, str) else value)))
    searched = 0
    for label, found in mismatch.items():
        for cell in sorted(found & words):
            covered = [s for s in segments if s[2] in BIT_KINDS and cell in _cells_of(s) and s[2] not in ('or', 'wc')]
            if covered or searched >= MAX_SEARCH_CELLS:
                continue
            searched += 1
            sources |= _find_sources(run, data_of[label], base, cell)
    sources -= held
    if not sources or len(sources) > MAX_TOR_SOURCES:
        return None
    tables = {}
    for source in sorted(sources):
        column = []
        for value in range(256):
            probe = bytearray(base); probe[source] = value
            out = run(bulk._fixed(bytes(probe), fixed))
            if out is None:
                return None
            column.append(out)
        tables[source] = column
    kept = [list(s) for s in segments if not (s[2] in BIT_KINDS and _cells_of(s) & words)]
    for cell in sorted(words):
        kept = _replace(kept, cell, 1, [])
        if kept is None:
            return None
    added = []
    for cell in sorted(words):
        added.append([cell, 1, 'or', zero[cell], 1])
        for source in sorted(tables):
            table = bytes(tables[source][value][cell] for value in range(256))
            if any(v != zero[cell] for v in table):
                added.append([cell, 1, 'tor', source, table.hex()])
    return sorted(kept + added, key=lambda s: (s[0], s[2] in ('pack', 'bl', 'b1', 'orw', 'tor')))


# ------------------------------------------------------------------ GET floats

# Twenty-first pass: the affine search costs (cells x divisors x wire offsets); with tens of
# thousands of unknown cells (GET_USERCFG_V40, 536584-byte structure) it ran for hours.
AFFINE_LIMIT = 2048


def get_floats(patterns, outputs, segments, size):
    """Unmapped 4-byte cells holding float32 = wire BE16/BE32 / D (single or double)."""
    unknown = {s[0] for s in segments if s[2] == 'x'}
    if not unknown:
        return []
    forms = (('g16', '!H', 2), ('g32', '!I', 4), ('g16s', '!h', 2), ('g32s', '!i', 4), ('f16', '!H', 2), ('f32', '!I', 4))
    index = {}
    for divisor in DIVISORS:
        for kind, form, width in forms:
            for k in range(size - width + 1):
                key = tuple(bulk.apply([(0, 4, kind, k, divisor)], p, 4) for p in patterns)
                if len(set(key)) > 1:
                    index.setdefault(key, [0, 4, kind, k, divisor])
    added = []
    for start in range(0, len(outputs[0]) - 3):
        if not {start, start + 1, start + 2, start + 3} & unknown or any(start < a[0] + a[1] and a[0] < start + 4 for a in added):
            continue
        hit = index.get(tuple(o[start:start + 4] for o in outputs))
        if hit is None and len(unknown) <= AFFINE_LIMIT:
            hit = affine_float(patterns, outputs, start, size)
        if hit:
            added.append([start] + hit[1:])
    return added


def affine_float(patterns, outputs, start, size):
    """An unmapped float32 cell = unsigned wire BE32/BE16 / D + offset (GET_CAMERA_SETUPCFG:
    BE32 / 1000 - 360): the offset is read from the first pattern (the coarsest rounding) and
    the candidate is kept only when every pattern's cell is reproduced exactly."""
    for kind, form, width in (('f32a', '!I', 4), ('f16a', '!H', 2)):
        for divisor in DIVISORS:
            for k in range(size - width + 1):
                first = struct.unpack('<f', outputs[0][start:start + 4])[0]
                if first != first or abs(first) == float('inf'):
                    return None
                raw = first - struct.unpack_from(form, patterns[0], k)[0] / divisor
                if raw != raw:
                    continue
                # The coarsest offset that reproduces every pattern (float32 rounding of large
                # values hides small offset errors: an integer offset is tried first).
                for digits in (0, 1, 2, 3):
                    offset = round(raw, digits)
                    if offset == 0:
                        continue
                    segment = (0, 4, kind, k, [divisor, offset])
                    if all(bulk.apply([segment], p, 4) == o[start:start + 4] for p, o in zip(patterns, outputs)):
                        return [0, 4, kind, k, [divisor, float(offset)]]
    return None


# ------------------------------------------------------------------ driver

def refine(run, learned, inputs, direction, in_size, fixed, rounds=4):
    """Try the refinements until every compared input matches. Updates ``learned``
    (segments, unmapped) in place and returns the improved check rows' inputs status."""
    actuals = {label: run(data) for label, data in inputs}
    segments = [list(s) for s in learned['segments']]
    out_size, rules = learned['out_size'], learned['rules']
    best = _score(segments, inputs, actuals, out_size, rules)
    log = []
    for _round in range(rounds):
        if best == 0:
            break
        mismatch = _mismatch(segments, inputs, actuals, out_size, rules)
        improved = False
        if direction == 'set':
            scored = [(_score(variant, inputs, actuals, out_size, rules), index, variant)
                      for index, variant in enumerate(_bit_variants(segments))]
            if scored and min(scored)[0] < best:
                best, _index, segments = min(scored); improved = True; log.append('bits')
            mismatch = _mismatch(segments, inputs, actuals, out_size, rules)
            added = ip_text(run, segments, inputs, actuals, mismatch, in_size, fixed)
            for item in added:
                trial = _replace(segments, item[0], item[1], [item])
                if trial is not None:
                    score = _score(trial, inputs, actuals, out_size, rules)
                    if score <= best:
                        segments, best, improved = trial, score, True; log.append(item[2])
            mismatch = _mismatch(segments, inputs, actuals, out_size, rules)
            if mismatch and 'tor' not in log:
                trial = or_tables(run, segments, inputs, actuals, mismatch, in_size, fixed)
                if trial is not None:
                    score = _score(trial, inputs, actuals, out_size, rules)
                    if score < best:
                        segments, best, improved = trial, score, True; log.append('tor')
        mismatch = _mismatch(segments, inputs, actuals, out_size, rules)
        for item in strings(run, segments, inputs, actuals, mismatch, in_size, fixed, direction):
            trial = _replace(segments, item[0], item[1], [item])
            if trial is not None:
                score = _score(trial, inputs, actuals, out_size, rules)
                if score < best:
                    segments, best, improved = trial, score, True; log.append('z')
        mismatch = _mismatch(segments, inputs, actuals, out_size, rules)
        for item in tables(run, segments, inputs, actuals, mismatch, fixed):
            trial = _replace(segments, item[0], 1, [item])
            if trial is not None:
                score = _score(trial, inputs, actuals, out_size, rules)
                if score < best:
                    segments, best, improved = trial, score, True; log.append('t')
        if not improved:
            break
    learned['segments'] = [list(s) for s in segments]
    learned['unmapped'] = sum(s[1] for s in segments if s[2] == 'x')
    learned['refined'] = log
    return best
