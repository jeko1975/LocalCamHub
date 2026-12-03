# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Owner-run original-SDK capture for every remaining GET/SET configuration identifier.

NOT part of the runtime package and never imported by it. Modes:

    python tools/bulk_config_capture.py capture  --sdk-dir <folder> --journal <dir outside the repo> [--only N,...] [--jobs 4]
    python tools/bulk_config_capture.py generate --journal <dir>   # layouts, fixture, coverage

Targets: every ``configuration_commands`` entry of docs/sdk-api-inventory.json whose
``coverage`` is ``not_done``, except the ``ptz`` family (handled elsewhere).

``capture`` logs the SDK in to the loopback FakeDevice of tools/sdk_oracle.py
(127.0.0.1 only, synthetic login; relay mode is deliberately not offered), one child
process per identifier so that an SDK crash costs only that identifier (the crash is
recorded). For each identifier it finds the call shape the SDK accepts locally:

1. ``dvr``: NET_DVR_GetDVRConfig sends one request (channel 1 and 2 compared) /
   NET_DVR_SetDVRConfig accepts a structure whose dwSize is the size measured by
   tools/config_sdk_capture.py (or the size of the verified GET view);
2. ``device``: NET_DVR_GetDeviceConfig / SetDeviceConfig with dwCount 1 and a
   condition buffer whose size (and first-DWORD dwSize) is scanned 0..2048 step 4,
   channel at offset 4; dwCount 0xFFFFFFFF with no condition is tried too;
3. ``std``: NET_DVR_GetSTDConfig / SetSTDConfig with NET_DVR_STD_CONFIG (public
   layout), condition size scanned 0..1024 step 4, with and without a 64 KiB
   output (input) buffer and an XML buffer.

When a shape makes the SDK send a request, the request form is recorded and, for
``dvr``/``device``, the reply is mapped like tools/maintenance_sdk_capture.py: the one
reply length the SDK accepts (error 6 below, 43 above), its size word (none, BE32
size, BE16 size, BE32 size-4), the minimal output buffer size, and the byte map
wire -> SDK structure learned from index patterns and checked on random bodies and
an all-0xFF body. SETs are learned from SDK structures (the SDK's own view of a
verified GET when available) to the request tail and checked on random, all-0xFF,
dotted-IPv4-text and IPv6-text structures. ``std`` identifiers are recorded with
the ISAPI request the SDK tunnels (command 0x117000..); their XML <-> structure
conversion is not reproduced.

Only tails, sizes, command/family words and header bytes 30:32 are compared: the SDK
sends its client MAC at 24:30 and an auth word the native client does not use.
Rows are written one JSON file per identifier into ``--journal`` (outside the
repository; re-runs skip finished identifiers). ``generate`` writes
camera_native_bulk_config_layouts.py (verified rows only),
test_bulk_config_sdk_fixtures.json (compact: hashes and short vectors) and
docs/coverage/bulk_config.json.
"""
from __future__ import annotations
import argparse
import collections
import concurrent.futures
import ctypes as C
import hashlib
import json
import os
from pathlib import Path
import random
import re
import struct
import subprocess
import sys
import time

ROOT = Path(__file__).resolve().parents[1]
for _path in (ROOT, ROOT / 'tools'):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))
import sdk_oracle as oracle  # noqa: E402
import maintenance_sdk_capture as mcap  # noqa: E402  (read-only reuse of fields/channel_form/infer)
from localcamhub_app.cameras.hikvision import camera_native_bulk_config as bulk  # noqa: E402
import bulk_config_refine as refiner  # noqa: E402

INVENTORY = ROOT / 'docs' / 'sdk-api-inventory.json'
WIRE_MAP = ROOT / 'tests' / 'fixtures' / 'test_config_sdk_wire_map.json'
FIXTURE = ROOT / 'tests' / 'fixtures' / 'test_bulk_config_sdk_fixtures.json'
LAYOUT_MODULE = ROOT / 'localcamhub_app/cameras/hikvision/camera_native_bulk_config_layouts.py'
COVERAGE = ROOT / 'docs' / 'coverage' / 'bulk_config.json'
EXCLUDED_FAMILIES = frozenset({'ptz'})
# PTZ identifiers the PTZ capture left not_done: retried here with the second pass.
PTZ_LEFTOVERS = frozenset({'NET_DVR_GET_PRESET_NAME', 'NET_DVR_GET_PTZLOCKINFO', 'NET_DVR_SET_POSITION',
                           'NET_DVR_SET_PTZABSOLUTEEX', 'NET_DVR_SET_PTZ_NOTIFICATION'})
MAX_BODY = 65536
SEEDS = (1, 2, 3)
OTHER = frozenset((oracle.LOGIN, oracle.LOGOUT))
I32, U32, P = oracle.I32, oracle.U32, C.c_void_p
ALL = 0xFFFFFFFF
UNSET = 0xFFFFFFFF  # lpBytesReturned sentinel: a value the SDK never returns for one structure
OUT_BUFFER = 4 * 1024 * 1024  # output buffers: the SDK may write far beyond dwOutBufferSize
LARGE_OUT = 1024 * 1024  # declared dwOutBufferSize for structures refused with 64 KiB (error 6)
PAD = 65536  # extra bytes after a GetDeviceConfig condition buffer (not declared in dwInBufferSize)
STATUS_BUFFER = 65536


def written_extent(first, second):
    """(extent, holes) of an output written under two fills (0x00 and 0xFF): bytes equal
    in both were written; holes = an unwritten byte inside the extent. Plain Python, so the
    offline tests also run where numpy is not installed (the CI)."""
    same = [i for i, (x, y) in enumerate(zip(first, second)) if x == y]
    if not same:
        return 0, False
    extent = same[-1] + 1
    return extent, len(same) != extent
COND_SCAN = range(0, 2049, 4)
STD_SCAN = range(0, 1025, 4)
TEXT_LIMIT = 512
EXIT_LOGIN_UNAVAILABLE = 3  # capture: the original SDK refused the bench login
EXIT_INCOMPLETE = 4  # generate: the journal does not cover every target
SET_CHECKS = ('random1', 'random2', 'random3', 'ones', 'v4text0', 'v4text4', 'v6text')


class STD(C.Structure):
    """NET_DVR_STD_CONFIG, public layout (open.hikvision.com)."""
    _fields_ = [('lpCondBuffer', P), ('dwCondSize', U32), ('lpInBuffer', P), ('dwInSize', U32),
                ('lpOutBuffer', P), ('dwOutSize', U32), ('lpStatusBuffer', P), ('dwStatusSize', U32),
                ('lpXmlBuffer', P), ('dwXmlSize', U32), ('byDataType', C.c_uint8), ('byRes', C.c_uint8 * 23)]


def implemented_families(args):
    value = getattr(args, 'also_implemented', None)
    return frozenset(value.split(',')) if value else frozenset()


def targets(also_implemented=frozenset()):
    """{name: {'sdk', 'family', 'direction'}} for every remaining identifier, plus the
    ``implemented`` (not SDK-compared) identifiers of the families in ``also_implemented``
    (option --also-implemented: they get an SDK comparison of their own)."""
    data = json.loads(INVENTORY.read_text(encoding='utf-8'))
    found = {}
    for item in data['configuration_commands']:
        if not item.get('reference_identifiers'):
            continue
        extra = item.get('coverage') == 'implemented' and item.get('family') in also_implemented
        if item.get('coverage') != 'not_done' and not extra:
            continue
        if item.get('family') in EXCLUDED_FAMILIES and item['name'] not in PTZ_LEFTOVERS and not extra:
            continue
        direction = 'GET' if re.match(r'NET_DVR_GET', item['name']) or '_GET_' in item['name'] else 'SET'
        found[item['name']] = {'sdk': int(item['reference_identifiers'][0], 0), 'family': item['family'], 'direction': direction}
    return found


# SET structure sizes measured on this bench where no paired GET gives one (fifteenth pass:
# the first SetDVRConfig size, dwSize at the head, that is not refused with 17).
EXTRA_SET_SIZES = {'NET_DVR_SET_LAYOUTCFG': 9912, 'NET_DVR_SET_START_VIDEOAUDIO': 44}


def set_size_hints():
    """dwSize the SDK accepted for each SET (tools/config_sdk_capture.py scan), when any."""
    hints = dict(EXTRA_SET_SIZES)
    if not WIRE_MAP.is_file():
        return hints
    data = json.loads(WIRE_MAP.read_text(encoding='utf-8'))
    hints.update({row['name']: row.get('first_non17_dwSize') for row in data['sets'] if row.get('first_non17_dwSize')})
    return hints


def pair_name(name):
    return name.replace('_SET_', '_GET_', 1)


# ------------------------------------------------------------------ bench calls

class Bench:
    def __init__(self, sdk, device, uid):
        self.sdk, self.device, self.uid = sdk, device, uid
        self.get = sdk.fn('NET_DVR_GetDVRConfig', [I32, U32, I32, P, U32, C.POINTER(U32)], I32)
        self.put = sdk.fn('NET_DVR_SetDVRConfig', [I32, U32, I32, P, U32], I32)
        self.dget = sdk.fn('NET_DVR_GetDeviceConfig', [I32, U32, U32, P, U32, P, P, U32], I32)
        self.dput = sdk.fn('NET_DVR_SetDeviceConfig', [I32, U32, U32, P, U32, P, P, U32], I32)
        self.sget = sdk.fn('NET_DVR_GetSTDConfig', [I32, U32, P], I32)
        self.sput = sdk.fn('NET_DVR_SetSTDConfig', [I32, U32, P], I32)
        self.faults = 0
        self.returned_unset = False  # GetDVRConfig succeeded without writing lpBytesReturned
        self.unwritten_holes = False
        # Output sizes the SDK requires exactly (second pass; MAX_BODY in the first pass).
        self.gout = MAX_BODY
        self.dout = MAX_BODY

    def requests(self, wait=.02):
        """Requests of the call just made. The fake peer records a request before it
        answers, so a request the SDK waited on is already there; the full wait is only
        spent when nothing was recorded yet (a request sent without waiting)."""
        time.sleep(.002)
        found = [packet for packet in self.device.take() if struct.unpack_from('!I', packet, 12)[0] not in OTHER]
        if not found:
            time.sleep(wait)
            found = [packet for packet in self.device.take() if struct.unpack_from('!I', packet, 12)[0] not in OTHER]
        return found

    def reply(self, wire, body, status=1):
        self.device.handlers.clear()
        if wire is not None and body is not None:
            self.device.handlers[wire] = lambda packet, device: oracle.frame(1, status, body)

    def guarded(self, call):
        try:
            ok = bool(call())
        except OSError:
            self.faults += 1
            return False, 'fault'
        return ok, 0 if ok else self.sdk.last_error()

    # dvr
    def read(self, number, channel, body=None, wire=None, status=1):
        """GetDVRConfig. Some identifiers (V40/V50 forms) succeed without writing
        lpBytesReturned: the structure is then the extent of the output buffer the SDK
        wrote, measured with two different fills (bytes equal under both = written; a
        byte left unwritten inside that extent makes the output unusable: empty)."""
        # The output buffer is OUT_BUFFER bytes: the SDK ignores dwOutBufferSize for some
        # structures (USERCFG_V40 writes about 536 KB) and a 64 KiB buffer was overrun.
        self.reply(wire, body, status)
        buffer = C.create_string_buffer(OUT_BUFFER); returned = U32(UNSET)
        ok, error = self.guarded(lambda: self.get(self.uid, number, channel, buffer, self.gout, C.byref(returned)))
        packets = self.requests()
        if not ok or returned.value != UNSET:
            return ok, error, C.string_at(buffer, min(returned.value, OUT_BUFFER)) if ok else b'', packets
        self.returned_unset = True
        other = C.create_string_buffer(b'\xff' * OUT_BUFFER, OUT_BUFFER); again = U32(UNSET)
        ok2, _error = self.guarded(lambda: self.get(self.uid, number, channel, other, self.gout, C.byref(again)))
        self.device.take()  # the repeat's request is not part of this read
        if not ok2 or again.value != UNSET:
            return ok, error, b'', packets
        first = buffer.raw
        extent, holes = written_extent(first, other.raw)
        if holes:
            self.unwritten_holes = True
            return ok, error, b'', packets
        return ok, error, first[:extent], packets

    def write(self, number, channel, abi):
        self.device.handlers.clear()
        buffer = C.create_string_buffer(abi, len(abi))
        ok, error = self.guarded(lambda: self.put(self.uid, number, channel, buffer, len(abi)))
        return ok, error, self.requests()

    # device
    def dread(self, number, count, cond, body=None, wire=None, out_size=None, status=1, fill=0, full=False):
        self.reply(wire, body, status)
        out_size = out_size or self.dout
        cbuf = C.create_string_buffer(cond + bytes(PAD), len(cond) + PAD) if cond is not None else None  # PAD: the SDK may touch bytes past the condition
        st = C.create_string_buffer(b'\xee' * STATUS_BUFFER, STATUS_BUFFER)
        out = C.create_string_buffer(bytes((fill,)) * OUT_BUFFER, OUT_BUFFER) if fill else C.create_string_buffer(OUT_BUFFER)
        ok, error = self.guarded(lambda: self.dget(self.uid, number, count, cbuf, len(cond) if cond is not None else 0, st, out, out_size))
        return ok, error, (out.raw if full else C.string_at(out, MAX_BODY)), st.raw[:4], self.requests()

    def dwrite(self, number, count, cond, abi):
        self.device.handlers.clear()
        cbuf = C.create_string_buffer(cond, max(len(cond), 4)) if cond is not None else None
        st = C.create_string_buffer(b'\xee' * 4096, 4096); param = C.create_string_buffer(abi, max(len(abi), 4))
        ok, error = self.guarded(lambda: self.dput(self.uid, number, count, cbuf, len(cond) if cond is not None else 0, st, param, len(abi)))
        return ok, error, st.raw[:4], self.requests()

    # std
    def std(self, number, cond, size, setting, data_type=0, body=None, wire=None, data_in=None, xml_in=None, status=1):
        """GetSTDConfig/SetSTDConfig. ``data_in``: bytes for lpInBuffer (dwInSize = len);
        ``xml_in``: bytes for lpXmlBuffer (dwXmlSize = len). Returns (ok, error, xml_out, requests)."""
        self.reply(wire, body, status)
        cbuf = C.create_string_buffer(cond, max(len(cond), 4)) if cond else None
        data = C.create_string_buffer(data_in, max(len(data_in), 4)) if data_in is not None else C.create_string_buffer(MAX_BODY)
        st = C.create_string_buffer(4096)
        xml = C.create_string_buffer(xml_in, max(len(xml_in), 4)) if xml_in is not None else C.create_string_buffer(MAX_BODY)
        param = STD(); param.lpCondBuffer = C.cast(cbuf, P) if cbuf else None; param.dwCondSize = len(cond) if cond else 0
        if setting:
            param.lpInBuffer = C.cast(data, P); param.dwInSize = len(data_in) if data_in is not None else (size or 0)
        else:
            param.lpOutBuffer = C.cast(data, P); param.dwOutSize = size or 0
        param.lpStatusBuffer = C.cast(st, P); param.dwStatusSize = 4096
        param.lpXmlBuffer = C.cast(xml, P); param.dwXmlSize = len(xml_in) if xml_in is not None else MAX_BODY
        param.byDataType = data_type
        ok, error = self.guarded(lambda: (self.sput if setting else self.sget)(self.uid, number, C.byref(param)))
        return ok, error, xml.raw, self.requests()


def fields(packet):
    item = oracle.request_fields(packet)
    return {'command': item['command'], 'family': item['family'], 'size': item['size'],
            'channel_be16': item['channel_be16'], 'tail': item['tail'].hex()}


def text_fields(packet):
    """ISAPI tunnel request: header words, then the printable request (truncated)."""
    item = fields(packet); tail = bytes.fromhex(item.pop('tail'))
    item['tail_len'] = len(tail); item['tail_sha256'] = hashlib.sha256(tail).hexdigest()
    item['tail_text'] = tail[:TEXT_LIMIT].decode('latin-1')
    return item


# ------------------------------------------------------------------ learning helpers

def patterns_fixed(size, seed_text, fixed):
    """mcap.index_patterns with bytes fixed at arbitrary offsets (not only a prefix)."""
    low = bytearray(k & 255 for k in range(size)); high = bytearray(((k >> 8) + 0x5a) & 255 for k in range(size))
    rand = bytearray(random.Random(seed_text).randbytes(size))
    return [bulk._fixed(item, fixed) for item in (low, high, rand)]


DIVISORS = (1000, 10000, 100, 10, 1000000, 1)


def _f32(value):
    return struct.unpack('<f', struct.pack('<f', value))[0]


def _cells(segments, kinds):
    """{cell: constant value or None} of the output cells covered by segments of ``kinds``."""
    found = {}
    for start, length, kind, origin, _step in segments:
        if kind in kinds:
            for cell in range(start, start + length):
                found[cell] = origin if kind == 'c' else None
    return found


def _rebuild(segments, added):
    """Replace the 'x'/'c' cells covered by ``added`` segments (splitting constant runs)."""
    covered = set()
    for item in added:
        covered |= set(range(item[0], item[0] + item[1]))
    kept = []
    for segment in segments:
        start, length, kind, origin, step = segment
        cells = set(range(start, start + length))
        if not cells & covered:
            kept.append(tuple(segment)); continue
        if kind not in ('c', 'x'):
            return None  # a copied byte would be overwritten: refuse the refinement
        run = None
        for cell in range(start, start + length):
            if cell in covered:
                run = None; continue
            if run is None:
                run = [cell, 1, kind, origin, step]; kept.append(run)
            else:
                run[1] += 1
    return sorted(tuple(item) for item in kept + list(added))


def refine_get(run, patterns, outputs, segments, size, fixed):
    """Explain unmapped output cells of a GET view: float32 = BE16/BE32 wire value / D,
    and single bytes holding one wire bit (bit-index patterns). Returns new segments."""
    unknown = sorted(start for start, _l, kind, _o, _s in segments if kind == 'x')
    binary = {cell for cell, value in _cells(segments, ('c', 'x')).items() if value in (None, 0, 1)}
    if not binary:
        return segments
    keys16 = {}; keys32 = {}
    for k in range(size - 1):
        keys16.setdefault(tuple(struct.unpack_from('!H', p, k)[0] for p in patterns), k)
    for k in range(size - 3):
        keys32.setdefault(tuple(struct.unpack_from('!I', p, k)[0] for p in patterns), k)
    explained = {}; free = set(unknown)
    for start in range(0, len(outputs[0]) - 3, 4):
        word = set(range(start, start + 4))
        if len(word & free) < 2:
            continue
        values = [struct.unpack_from('<f', o, start)[0] for o in outputs]
        if not all(v == v and abs(v) < 1e10 for v in values):
            continue
        for divisor in DIVISORS:
            scaled = [round(v * divisor) for v in values]
            if not all(_f32(n / divisor) == v for n, v in zip(scaled, values)):
                continue
            k = keys16.get(tuple(scaled)) if all(0 <= n < 65536 for n in scaled) else None
            kind = 'f16'
            if k is None:
                k = keys32.get(tuple(scaled)) if all(0 <= n < 2 ** 32 for n in scaled) else None
                kind = 'f32'
            if k is not None:
                explained[start] = (start, 4, kind, k, divisor); free -= word; break
    free |= binary - set(cell for item in explained.values() for cell in range(item[0], item[0] + item[1]))
    if free:
        nbits = max(1, (size * 8 - 1).bit_length()); bit_outputs = []
        for complement in (0, 1):
            for b in range(nbits):
                data = bytearray(size)
                for k in range(size):
                    value = 0
                    for j in range(8):
                        value |= (((8 * k + j) >> b & 1) ^ complement) << j
                    data[k] = value
                out = run(bulk._fixed(bytes(data), fixed))
                if out is None or len(out) != len(outputs[0]):
                    bit_outputs = None; break
                bit_outputs.append(out)
            if bit_outputs is None:
                break
        if bit_outputs:
            for cell in sorted(free):
                seen = [o[cell] for o in bit_outputs]
                if any(v not in (0, 1) for v in seen):
                    continue
                q = sum(v << b for b, v in enumerate(seen[:nbits]))
                if q < size * 8 and all(v == 1 - w for v, w in zip(seen[nbits:], seen[:nbits])):
                    explained[cell] = (cell, 1, 'bit', q >> 3, q & 7); free.discard(cell)
    if not explained:
        return segments
    return _rebuild(segments, list(explained.values())) or segments


def refine_set(run, patterns, outputs, segments, size, fixed):
    """Explain unmapped wire cells of a SET serialization. Returns (segments, alternates).

    Floats: wire BE16 = float32 * D (rounding or truncation, decided by the checks).
    Bit fields: structure bytes OR-ed into a BE word with a shift (``word |= byte << n``,
    width 4 first, then 2) or packed as one bit per nonzero byte; the checks pick the
    variant that the SDK reproduces on every input.
    """
    unknown = sorted(start for start, _l, kind, _o, _s in segments if kind == 'x')
    constants = set(_cells(segments, ('c',)))
    if not unknown and not constants:
        return segments, []
    held = set()
    for offset, value in fixed:
        held |= set(range(offset, offset + len(bytes.fromhex(value) if isinstance(value, str) else value)))
    out_size = len(outputs[0]); free = set(unknown); floats = []
    pool = free | constants
    for divisor in DIVISORS:
        if len(pool) < 2:
            break
        probes = []
        for shift in (1, 3):
            data = bytearray(size)
            for o in range(0, size - 3, 4):
                if not held & set(range(o, o + 4)):
                    struct.pack_into('<f', data, o, (o // 4 + shift) / divisor)
            out = run(bulk._fixed(bytes(data), fixed))
            probes.append(out if out is not None and len(out) == out_size else None)
        if None in probes:
            continue
        for start in range(out_size - 1):
            if not {start, start + 1} <= pool:
                continue
            first, second = (struct.unpack_from('!H', p, start)[0] for p in probes)
            o = (first - 1) * 4
            if first >= 1 and second == first + 2 and 0 <= o <= size - 4 and not held & set(range(o, o + 4)):
                floats.append((start, 2, 'f16r', o, divisor)); free -= {start, start + 1}; pool -= {start, start + 1}
    # Fields whose SDK range is small (e.g. normalized coordinates) give zero for the
    # offset-encoding probes above at large offsets: small probe values, the offset
    # recovered from its residues modulo 997 and 991 (Chinese remainder).
    for divisor in DIVISORS:
        if len(pool) < 2 or size // 4 >= 997 * 991:
            break
        probes = {}
        for modulus in (997, 991):
            for shift in (1, 3):
                data = bytearray(size)
                for o in range(0, size - 3, 4):
                    if not held & set(range(o, o + 4)):
                        struct.pack_into('<f', data, o, ((o // 4) % modulus + shift) / divisor)
                out = run(bulk._fixed(bytes(data), fixed))
                probes[(modulus, shift)] = out if out is not None and len(out) == out_size else None
        if None in probes.values():
            continue
        for start in range(out_size - 1):
            if not {start, start + 1} <= pool:
                continue
            values = {key: struct.unpack_from('!H', p, start)[0] for key, p in probes.items()}
            a, b = values[(997, 1)] - 1, values[(991, 1)] - 1
            if a < 0 or b < 0 or values[(997, 3)] != a + 3 or values[(991, 3)] != b + 3 or a >= 997 or b >= 991:
                continue
            word = next((k for k in range(a, size // 4 + 1, 997) if k % 991 == b), None)
            o = None if word is None else word * 4
            if o is not None and 0 <= o <= size - 4 and not held & set(range(o, o + 4)):
                floats.append((start, 2, 'f16r', o, divisor)); free -= {start, start + 1}; pool -= {start, start + 1}
    for index, (start, _n, _kind, o, divisor) in enumerate(floats):
        # BE32 words: a small probe only fills the low half. One probe with a value
        # above 65535 tells a 32-bit field (upper half = the value's high word).
        if start < 2 or not {start - 2, start - 1} <= pool:
            continue
        data = bytearray(size); struct.pack_into('<f', data, o, 70000.25 / divisor)
        out = run(bulk._fixed(bytes(data), fixed))
        if out is not None and len(out) == out_size and struct.unpack_from('!I', out, start - 2)[0] in (70000, 70001):
            floats[index] = (start - 2, 4, 'f32t', o, divisor); pool -= {start - 2, start - 1}; free -= {start - 2, start - 1}
    decoded = []
    if pool:
        nbits = max(1, (size - 1).bit_length()); bit_outputs = []
        for complement in (0, 1):
            for b in range(nbits):
                data = bytes(((o >> b) & 1) ^ complement for o in range(size))
                out = run(bulk._fixed(data, fixed))
                if out is None or len(out) != out_size:
                    bit_outputs = None; break
                bit_outputs.append(out)
            if bit_outputs is None:
                break
        for cell in sorted(pool) if bit_outputs else ():
            for j in range(8):
                seen = [(o[cell] >> j) & 1 for o in bit_outputs]
                if len(set(seen)) == 1:
                    continue
                o = sum(v << b for b, v in enumerate(seen[:nbits]))
                if o < size and o not in held and all(v == 1 - w for v, w in zip(seen[nbits:], seen[:nbits])):
                    decoded.append((cell, j, o))
    if not floats and not decoded:
        return segments, []
    zero = run(bulk._fixed(bytes(size), fixed))
    variants = []
    for width in (4, 2):
        words = sorted({cell - cell % width for cell, _j, _o in decoded})
        cells = {w + k for w in words for k in range(width)}
        if not cells <= pool or zero is None:
            continue
        added = [(w, width, 'wc', int.from_bytes(zero[w:w + width], 'big'), 0) for w in words]
        added += [(cell - cell % width, width, 'orw', o, 8 * (width - 1 - cell % width) + j) for cell, j, o in decoded]
        variants.append(_rebuild(segments, floats + added))
    if zero is not None:
        cells = sorted({cell for cell, _j, _o in decoded})
        added = [(cell, 1, 'or', zero[cell] & ~sum(1 << j for c, j, _o in decoded if c == cell) & 255, 1) for cell in cells]
        added += [(cell, 1, 'pack', o, j) for cell, j, o in decoded]
        variants.append(_rebuild(segments, floats + added))
    variants = [item for item in variants if item]
    if not variants:
        return segments, []
    return variants[0], variants[1:]


def merge_copies(segments):
    """Join adjacent step-1 copies whose sources are contiguous into one segment (a string
    field split by the random pattern's NUL becomes one copy again)."""
    out = []
    for segment in sorted((list(s) for s in segments), key=lambda s: s[0]):
        last = out[-1] if out else None
        if last and segment[2] == last[2] == 'w' and segment[4] == last[4] == 1 and \
                segment[0] == last[0] + last[1] and segment[3] == last[3] + last[1]:
            last[1] += segment[1]; continue
        out.append(segment)
    return [tuple(s) for s in out]


def provisional_copies(patterns, outputs, segments, size):
    """Unmapped cells that the two index patterns decode to one source byte, where the
    random pattern gave that byte or zero (a NUL-terminated string cut by a random
    NUL): mapped as copies so that the string learner of the second pass can find the
    field. Never generated unless the checks then match the SDK on every input."""
    low, high, rand = patterns
    added = []
    for start, length, kind, _o, _s in segments:
        if kind != 'x':
            continue
        for cell in range(start, start + length):
            lo, hi = outputs[0][cell], outputs[1][cell]
            k = lo + 256 * ((hi - 0x5a) & 255)
            if k < size and low[k] == lo and high[k] == hi and outputs[2][cell] in (rand[k], 0):
                added.append((cell, 1, 'w', k, 1))
    if not added:
        return segments
    rebuilt = _rebuild(segments, added)
    return merge_copies(rebuilt) if rebuilt else segments


VALIDATED_LIMIT = 64
VALIDATED_SIZE_LIMIT = 8192


def find_validated(run, base, size, held=(), limit=VALIDATED_LIMIT):
    """Bytes of ``base`` (an input the SDK accepts) whose value the SDK validates: each byte
    set to 0, 0xFF and a flipped value; a byte for which any of them is refused is then
    swept 0..255. Returns ({offset: '0'/'1' x 256}, {offset: [output or None] x 256}) or
    None when more than ``limit`` bytes are validated."""
    if size > VALIDATED_SIZE_LIMIT or run(base) is None:
        return None
    held = set(held); suspects = []
    for k in range(size):
        if k in held:
            continue
        for value in (0, 0xff, base[k] ^ 0x80):
            data = bytearray(base); data[k] = value
            if run(bytes(data)) is None:
                suspects.append(k); break
        if len(suspects) > limit:
            return None
    tables, sweeps = {}, {}
    for k in suspects:
        outputs = []
        for value in range(256):
            data = bytearray(base); data[k] = value
            outputs.append(run(bytes(data)))
        tables[k] = ''.join('1' if out is not None else '0' for out in outputs); sweeps[k] = outputs
    return tables, sweeps


def validated_cells(segments, sweeps, base):
    """Output cells that follow one validated byte: one 256-entry table per cell from the
    acceptance sweep (rejected values never reach the output: they are refused). None
    when a cell follows two validated bytes."""
    owner = {}
    for k, outputs in sweeps.items():
        accepted = [out for out in outputs if out is not None]
        for cell in range(len(accepted[0])):
            if len({out[cell] for out in accepted}) > 1:
                owner.setdefault(cell, []).append(k)
    for cell, sources in sorted(owner.items()):
        if len(sources) != 1:
            return None
        k = sources[0]; outputs = sweeps[k]; fallback = outputs[base[k]]
        table = bytes((out if out is not None else fallback)[cell] for out in outputs)
        segments = refiner._replace([list(x) for x in segments], cell, 1, [[cell, 1, 't', k, table.hex()]])
        if segments is None:
            return None
    return segments


def learn_validated(run, size, fixed, seed_text, base, direction='get'):
    """learn() for inputs the SDK validates: the validated bytes are held at the accepted
    ``base`` values in every pattern, and the output cells they feed are mapped from the
    acceptance sweep. Returns (learned, validated tables, extra fixed bytes)."""
    held = set()
    for offset, value in fixed:
        held |= set(range(offset, offset + len(bytes.fromhex(value) if isinstance(value, str) else value)))
    base = bulk._fixed(base, fixed)
    found = find_validated(run, base, size, held)
    if not found or not found[0]:
        return {'result': 'pattern_rejected', 'validated': 'too_many_or_base_refused' if found is None else 'none_found'}, {}, []
    tables, sweeps = found
    extra = [(k, bytes((base[k],)).hex()) for k in sorted(tables)]
    learned = learn(run, size, fixed + extra, seed_text, direction)
    if learned['result'] == 'learned':
        mapped = validated_cells(learned['segments'], sweeps, base)
        if mapped is not None:
            learned['segments'] = [list(x) for x in mapped]
            learned['unmapped'] = sum(x[1] for x in mapped if x[2] == 'x')
    return learned, tables, extra


QUIET = {'on': False}


SEEDED = 8


def seeded_body(number, size, header, seed):
    body = bytearray(random.Random('seeded:%d:%d:%d' % (number, size, seed)).randbytes(size))
    prefix = bulk.header_bytes(header, size) if header != 'none' else b''
    body[:len(prefix)] = prefix
    return bytes(body)


def seeded_size(bench, number, wire, boundary, accepts=None):
    """Longest length below ``boundary`` with a random body the SDK accepts (``accepts``:
    another reader than GetDVRConfig, e.g. the device path)."""
    def default(body):
        ok, _error, abi, _ = bench.read(number, 1, body, wire)
        return ok and bool(abi)
    accepts = accepts or default
    for size in range(boundary - 1, max(0, boundary - 9), -1):
        for header in ('none', 'u32'):
            for seed in range(SEEDED):
                if accepts(seeded_body(number, size, header, seed)):
                    return {'result': 'accepted', 'wire_size': size, 'header': header, 'how': 'seeded', 'seed': seed,
                            'boundary': boundary}
    return None


def probe_body(number, size, header):
    """Reply body of the size search: synthetic random, or all zero after the size word
    when the identifier crashed the SDK on random bodies (``--zero-bodies`` retry)."""
    if QUIET['on']:
        body = bytearray(size); prefix = bulk.header_bytes(header, size)
        body[:len(prefix)] = prefix  # same framing as synthetic_body, zero content
        return bytes(body)
    return bulk.synthetic_body(number, 0, size, header)


def get_check_inputs(number, size, header, fixed, tables=None, extra=()):
    """Check bodies of a GET view: three synthetic bodies and all-0xFF (validated bytes
    held at the accepted base values), plus the validated bytes at other accepted values."""
    extra = list(extra)
    inputs = [('seed%d' % seed, bulk._fixed(bulk.synthetic_body(number, seed, size, header), extra)) for seed in SEEDS] + \
        [('ones', bulk._fixed(b'\xff' * size, fixed + extra))]
    if tables:
        inputs.append(('validated_other', bulk.validated_other(inputs[0][1], tables, extra)))
    return inputs


def learn(run, size, fixed, seed_text, direction='get'):
    """Learn the byte map of ``run`` (input bytes -> SDK output bytes or None)."""
    patterns = patterns_fixed(size, seed_text, fixed)
    outputs = [run(item) for item in patterns]
    if any(item is None for item in outputs):
        return {'result': 'pattern_rejected'}
    out_size = len(outputs[0])
    if any(len(item) != out_size for item in outputs):
        return {'result': 'output_size_varies'}
    segments, unmapped = mcap.infer(patterns, outputs, out_size)
    alternates = []
    if direction == 'get':
        segments = refine_get(run, patterns, outputs, segments, size, fixed)
        if any(s[2] == 'x' for s in segments):
            added = refiner.get_floats(patterns, outputs, segments, size)
            segments = (_rebuild(segments, [tuple(a) for a in added]) or segments) if added else segments
    else:
        segments, alternates = refine_set(run, patterns, outputs, segments, size, fixed)
    segments = provisional_copies(patterns, outputs, segments, size)
    unmapped = sum(s[1] for s in segments if s[2] == 'x')
    zero = bulk._fixed(bytes(size), fixed)
    observed = run(zero); rules = []
    if observed is not None and len(observed) == out_size:
        native = bulk.apply(segments, zero, out_size)
        differ = {i for i in range(out_size) if native[i] != observed[i]}
        for start, length, kind, origin, step in segments:
            covered = differ & set(range(start, start + length))
            if kind == 'w' and length <= 8 and covered:
                rules.append((start, length, origin, step, observed[start:start + length].hex())); differ -= covered
    return {'result': 'learned', 'segments': [list(s) for s in segments], 'rules': [list(r) for r in rules],
            'unmapped': unmapped, 'out_size': out_size, 'alternates': [[list(s) for s in item] for item in alternates]}


def check(run, learned, inputs):
    rows = []
    for label, data in inputs:
        actual = run(data)
        try:
            native = bulk.apply(learned['segments'], data, learned['out_size'], learned['rules'])
        except ValueError:
            # Outside the verified domain (e.g. NaN or out-of-range float): the native
            # serializer refuses it; nothing is compared for this input.
            rows.append({'input': label, 'SDK_accepted': actual is not None, 'sdk_sha256': bulk.digest(actual) if actual is not None else None,
                         'native_refused': True, 'native_equal': None}); continue
        rows.append({'input': label, 'SDK_accepted': actual is not None,
                     'sdk_sha256': bulk.digest(actual) if actual is not None else None, 'native_equal': actual == native})
    return rows


def verdict(learned, checks):
    compared = [item for item in checks if not item.get('native_refused')]
    views_refused = any(item.get('native_refused') and item['input'].startswith('sdk_view') for item in checks)
    return learned['unmapped'] == 0 and len(compared) >= 3 and not views_refused and all(item['native_equal'] for item in compared)


FLOAT_NEXT = {'f16r': 'f16t', 'f16t': 'f16k', 'f16k': 'f16r', 'f32t': 'f32r', 'f32r': 'f32t'}  # per-field rounding modes


def float_labels(learned):
    return ['float%d' % d for d in sorted({s[4] for s in learned['segments'] if s[2] in FLOAT_NEXT})]


def check_set(run, learned, inputs, extra):
    """Checks of a SET map, trying the measured variants (bit-field form, float rounding)
    until one reproduces the SDK on every input; the first variant's checks otherwise."""
    inputs = inputs + extra
    memo = {}

    def cached(data):
        if data not in memo:
            memo[data] = run(data)
        return memo[data]
    candidates = [learned['segments']] + learned.pop('alternates', [])
    first = None
    for segments in candidates:
        trials = [[list(s) for s in segments]]
        for mode in ('f16k', 'f16t'):  # the two-branch rule first: it matched every VCA field measured
            if any(s[2] == 'f16r' for s in segments):
                trials.insert(0 if mode == 'f16k' else len(trials),
                              [list(s[:2]) + [mode] + list(s[3:]) if s[2] == 'f16r' else list(s) for s in segments])
        for trial in trials:
            for _round in range(6):
                other = dict(learned, segments=trial, unmapped=sum(s[1] for s in trial if s[2] == 'x'))
                checks = check(cached, other, inputs)
                if verdict(other, checks):
                    learned['segments'], learned['unmapped'] = trial, other['unmapped']
                    return checks
                first = first or checks
                # Per-field rounding: flip the float fields whose bytes differ from the SDK.
                flip = set()
                for (label, data), item in zip(inputs, checks):
                    actual = memo.get(data)
                    if item.get('native_equal') is not False or actual is None:
                        continue
                    native = bulk.apply(trial, data, other['out_size'], other['rules'])
                    differ = {i for i in range(len(actual)) if actual[i] != native[i]}
                    flip |= {index for index, s in enumerate(trial) if s[2] in FLOAT_NEXT and differ & set(range(s[0], s[0] + s[1]))}
                if not flip:
                    break
                trial = [s[:2] + [FLOAT_NEXT[s[2]]] + s[3:] if index in flip else s for index, s in enumerate(trial)]
    return first


def improve(run, learned, inputs, direction, in_size, fixed, checks):
    """Second pass: when the first map failed, explain value-dependent cells
    (tools/bulk_config_refine.py) and check again on the same inputs."""
    if verdict(learned, checks) or learned.get('out_size') is None:
        return checks
    if direction == 'get' and nonzero_gate(run, learned, inputs, in_size, fixed):
        checks = check(run, learned, inputs)
        if verdict(learned, checks):
            return checks
    refiner.refine(run, learned, inputs, direction, in_size, fixed)

    def again():
        if direction == 'set' and any(s[2] in FLOAT_NEXT for s in learned['segments']):
            # The float rounding modes are chosen again on the refined map (bit fields fixed).
            return check_set(run, learned, inputs, [])
        return check(run, learned, inputs)
    checks = again()
    if not verdict(learned, checks) and direction == 'get' and bitmap_lists(run, learned, in_size, fixed):
        checks = again()
    if not verdict(learned, checks) and direction == 'get' and flag_pair_lists(run, learned, in_size, fixed):
        checks = again()
    if not verdict(learned, checks) and direction == 'get' and gated_regions(run, learned, inputs, checks, in_size, fixed):
        checks = again()
    if not verdict(learned, checks) and byte_tables(run, learned, inputs, checks, fixed):
        checks = again()
    if not verdict(learned, checks):
        checks = extend_strings(learned, checks, again)
    tables = sum(1 for s in learned['segments'] if s[2] == 't')
    if tables:
        # A table found on one cell (by the refiner or byte_tables) may hold for other
        # cells the random inputs never hit with a changed value: swept there too.
        held = set()
        for offset, value in fixed:
            held |= set(range(offset, offset + len(bytes.fromhex(value))))
        same_table_cells(run, learned, inputs, held)
        if sum(1 for s in learned['segments'] if s[2] == 't') != tables:
            checks = again()
    return checks


NONZERO_GATE_BYTES = 16


def nonzero_gate(run, learned, inputs, in_size, fixed):
    """A reply byte whose zero leaves the structure empty (GET_AUDIO_NAME on GetDeviceConfig:
    body byte 0 == 0 -> only dwSize written; the index patterns all hold 0 there, so the
    first map saw constants). Among the first NONZERO_GATE_BYTES body bytes, the one whose
    zero changes the most output cells to zero on the first check input while 1, 0x80 and
    0xFF leave them as they are; the map is learned again with that byte held at 1 and the
    changed cells get 'cgate' segments (written only while the byte is above 0). The checks
    decide. True when the map was replaced."""
    held = set()
    for offset, value in fixed:
        held |= set(range(offset, offset + len(bytes.fromhex(value))))
    base = bytearray(inputs[0][1])
    best, gate, cells = 0, None, []
    for k in range(min(NONZERO_GATE_BYTES, in_size)):
        if k in held:
            continue
        probe = bytearray(base); probe[k] = 1
        reference = run(bytes(probe))
        probe[k] = 0
        zeroed = run(bytes(probe))
        if reference is None or zeroed is None or len(reference) != len(zeroed):
            continue
        changed = [i for i in range(len(zeroed)) if zeroed[i] != reference[i]]
        if not changed or any(zeroed[i] for i in changed):
            continue
        steady = True
        for value in (0x80, 0xff):
            probe[k] = value
            other = run(bytes(probe))
            if other is None or any(other[i] == 0 and reference[i] != 0 for i in changed if i not in range(len(other))):
                steady = False; break
            if sum(1 for i in changed if other[i] == 0) > len(changed) // 2:
                steady = False; break
        if steady and len(changed) > best:
            best, gate, cells = len(changed), k, changed
    if gate is None:
        return False
    relearned = learn(lambda body: run(body), in_size, fixed + [(gate, '01')], 'nonzerogate:%d' % gate)
    if relearned['result'] != 'learned':
        return False
    # Cells that copy the gate byte itself are not gated (they read 0 then anyway).
    runs = []
    for i in sorted(cells):
        if runs and runs[-1][0] + runs[-1][1] == i:
            runs[-1][1] += 1
        else:
            runs.append([i, 1, 'cgate', gate, 0])
    # The cells of the gate byte were learned as constant 1-derived values: learn them again
    # from a probe at another value (2) and keep a copy segment where the cell follows it.
    segments = [list(x) for x in relearned['segments']]
    probe = bytearray(base); probe[gate] = 2
    two = run(bytes(probe))
    one_probe = bytearray(base); one_probe[gate] = 1
    one = run(bytes(one_probe))
    import bulk_config_refine as refine_mod
    if two is not None and one is not None:
        for i in range(len(two)):
            if one[i] == 1 and two[i] == 2:
                segments = refine_mod._replace(segments, i, 1, [[i, 1, 'w', gate, 1]]) or segments
    learned.clear()
    learned.update(relearned, segments=segments + runs)
    learned['unmapped'] = sum(x[1] for x in learned['segments'] if x[2] == 'x')
    learned['nonzero_gate'] = gate
    return True


def extend_strings(learned, checks, again):
    """A string field ('z': copy up to the NUL, zeros after) followed by unmapped cells
    that copy the next structure bytes only while no NUL came first (SET_SOCKS_CFG): the
    field is longer than the patterns showed. The 'z' segment is extended over the
    contiguous unmapped cells; kept only when every check then matches the SDK."""
    segments = sorted([list(s) for s in learned['segments']], key=lambda s: s[0])
    for index, segment in enumerate(segments):
        if segment[2] != 'z' or segment[4] != 1:
            continue
        end = segment[0] + segment[1]; extra = 0
        for following in segments[index + 1:]:
            if following[2] == 'x' and following[0] == end + extra:
                extra += following[1]
            else:
                break
        if not extra:
            continue
        trial = [s for s in segments if not (s[2] == 'x' and end <= s[0] < end + extra)]
        trial = [[s[0], s[1] + extra, 'z', s[3], 1] if s is segment else s for s in trial]
        saved = (learned['segments'], learned['unmapped'])
        learned['segments'] = trial; learned['unmapped'] = sum(s[1] for s in trial if s[2] == 'x')
        trial_checks = again()
        if verdict(learned, trial_checks):
            learned.setdefault('extended_strings', []).append([segment[0], segment[1] + extra])
            return trial_checks
        learned['segments'], learned['unmapped'] = saved
    return checks


UNION_LIMIT = 8


def gated_regions(run, learned, inputs, checks, size, fixed):
    """GET views with a union (GET_PLAY_INFO): a region the SDK fills only when one wire
    byte holds one value, zero otherwise. For a failed check whose SDK region is nonzero,
    the byte is found by copying, one at a time, the byte of an input whose SDK region is
    zero; its values are swept 0..255 (exactly one must open the region); the region is
    learned again with that byte held, and a 'gate' segment zeroes it otherwise."""
    import bulk_config_refine as refine_mod
    by_label = dict(inputs)
    results = {label: run(data) for label, data in inputs}
    for item in checks:
        if item.get('native_equal') is not False:
            continue
        data, actual = by_label[item['input']], results[item['input']]
        if actual is None:
            continue
        native = bulk.apply(learned['segments'], data, learned['out_size'], learned['rules'])
        diff = [k for k in range(min(len(actual), len(native))) if actual[k] != native[k]]
        if not diff:
            continue
        start, end = diff[0], diff[-1] + 1
        if not any(actual[start:end]):
            continue
        closed = [d for label, d in inputs if results[label] is not None and not any(results[label][start:end])]
        if not closed:
            continue
        gate = None
        for k in range(size):
            probe = bytearray(data); probe[k] = closed[0][k]
            if probe[k] == data[k]:
                continue
            out = run(bytes(probe))
            if out is not None and not any(out[start:end]):
                gate = k; break
        if gate is None:
            continue
        opening = []
        for value in range(256):
            probe = bytearray(data); probe[gate] = value
            out = run(bytes(probe))
            if out is not None and any(out[start:end]):
                opening.append(value)
        if len(opening) > 1 and len(opening) <= UNION_LIMIT:
            # Several values open the region, each with its own mapping: one whole view
            # learned per value ('union'); the other values keep the learned view.
            variants = {}
            for value in opening:
                arm = learn(run, size, list(fixed) + [(gate, bytes([value]).hex())], 'union:%d:%d' % (gate, value))
                if arm['result'] != 'learned' or arm['out_size'] != learned['out_size'] or arm['unmapped']:
                    variants = None; break
                variants[str(value)] = [[list(s) for s in arm['segments']], [list(r) for r in arm['rules']]]
            if not variants:
                continue
            trial = [[0, learned['out_size'], 'union', gate, variants]] + [s for s in learned['segments'] if s[2] != 'union']
            # Every arm checked on three random bodies with the selector at its value (the
            # regular checks may not reach each arm).
            arm_checks = []
            for value in opening:
                for seed in SEEDS:
                    body = bulk.union_arm_body(gate, value, seed, size, fixed)
                    actual = run(body)
                    arm_checks.append([value, seed, actual is not None and actual == bulk.apply(trial, body, learned['out_size'], learned['rules'])])
            if not all(ok for _v, _s, ok in arm_checks):
                continue
            learned['segments'] = trial
            learned.setdefault('unions', []).append([gate, opening, arm_checks])
            return True
        if opening != [data[gate]]:
            continue
        held = list(fixed) + [(gate, bytes([data[gate]]).hex())]
        opened = learn(run, size, held, 'gate:%d' % gate)
        if opened['result'] != 'learned' or opened['out_size'] != learned['out_size']:
            continue
        inside = refine_mod._replace([list(s) for s in opened['segments']], 0, start, [])
        inside = inside and refine_mod._replace(inside, end, learned['out_size'] - end, [])
        if not inside or any(s[2] == 'x' for s in inside):
            continue
        segments = refine_mod._replace([list(s) for s in learned['segments']], start, end - start, inside)
        if segments is None:
            continue
        learned['segments'] = sorted(segments, key=lambda s: s[0]) + [[start, end - start, 'gate', gate, data[gate]]]
        learned['unmapped'] = sum(s[1] for s in learned['segments'] if s[2] == 'x')
        learned.setdefault('gates', []).append([start, end - start, gate, data[gate]])
        return True
    return False


def flag_pair_lists(run, learned, size, fixed):
    """GET views where flag bytes equal to 1 become (index + 1, second byte) pairs after a
    LE32 count (GET_ALARMINCFG_V40): with an all-zero body the structure holds LE32 0 and
    0xFFFFFFFF pairs; one body byte set to 1 alone makes the count 1 and the first pair
    (index + 1, 0). The flag values that count are swept 0..255 (only 1 is modelled); the
    second byte's array is found by setting each other body byte to 0x5A with the first
    flag set. Each list becomes an 'fpair' segment; the random checks decide."""
    import numpy
    import bulk_config_refine as refine_mod
    held = set()
    for offset, value in fixed:
        held |= set(range(offset, offset + len(bytes.fromhex(value))))
    base = bulk._fixed(bytes(size), fixed)
    zero = run(base)
    if zero is None:
        return False

    def changed_words(out):
        words = len(out) // 4
        return [4 * int(j) for j in numpy.flatnonzero(numpy.frombuffer(out, '<u4', words) != numpy.frombuffer(zero, '<u4', words))]
    feeds = {}
    covered = {s[0] for s in learned['segments'] if s[2] in ('blist', 'blist1', 'blistn', 'blistn1', 'blistt', 'blistt1', 'fpair')}
    for k in range(size):
        if k in held:
            continue
        probe = bytearray(base); probe[k] = 1
        out = run(bytes(probe))
        if out is None or len(out) != len(zero):
            continue
        changed = changed_words(out)
        if len(changed) != 3 or changed != [changed[0], changed[0] + 4, changed[0] + 8] or changed[0] in covered:
            continue
        at = changed[0]
        count, entry, second = struct.unpack_from('<3I', out, at)
        if zero[at:at + 12] != bytes(4) + b'\xff' * 8 or count != 1 or second != 0 or entry < 1:
            continue
        feeds.setdefault(at, []).append((k, entry - 1))
    added = False
    for at, items in feeds.items():
        origins = {k - index for k, index in items}
        if len(origins) != 1:
            continue
        origin = origins.pop(); flags = max(index for _k, index in items) + 1
        if sorted(index for _k, index in items) != list(range(flags)):
            continue
        capacity = 0
        while at + 12 + 8 * capacity <= len(zero) and zero[at + 4 + 8 * capacity:at + 12 + 8 * capacity] == b'\xff' * 8:
            capacity += 1
        if capacity < flags:
            continue
        accepted = []
        for value in range(256):
            probe = bytearray(base); probe[origin] = value
            out = run(bytes(probe))
            accepted.append(out is not None and len(out) >= at + 4 and struct.unpack_from('<I', out, at)[0] == 1)
        if [v for v in range(256) if accepted[v]] != [1]:
            continue  # flag values other than 1 count: not modelled
        second = None
        for j in range(size):
            if j in held or j == origin:
                continue
            probe = bytearray(base); probe[origin] = 1; probe[j] = 0x5a
            out = run(bytes(probe))
            if out is not None and len(out) >= at + 12 and struct.unpack_from('<2I', out, at + 4) == (1, 0x5a):
                second = j; break
        if second is None:
            continue
        length = 4 + 8 * capacity
        segments = refine_mod._replace([list(s) for s in learned['segments']], at, length, [[at, length, 'fpair', origin, [flags, second]]])
        if segments is None:
            continue
        learned['segments'] = sorted(segments, key=lambda s: s[0])
        learned.setdefault('flag_pair_lists', []).append([at, origin, flags, second, capacity])
        added = True
    if added:
        learned['unmapped'] = sum(s[1] for s in learned['segments'] if s[2] == 'x')
    return added


def bitmap_lists(run, learned, size, fixed):
    """GET views where the SDK turns a wire bitmap into a channel list (ALARMINCFG_V40,
    EXCEPTIONCFG_V40...): with an all-zero body the structure holds a LE32 0 followed by
    0xFFFFFFFF entries; setting bit 0 of one body byte makes that count 1 and its first
    entry 8 * (byte - origin). Each list found (count offset, capacity = run of
    0xFFFFFFFF entries, bitmap origin and length = the contiguous body bytes that feed
    it) becomes a 'blist' segment; the random checks decide. True when one was added."""
    import numpy
    import bulk_config_refine as refine_mod
    held = set()
    for offset, value in fixed:
        held |= set(range(offset, offset + len(bytes.fromhex(value))))
    base = bulk._fixed(bytes(size), fixed)
    zero = run(base)
    if zero is None:
        return False
    feeds = {}
    for k in range(size):
        if k in held:
            continue
        probe = bytearray(base); probe[k] = 1
        out = run(bytes(probe))
        if out is None or len(out) != len(zero):
            continue
        words = len(out) // 4
        changed = [4 * int(j) for j in numpy.flatnonzero(numpy.frombuffer(out, '<u4', words) != numpy.frombuffer(zero, '<u4', words))]
        if out[4 * words:] != zero[4 * words:]:
            continue
        if len(changed) == 2 and changed[1] == changed[0] + 4:
            count_at, list_at = changed       # LE32 count, then the entries
        elif len(changed) == 1:
            count_at, list_at = None, changed[0]  # entries only
        else:
            continue
        entry, = struct.unpack_from('<I', out, list_at)
        if zero[list_at:list_at + 4] != b'\xff' * 4 or entry % 8 > 1:
            continue
        if count_at is not None and (zero[count_at:count_at + 4] != bytes(4) or struct.unpack_from('<I', out, count_at)[0] != 1):
            continue
        feeds.setdefault((count_at, list_at), []).append((k, entry // 8, entry % 8))
    added = False
    for (count_at, list_at), items in feeds.items():
        origins = {k - index for k, index, _base in items}; bases = {base for _k, _i, base in items}
        if len(origins) != 1 or len(bases) != 1:
            continue
        origin = origins.pop(); nbytes = max(index for _k, index, _b in items) + 1
        # 'blist' / 'blist1': with a count word, bit indices from 0 / channel numbers from 1;
        # 'blistn' / 'blistn1': the same without the count word.
        kind = ('blist' if count_at is not None else 'blistn') + ('1' if bases.pop() else '')
        if sorted(index for _k, index, _b in items) != list(range(nbytes)):
            continue
        capacity = 0
        while list_at + 4 * capacity + 4 <= len(zero) and zero[list_at + 4 * capacity:list_at + 4 * capacity + 4] == b'\xff' * 4:
            capacity += 1
        if capacity < 8 * nbytes:
            # More bits than entries: modelled only when the SDK is measured to list the first
            # ``capacity`` set bits with the count at the capacity (GET_RULECFG_V42).
            if count_at is None:
                continue
            probe = bytearray(base)
            for i in range(8 * nbytes):
                probe[origin + i // 8] |= 1 << (i % 8)
            out = run(bytes(probe))
            base_index = 1 if kind.endswith('1') else 0
            expected = struct.pack('<%dI' % (1 + capacity), capacity, *range(base_index, base_index + capacity))
            if out is None or out[count_at:count_at + 4 + 4 * capacity] != expected:
                continue
            kind = 'blistt' + ('1' if kind.endswith('1') else '')
        first = list_at if count_at is None else count_at
        length = list_at + 4 * capacity - first
        segments = refine_mod._replace([list(s) for s in learned['segments']], first, length,
                                       [[first, length, kind, origin, 8 * nbytes]])
        if segments is None:
            continue
        learned['segments'] = sorted(segments, key=lambda s: s[0])
        learned.setdefault('bitmap_lists', []).append([first, kind, origin, 8 * nbytes, capacity])
        added = True
    if added:
        learned['unmapped'] = sum(s[1] for s in learned['segments'] if s[2] == 'x')
    return added


BYTE_TABLE_CELLS = 16
BYTE_TABLE_SPREAD = 128  # cells a found table is swept on (same_table_cells)


def byte_tables(run, learned, inputs, checks, fixed):
    """Third pass: output bytes copied from one input byte except for some values (for
    example SET_RECORDCFG writes 9 for 6). For each differing cell of a failed check that
    a one-byte copy ('w') feeds, the source byte is swept 0..255 on the failed input and
    on a second input; when both sweeps give the same 256-entry table and change no other
    output byte, the cell becomes a table segment ('t'). True when a cell was replaced."""
    import bulk_config_refine as refine_mod
    held = set()
    for offset, value in fixed:
        held |= set(range(offset, offset + len(bytes.fromhex(value))))
    by_label = dict(inputs)
    cells = {}
    for item in checks:
        if item.get('native_equal') is not False:
            continue
        data = by_label[item['input']]
        actual = run(data)
        if actual is None:
            continue
        native = bulk.apply(learned['segments'], data, learned['out_size'], learned['rules'])
        for k in range(min(len(actual), len(native))):
            if actual[k] != native[k]:
                cells.setdefault(k, item['input'])
    replaced = False
    for k, label in sorted(cells.items())[:BYTE_TABLE_CELLS]:
        segment = next((s for s in learned['segments'] if s[0] <= k < s[0] + s[1]), None)
        if segment is None or segment[2] != 'w':
            continue
        source = segment[3] + (k - segment[0]) * segment[4]
        if source in held:
            continue
        bases = [by_label[label]] + [data for name, data in inputs if name != label][:1]
        tables = []
        for base in bases:
            reference = run(base)
            table = []
            for value in range(256):
                probe = bytearray(base); probe[source] = value
                out = run(bytes(probe))
                if out is None or len(out) != len(reference) or \
                        any(out[j] != reference[j] for j in range(len(out)) if j != k):
                    table = None; break
                table.append(out[k])
            tables.append(table)
        if None in tables or len({bytes(t) for t in tables}) != 1 or tables[0] == list(range(256)):
            continue
        segments = refine_mod._replace([list(s) for s in learned['segments']], k, 1, [[k, 1, 't', source, bytes(tables[0]).hex()]])
        if segments is not None:
            learned['segments'] = segments
            learned.setdefault('byte_tables', []).append([k, source])
            replaced = True
    return replaced


def same_table_cells(run, learned, inputs, held):
    """A table found on one cell is tried on every other one-byte copy: each value the
    table changes is written to the cell's source byte on the first input; a cell whose
    output follows the table for all of them is swept 0..255 and becomes a 't' segment only
    when the whole sweep equals the table and changes no other output byte
    (SET_RECORDCFG: the record-type byte of every time slot writes 9 for 6)."""
    import bulk_config_refine as refine_mod
    tables = {s[4] for s in learned['segments'] if s[2] == 't'}
    base = inputs[0][1]
    reference = run(base)
    if reference is None:
        return
    for table_hex in sorted(tables):
        table = bytes.fromhex(table_hex)
        changed = [v for v in range(256) if table[v] != v]
        swept = 0
        for segment in sorted([list(s) for s in learned['segments'] if s[2] == 'w'], key=lambda s: s[0]):
            for j in range(segment[1]):
                k, source = segment[0] + j, segment[3] + j * segment[4]
                if source in held or swept >= BYTE_TABLE_SPREAD:
                    continue
                follows = True
                for value in changed:
                    probe = bytearray(base); probe[source] = value
                    out = run(bytes(probe))
                    if out is None or len(out) != len(reference) or out[k] != table[value]:
                        follows = False; break
                if not follows:
                    continue
                swept += 1
                for value in range(256):
                    probe = bytearray(base); probe[source] = value
                    out = run(bytes(probe))
                    if out is None or len(out) != len(reference) or out[k] != table[value] or \
                            any(out[i] != reference[i] for i in range(len(out)) if i != k):
                        follows = False; break
                if not follows:
                    continue
                segments = refine_mod._replace([list(s) for s in learned['segments']], k, 1, [[k, 1, 't', source, table_hex]])
                if segments is not None:
                    learned['segments'] = segments
                    learned.setdefault('byte_tables', []).append([k, source])


WORDS = {'be32': 'u32', None: 'none', 'be16': 'u16'}
LINEAR_LIMIT = 8192


def table_candidates(number):
    """Reply sizes tools/config_sdk_capture.py measured for this GET (camera_native_config_table)."""
    try:
        from localcamhub_app.cameras.hikvision import camera_native_config_table as table
    except ImportError:  # pragma: no cover
        return []
    return [(size, WORDS.get(row[8], 'none')) for row in table.ROWS if row[0] == 'GET' and row[1] == number for size in row[7]]


def _headers(size):
    return [header for header in bulk.HEADERS if not (header in ('u32m4', 'z32', 'u16m4', 'u16m2') and size < 4) and not (header != 'none' and size < 2)]


def search_size(probe, candidates=()):
    """Reply body length the SDK accepts (``probe(size, header) -> (ok, error)``).

    Order: sizes measured earlier by tools/config_sdk_capture.py; then the error 6 /
    error 43 boundary (binary search with a BE32 size word) and the eight lengths
    below it with every size word; then a linear scan (step 4 up to 8 KiB, size
    words none and BE32) for SDKs that validate content as well as length.
    """
    tried = {}

    def attempt(size, header):
        if (size, header) not in tried:
            tried[(size, header)] = probe(size, header)
        return tried[(size, header)]
    if attempt(MAX_BODY - 1024, 'u32')[0] or attempt(MAX_BODY - 1024, 'none')[0]:
        # Accepted at 63 KiB: a variable-length (list) reply, not one structure.
        return {'result': 'variable_length'}
    for size, header in candidates:
        for form in [header] + [h for h in _headers(size) if h != header]:
            if attempt(size, form)[0]:
                return {'result': 'accepted', 'wire_size': size, 'header': form, 'how': 'measured_candidate'}
    ok, error = attempt(MAX_BODY - 1024, 'u32')
    boundary = None
    if not ok and error == 43:
        low, high = 0, MAX_BODY - 1024
        while low < high:
            middle = (low + high) // 2
            ok, error = attempt(middle, 'u32')
            if not ok and error == 6:
                low = middle + 1
            else:
                high = middle
        boundary = low
        if attempt(low, 'u32')[0] or attempt(low, 'none')[0]:
            # A range of lengths is accepted (GET_SECURITYMODE: 1..24, a real camera sent
            # 24): the structure is read from the longest one. Second binary search for the
            # first length refused with error 43; the longest accepted length lies below it.
            top, high = low, MAX_BODY - 1024
            while top < high:
                middle = (top + high + 1) // 2
                ok_u, error_u = attempt(middle, 'u32'); ok_n, error_n = attempt(middle, 'none')
                if ok_u or ok_n:
                    top = middle
                else:
                    high = middle - 1
            for size in range(top, max(low - 1, top - 9), -1):
                for header in _headers(size):
                    if attempt(size, header)[0]:
                        return {'result': 'accepted', 'wire_size': size, 'header': header, 'how': 'boundary_longest',
                                'boundary': boundary, 'shortest': low}
        for size in range(low, max(-1, low - 9), -1):
            for header in _headers(size):
                if attempt(size, header)[0]:
                    return {'result': 'accepted', 'wire_size': size, 'header': header, 'how': 'boundary', 'boundary': boundary}
    for size in range(4, min(boundary or LINEAR_LIMIT, LINEAR_LIMIT) + 1, 4):
        for header in ('none', 'u32'):
            if attempt(size, header)[0]:
                return {'result': 'accepted', 'wire_size': size, 'header': header, 'how': 'linear', 'boundary': boundary}
    outcomes = collections.Counter('ok' if v[0] else str(v[1]) for v in tried.values())
    return {'result': 'no_accepted_length', 'boundary': boundary, 'outcomes': dict(outcomes)}


# ------------------------------------------------------------------ dvr path

HEADER_WORDS = (0, 1, 0x5A5A5A5A, 0xFFFFFFFF, 0x80000000)


def header_rule(run, size, header, number):
    """Size-word rule of a GET reply (``run(body) -> structure or None``). A real camera
    (GET_ALARMSOUNDMODE, C90) sent a word other than the length: the SDK accepted it.
    Each word of HEADER_WORDS (cut to the header width) replaces the measured one on a
    synthetic body: 'nonzero' when every nonzero word gives the same structure and 0 is
    refused, 'equal' when any other word is refused, None (not modelled) otherwise."""
    if header == 'none':
        # No size word: a reply whose first DWORD is zero may still be refused (GET_SECURITYMODE:
        # error 6, a random first DWORD accepted): 'lead_nonzero'.
        if size < 4:
            return None, []
        proper = bulk.synthetic_body(number, 1, size, header)
        if not any(proper[:4]):
            proper = b'Z' + proper[1:]
        reference = run(proper)
        zero = run(bytes(4) + proper[4:])
        checks = [[proper[:4].hex(), reference is not None, True], ['00000000', zero is not None, zero == reference]]
        return ('lead_nonzero' if reference is not None and zero is None else None), checks
    proper = bulk.synthetic_body(number, 1, size, header)
    width = len(bulk.header_bytes(header, size))
    reference = run(proper)
    if reference is None:
        return None, []
    checks = []
    for word in HEADER_WORDS:
        head = (word & ((1 << 8 * width) - 1)).to_bytes(width, 'big')
        out = run(head + proper[width:])
        checks.append([head.hex(), out is not None, out == reference])
    others = [c for c in checks if c[0] != proper[:width].hex()]
    zero = [c for c in others if not int(c[0], 16)]
    nonzero = [c for c in others if int(c[0], 16)]
    if zero and not zero[0][1] and nonzero and all(c[1] and c[2] for c in nonzero):
        return 'nonzero', checks
    if not any(c[1] for c in others):
        return 'equal', checks
    return None, checks


def tail_channel_at(bench, number, first, second):
    """GetDVRConfig requests whose tail is a constant block with the channel as BE32 at
    one offset (GET_VCA_DETION_CFG_V40: 80 bytes, channel at 8): (offset, template hex
    with zeros there), confirmed with channel 13; None otherwise."""
    a, b = bytes.fromhex(first['tail']), bytes.fromhex(second['tail'])
    if len(a) != len(b) or first['channel_be16'] != second['channel_be16']:
        return None
    for offset in range(0, len(a) - 3):
        if a[offset:offset + 4] == struct.pack('!I', 1) and b[offset:offset + 4] == struct.pack('!I', 2) and                 a[:offset] == b[:offset] and a[offset + 4:] == b[offset + 4:]:
            template = a[:offset] + bytes(4) + a[offset + 4:]
            _ok, _error, _abi, sent = bench.read(number, 13)
            if len(sent) != 1:
                return None
            tail = sent[0][32:]
            if tail != template[:offset] + struct.pack('!I', 13) + template[offset + 4:]:
                return None
            return offset, template.hex()
    return None


def dvr_get(bench, row, number):
    ok1, error1, _, sent1 = bench.read(number, 1)
    if not sent1 and bench.gout != LARGE_OUT:
        # The SDK may refuse before sending when dwOutBufferSize is below the structure
        # size (GET_PLAYPLAN_TEMPLATE needed more than 64 KiB): once more with 1 MiB.
        row['refused_with_64k_out'] = error1
        bench.gout = LARGE_OUT
        ok1, error1, _, sent1 = bench.read(number, 1)
        if not sent1:
            bench.gout = MAX_BODY
    _ok2, _error2, _, sent2 = bench.read(number, 2)
    row['ack_only'] = {'SDK_bool': ok1, 'SDK_error': error1, 'requests_ch1': [fields(p) for p in sent1],
                       'requests_ch2': [fields(p) for p in sent2]}
    if not sent1 or len(sent1) != len(sent2):
        return False
    row['path'] = 'dvr'
    if len(sent1) > 1:
        # The SDK tried another command after the bare ACK: map the first one (a reply it
        # accepts ends the call) and record the fallback commands.
        row['fallback_commands'] = [item['command'] for item in row['ack_only']['requests_ch1'][1:]]
    first, second = row['ack_only']['requests_ch1'][0], row['ack_only']['requests_ch2'][0]
    row['wire'], row['family'], row['channel'] = first['command'], first['family'], mcap.channel_form(first, second)
    if row['channel'] is None:
        found = tail_channel_at(bench, number, first, second)
        if found:
            row.update(channel='tail_at', channel_offset=found[0], tail_template=found[1])
    if row['channel'] is None or first['command'] != second['command'] or first['family'] != second['family']:
        row['result'] = 'request_form_unclear'; return True
    wire = row['wire']
    ok, error, _, _ = bench.read(number, 1, b'', wire, status=13)
    row['status13_error'] = None if ok else error
    ok, error, _, _ = bench.read(number, 1, b'', wire, status=1)
    row['empty_error'] = None if ok else error

    def probe(size, header):
        ok, error, _abi, _ = bench.read(number, 1, probe_body(number, size, header), wire)
        return ok, error
    row['size'] = search_size(probe, table_candidates(number))
    if row['size']['result'] == 'no_accepted_length' and set(row['size'].get('outcomes', {})) <= {'6', '43'}:
        # GET_PLAYPLAN_TEMPLATE: every length below the boundary gave error 6 with a 64 KiB
        # dwOutBufferSize and was accepted with 1 MiB: the search is repeated with it.
        small = row['size']; bench.gout = LARGE_OUT
        row['size'] = search_size(probe, table_candidates(number))
        row['size']['declared_out_size'] = LARGE_OUT; row['size']['with_64k_out'] = small
    if row['size']['result'] == 'variable_length':
        row['size'] = variable_shape(bench, number, wire)
    if row['size']['result'] == 'no_accepted_length' and row['size'].get('boundary'):
        # Content validated (GET_PLAYPLAN_TEMPLATE): the synthetic body is refused at every
        # length, some random bodies are accepted. Eight random seeds per length below the
        # boundary; the first accepted body is the base of the validated-byte search.
        seeded = seeded_size(bench, number, wire, row['size']['boundary'])
        if seeded:
            seeded['before'] = row['size']; row['size'] = seeded
        else:
            # Thirteenth pass: framed zero bodies, as on the device path (zero_base_size).
            zero = zero_base_size(lambda body: bench.read(number, 1, body, wire)[0], row['size']['boundary'])
            if zero:
                zero['before'] = row['size']; row['size'] = zero
    if row['size']['result'] != 'accepted':
        row['result'] = 'reply_shape_not_found'; return True
    size, header = row['size']['wire_size'], row['size']['header']
    _ok, _error, abi, _ = bench.read(number, 1, size_body(number, size, header, row['size']), wire)
    row['size']['abi_size'] = len(abi)
    if bench.returned_unset:
        row['returned_unset'] = True  # structure = output extent the SDK wrote (two fills)
    if bench.unwritten_holes:
        row['unwritten_holes'] = True
    if not size or not abi:
        row['result'] = 'degenerate_empty_reply'; return True
    fixed = [(0, bulk.header_bytes(header, size).hex())] if header != 'none' else []

    def run(body):
        ok, _error, abi, _ = bench.read(number, 1, body, wire)
        return abi if ok else None
    row['header_rule'], row['header_checks'] = header_rule(run, size, header, number)
    learned = learn(run, size, fixed, 'get:%d' % number)
    tables, extra = {}, []
    if learned['result'] != 'learned' or learned['out_size'] != len(abi):
        base = size_body(number, size, header, row['size'])
        learned, tables, extra = learn_validated(run, size, fixed, 'get:%d' % number, base)
    if learned['result'] != 'learned' or learned['out_size'] != len(abi):
        row['result'] = 'pattern_rejected'; row['validated_search'] = learned.get('validated'); return True
    if row['size'].get('how') in ('seeded', 'zero_base') and not tables:
        # Content-validated reply (some random bodies refused): the validated bytes are
        # searched even though the patterns passed (GET_PLAYPLAN_TEMPLATE: byte 2402 != 0).
        base = size_body(number, size, header, row['size'])
        found = find_validated(run, base, size, held={k for o, v in fixed for k in range(o, o + len(bytes.fromhex(v)))})
        if found is None:
            row['result'] = 'pattern_rejected'; row['validated_search'] = 'too_many_validated_bytes'; return True
        tables = found[0]; extra = [(k, base[k:k + 1].hex()) for k in sorted(tables)]
    inputs = get_check_inputs(number, size, header, fixed, tables, extra)
    checks = improve(run, learned, inputs, 'get', size, fixed + extra, check(run, learned, inputs))
    if not verdict(learned, checks) and xor_fields(run, learned, inputs + [
            ('seed%d' % seed, bulk._fixed(bulk.synthetic_body(number, seed, size, header), extra)) for seed in (4, 5)]):
        checks = check(run, learned, inputs)
    if not verdict(learned, checks) and split_lists(run, learned, size, fixed + extra):
        checks = check(run, learned, inputs)
    if not verdict(learned, checks) and cumulative_lists(run, learned, size, fixed + extra):
        # Dense bitmaps run past the structure (refused natively, not compared): more seeds.
        inputs = inputs + [('seed%d' % seed, bulk._fixed(bulk.synthetic_body(number, seed, size, header), extra)) for seed in range(4, 10)]
        checks = check(run, learned, inputs)
    for gate, values, _arms in learned.get('unions', []):
        # Union arms: their check bodies join the recorded checks (the fixture replays them).
        checks = checks + check(run, learned, [('unionarm:%d:%d:%d' % (gate, value, seed), bulk.union_arm_body(gate, value, seed, size, fixed + extra))
                                               for value in values for seed in SEEDS])
    row.update(view=learned['segments'], view_rules=learned['rules'], view_unmapped=learned['unmapped'], checks=checks,
               refined=learned.get('refined'))
    if tables:
        row.update(validated={str(k): v for k, v in tables.items()}, validated_fixed=extra)
    row['result'] = 'verified' if verdict(learned, row['checks']) else 'view_mismatch'
    return True


VARIABLE_LIMIT = 4096
VARIABLE_LONGER = (4, 64, 1024)


def variable_shape(bench, number, wire):
    """Reply accepted at any length (the 63 KiB probe succeeded): the SDK reads a fixed
    prefix. Measured shape = the shortest length L (size word BE32 = L, else none)
    whose SDK view equals the view of the same bytes extended by 4, 64 and 1024 random
    bytes, for two random bodies. The native view then accepts exactly L bytes."""
    for header in ('u32', 'none'):
        bodies = [bytearray(random.Random('var:%d:%d' % (number, seed)).randbytes(VARIABLE_LIMIT + 1024)) for seed in (1, 2)]

        def view(base, size):
            body = bytearray(base[:size]); prefix = bulk.header_bytes(header, size); body[:len(prefix)] = prefix
            ok, _error, abi, _ = bench.read(number, 1, bytes(body), wire)
            return abi if ok and abi else None
        for size in range(4, VARIABLE_LIMIT + 1, 4):
            views = [view(base, size) for base in bodies]
            if None in views:
                continue
            if all(view(base, size + extra) == first for base, first in zip(bodies, views) for extra in VARIABLE_LONGER):
                return {'result': 'accepted', 'wire_size': size, 'header': header, 'how': 'variable_shortest',
                        'longer_checked': list(VARIABLE_LONGER)}
    return {'result': 'variable_length', 'note': 'no prefix length found whose view ignores longer bodies'}


def view_seeds(get_row, count=4):
    """The first ``count`` synthetic reply seeds (from 0) whose native view the GET row
    accepts: GET_JPEG_CAPTURE_CFG_V40 refuses replies whose lists run past the structure
    (the SDK writes past the caller's buffer there), and seed 1 is one of them."""
    size = get_row['size']; seeds = []
    for seed in range(64):
        try:
            bulk.apply(get_row['view'], bulk.synthetic_body(get_row['sdk'], seed, size['wire_size'], size['header']), size['abi_size'], get_row['view_rules'])
        except ValueError:
            continue
        seeds.append(seed)
        if len(seeds) == count:
            break
    return tuple(seeds)


def get_views(get_row, seeds):
    """SDK views of synthetic GET replies, rebuilt from a verified GET row."""
    size = get_row['size']; spec = {'view': get_row['view'], 'view_rules': get_row['view_rules']}
    return [bulk.apply(spec['view'], bulk.synthetic_body(get_row['sdk'], seed, size['wire_size'], size['header']),
                                size['abi_size'], spec['view_rules']) for seed in seeds]


def set_inputs(number, abi_size, fixed, views, offset=0, prefix=b''):
    """(label, structure) check inputs of a SET: SDK views of verified GETs, then synthetic ones."""
    items = [('sdk_view_of_synthetic_get_seed%d' % seed, prefix + view) for seed, view in zip((0,) + SEEDS, views)] if views else []
    items += [(label, prefix + bulk.synthetic_input(number, label, abi_size, fixed)) for label in SET_CHECKS]
    return items


LIST_KINDS = frozenset(('blist', 'blist1', 'blistn', 'blistn1', 'blistt', 'blistt1', 'fpair'))


def validated_flag_bits(run, learned, tables, base):
    """SET structure bytes the SDK validates to 0/1 and packs into one wire bit each
    (SET_REMOTECONTROLLER_PERMISION_CFG: structure bytes 24..28 -> bits 0..4 of wire byte
    24). The learner holds validated bytes at their base value, so these bits look constant.
    Each such byte is set to 1 alone on the base input: one wire bit that turns on becomes a
    'b1' segment. True when a segment was added."""
    reference = run(base)
    if reference is None:
        return False
    added = False
    for k, table in sorted(tables.items()):
        if table[:2] != '11' or '1' in table[2:] or base[k] != 0:
            continue
        probe = bytearray(base); probe[k] = 1
        out = run(bytes(probe))
        if out is None or len(out) != len(reference):
            continue
        changed = [(i, out[i] ^ reference[i]) for i in range(len(out)) if out[i] != reference[i]]
        if len(changed) != 1 or bin(changed[0][1]).count('1') != 1 or not out[changed[0][0]] & changed[0][1]:
            continue
        cell, mask = changed[0]
        learned['segments'] = [list(x) for x in learned['segments']] + [[cell, 1, 'b1', k, mask.bit_length() - 1]]
        added = True
    return added


def xor_fields(run, learned, inputs):
    """Nineteenth pass (SET_USER_RIGHT_CFG, its condition, user structures): output bytes
    equal to one input byte XOR a constant. The learner splits them into OR-ed bits and a
    constant word ('orw' + 'wc'), which holds only for some values. For every output byte
    where the SDK and the learned map differ, the input byte whose XOR with it is the same
    constant on every input (at least four random ones; the all-0xFF input fits any byte and
    does not decide) is searched; runs of consecutive bytes with consecutive sources become
    one 'xor' segment (the constants per byte, measured; the SDK's user and password fields
    give the cycle 73 8B 55 44). True when a segment was added; the checks decide."""
    import bulk_config_refine as refine_mod
    run = retrying(run)  # a lost request (bench keep-alive) must not drop a deciding input
    pairs = []
    for _label, data in inputs:
        out = run(data)
        if out is not None:
            pairs.append((data, out))
    pairs = [(d, o) for d, o in pairs if any(d)]
    if len(pairs) < 4 or len({len(o) for d, o in pairs}) != 1:
        return False
    segments = [list(x) for x in learned['segments']]
    try:
        natives = [bulk.apply([tuple(x) for x in segments], d, len(o), [tuple(x) for x in learned.get('rules') or []]) for d, o in pairs]
    except ValueError:
        return False
    deciding = [(d, o) for d, o in pairs if len(set(d)) > 1]
    if len(deciding) < 4:
        return False
    cells = sorted({k for (d, o), n in zip(pairs, natives) for k in range(len(o)) if o[k] != n[k]})
    found = {}
    d0, o0 = deciding[0]
    d1, o1 = deciding[1]
    by_delta = {}
    for src in range(len(d0)):
        by_delta.setdefault(d0[src] ^ d1[src], []).append(src)
    for k in cells:
        # a source s fits when d0[s] ^ d1[s] == o0[k] ^ o1[k]: only those are checked further
        candidates = [src for src in by_delta.get(o0[k] ^ o1[k], ()) if all(o[k] ^ d[src] == o0[k] ^ d0[src] for d, o in deciding[2:])]
        if len(candidates) == 1:
            found[k] = (candidates[0], o0[k] ^ d0[candidates[0]])
    runs = []
    for k in sorted(found):
        src, key = found[k]
        if runs and runs[-1][0] + len(runs[-1][2]) == k and runs[-1][1] + len(runs[-1][2]) == src:
            runs[-1][2].append(key)
        else:
            runs.append([k, src, [key]])
    if not runs:
        return False
    for k, src, keys in runs:
        end = k + len(keys)
        segments = [x for x in segments if not (x[2] in ('tor', 'pack', 'bl', 'b1', 'orw', 'wc', 'or') and k <= x[0] < end)]
        replaced = refine_mod._replace(segments, k, len(keys), [[k, len(keys), 'xor', src, bytes(keys).hex()]])
        if replaced is None:
            return False
        segments = replaced
    learned['segments'] = sorted(segments, key=lambda x: x[0])
    learned['unmapped'] = sum(x[1] for x in learned['segments'] if x[2] == 'x')
    learned['refined'] = list(learned.get('refined') or []) + ['xor_fields']
    return True


def or_shift_words(run, learned, number, size, fixed):
    """Twenty-first pass (SET_USERCFG, SET_USERCFG_EX): BE words that are the OR of LE32
    structure entries shifted left (the user rights: entries 0..11 of one array in bits
    0..11, entries 32.. of the next in bits 12..31). Random inputs saturate them, so the
    learner keeps constants and leaves the lowest byte unmapped. For every 4-byte word that
    holds an unmapped cell: on the zero structure each 4-aligned LE32 entry is set to 1
    alone; an entry that sets exactly one bit of that word gives (entry, bit). The word
    becomes one 'orsh' segment; the checks decide. True when a segment was added."""
    import bulk_config_refine as refine_mod
    run = retrying(run)
    segments = [list(x) for x in learned['segments']]
    words = sorted({k - k % 4 for x in segments if x[2] == 'x' for k in range(x[0], x[0] + x[1])})
    if not words:
        return False
    base = bulk.synthetic_input(number, 'zero', size, fixed)
    reference = run(base)
    if reference is None:
        return False
    held = {k for o, v in fixed for k in range(o, o + len(bytes.fromhex(v)))}
    found = {word: [] for word in words}
    for origin in range(0, size - 3, 4):
        if held & set(range(origin, origin + 4)):
            continue
        probe = bytearray(base); struct.pack_into('<I', probe, origin, 1)
        out = run(bytes(probe))
        if out is None or len(out) != len(reference):
            continue
        changed = [k for k in range(len(out)) if out[k] != reference[k]]
        if not changed or changed[0] - changed[0] % 4 not in found or any(k - k % 4 != changed[0] - changed[0] % 4 for k in changed):
            continue
        word = changed[0] - changed[0] % 4
        delta = int.from_bytes(out[word:word + 4], 'big') ^ int.from_bytes(reference[word:word + 4], 'big')
        if bin(delta).count('1') == 1:
            found[word].append([origin, delta.bit_length() - 1])
    added = 0
    for word, sources in found.items():
        if not sources:
            continue
        segments = [x for x in segments if not (x[2] in ('tor', 'pack', 'bl', 'b1', 'orw', 'wc', 'or', 'sba', 'sbd') and word <= x[0] < word + 4)]
        replaced = refine_mod._replace(segments, word, 4, [[word, 4, 'orsh', 0, sources]])
        if replaced is None:
            return False
        segments = replaced; added += 1
    if not added:
        return False
    learned['segments'] = sorted(segments, key=lambda x: x[0])
    learned['unmapped'] = sum(x[1] for x in learned['segments'] if x[2] == 'x')
    learned['refined'] = list(learned.get('refined') or []) + ['or_shift_words']
    return True


def single_source_tables(run, learned, number, size, fixed):
    """Twentieth pass (SET_USERCFG, SET_USERCFG_EX): unmapped output bytes fed by exactly
    one input byte through a table the learner did not find (SET_USERCFG wire 55 + 64 i =
    0xF8 | (byte & 7)). Every input byte is changed alone on a random input to find what
    feeds each unmapped byte; for a byte fed by one input byte, its 256 values are swept on
    two random inputs, and the table becomes a 't' segment when both sweeps agree. True when
    a segment was added; the checks decide."""
    run = retrying(run)
    cells = sorted({k for x in learned['segments'] if x[2] == 'x' for k in range(x[0], x[0] + x[1])})
    if not cells:
        return False
    bases = [bytearray(bulk.synthetic_input(number, label, size, fixed)) for label in ('random1', 'random2')]
    held = {k for o, v in fixed for k in range(o, o + len(bytes.fromhex(v)))}
    reference = run(bytes(bases[0]))
    if reference is None:
        return False
    feeds = {cell: [] for cell in cells}
    for k in range(size):
        if k in held:
            continue
        probe = bytearray(bases[0]); probe[k] ^= 0x5A
        out = run(bytes(probe))
        if out is None:
            continue
        for cell in cells:
            if out[cell] != reference[cell]:
                feeds[cell].append(k)
    segments = [list(x) for x in learned['segments']]
    added = 0
    for cell, sources in feeds.items():
        if len(sources) != 1:
            continue
        tables = []
        for base in bases:
            table = []
            for value in range(256):
                probe = bytearray(base); probe[sources[0]] = value
                out = run(bytes(probe))
                table.append(None if out is None else out[cell])
            tables.append(table)
        if None in tables[0] or tables[0] != tables[1]:
            continue
        segments = [x for x in segments if not (x[2] == 'x' and x[0] <= cell < x[0] + x[1])] +             [[k, 1, 'x', 0, 1] for x in segments if x[2] == 'x' and x[0] <= cell < x[0] + x[1] for k in range(x[0], x[0] + x[1]) if k != cell] +             [[cell, 1, 't', sources[0], bytes(tables[0]).hex()]]
        added += 1
    if not added:
        return False
    learned['segments'] = sorted(segments, key=lambda x: x[0])
    learned['unmapped'] = sum(x[1] for x in learned['segments'] if x[2] == 'x')
    learned['refined'] = list(learned.get('refined') or []) + ['single_source_tables']
    return True


def retrying(run):
    """``run`` tried a second time when it gives None: a bisection must not take one lost
    request (the bench keep-alive packet after a few minutes of session) for a refusal."""
    def again(source):
        out = run(source)
        return out if out is not None else run(source)
    return again


def clamped_points(run, learned, number, size, fixed):
    """Sixteenth pass (SET_PICCFG, SET_PICCFG_EX, SET_PICCFG_V40): LE16 coordinate pairs the
    SDK clamps to a frame and sends as BE16. The learner sees them either as packed constant
    bits ('or'/'tor') on four wire bytes fed by four structure bytes (origin = the lowest of
    them), or, when every pattern lies past the frame, as the constant frame itself (two
    nonzero BE16 'c' words; SET_PICCFG_V40). There the x origin is found by bisection: the
    shortest prefix of the zero structure whose LE16 words all set to 100 makes the wire x
    100 ends with it. Each point is probed on the zero structure: (65535, 65535) gives the
    frame (W, H) (704 x 576), (1, 2) must come back unchanged. A point followed by a block
    that comes back as (W - 100, H - 100) after (100, 100, 65535, 65535) is a rectangle
    (x, y, w, h): its size is clamped to what is left of the frame. The blocks become
    'pt16'/'rc16'; the checks decide. True when a segment was added."""
    import bulk_config_refine as refine_mod
    run = retrying(run)
    base = bulk.synthetic_input(number, 'zero', size, fixed)
    reference = run(base)
    if reference is None:
        return False
    segments = [list(x) for x in learned['segments']]
    held = {k for o, v in fixed for k in range(o, o + len(bytes.fromhex(v)))}

    def probe(values):
        data = bytearray(base)
        for origin, words in values:
            struct.pack_into('<%dH' % len(words), data, origin, *words)
        return run(bytes(data))

    def cells_of(block, length=4):
        return [x for x in segments if x[0] < block + length and x[0] + x[1] > block]

    def const(block):
        cells = cells_of(block)
        if not cells or any(x[2] != 'c' for x in cells):
            return None
        return bytes(next(x[3] for x in cells if x[0] <= k < x[0] + x[1]) for k in range(block, block + 4))

    def bisect_origin(block):
        def hits(hi):
            data = bytearray(base)
            for k in range(0, hi - 1, 2):
                if not held & {k, k + 1}:
                    struct.pack_into('<H', data, k, 100)
            out = run(bytes(data))
            return out is not None and struct.unpack_from('!H', out, block)[0] == 100
        if not hits(size - size % 2):
            return None
        low, high = 0, size - size % 2
        while high - low > 2:
            middle = (low + high) // 2 // 2 * 2
            if hits(middle):
                high = middle
            else:
                low = middle
        return high - 2
    points = []
    for block in range(0, len(reference) - 3, 4):
        cells = cells_of(block)
        tors = {x[3] for x in cells if x[2] == 'tor'}
        if tors and all(x[2] in ('or', 'tor') for x in cells) and {x[0] for x in cells} == set(range(block, block + 4)):
            origin = min(tors)
            if origin % 2 or max(tors) - origin > 3:
                continue
        else:
            value = const(block)
            if value is None or 0 in struct.unpack('!HH', value) or 0xFFFF in struct.unpack('!HH', value):
                continue
            origin = bisect_origin(block)
            if origin is None:
                continue
        if held & set(range(origin, origin + 4)):
            continue
        top, small = probe([(origin, (0xFFFF, 0xFFFF))]), probe([(origin, (1, 2))])
        if top is None or small is None or struct.unpack_from('!HH', small, block) != (1, 2):
            continue
        frame = struct.unpack_from('!HH', top, block)
        if 0 < frame[0] < 0xFFFF and 0 < frame[1] < 0xFFFF:
            points.append((block, origin, list(frame)))
    if not points:
        return False
    added, taken = [], set()
    for block, origin, frame in points:
        if block in taken:
            continue
        follow = cells_of(block + 4)
        if follow and all(x[2] in ('c', 'or', 'tor') for x in follow) and not held & set(range(origin + 4, origin + 8)):
            out = probe([(origin, (100, 100, 0xFFFF, 0xFFFF))])
            if out is not None and struct.unpack_from('!HHHH', out, block) == (100, 100, frame[0] - 100, frame[1] - 100):
                added.append([block, 8, 'rc16', origin, frame]); taken.add(block + 4); continue
        added.append([block, 4, 'pt16', origin, frame])
    for seg in added:
        segments = [x for x in segments if not (x[2] in ('or', 'tor') and seg[0] <= x[0] < seg[0] + seg[1])]
        replaced = refine_mod._replace(segments, seg[0], seg[1], [seg])
        if replaced is None:
            return False
        segments = replaced
    learned['segments'] = sorted(segments, key=lambda x: x[0])
    learned['refined'] = list(learned.get('refined') or []) + ['clamped_points']
    return True


def index_lists(run, learned, number, size, fixed):
    """Seventeenth pass (SET_PICCFG_V40): wire bitmaps built from LE32 index lists. Random
    patterns never hold a small index, so the learner sees a constant zero; the zero
    structure (index 0 everywhere) sets bit 0 and the generate-time request cross-check
    fails there. For every wire byte where the SDK's zero-structure body differs from the
    learned map's, measured on the zero structure:
    - list origin: shortest prefix whose LE32 words all set to 0xFFFFFFFF clears that bit,
      confirmed by index 3 setting bit 3 (a word that clears without that is searched for a
      gate byte: nonzero clears the bitmap);
    - bit limit: the smallest index (from 1) that sets no bit; bitmap bytes = limit / 8;
    - capacity: the first entry that no longer counts after 0xFFFFFFFE (skipped) entries.
    The bytes become one 'ilist' segment each; the checks and the cross-check decide. True
    when a segment was added."""
    import bulk_config_refine as refine_mod
    run = retrying(run)
    base = bulk.synthetic_input(number, 'zero', size, fixed)
    sdk = run(base)
    if sdk is None:
        return False
    segments = [list(x) for x in learned['segments']]
    mine = bulk.apply([tuple(x) for x in segments], base, len(sdk), [tuple(x) for x in learned.get('rules') or []])
    held = {k for o, v in fixed for k in range(o, o + len(bytes.fromhex(v)))}
    cells = [i for i in range(len(sdk)) if sdk[i] != mine[i] and sdk[i] == 1 and mine[i] == 0]

    def wire(words):
        data = bytearray(base)
        for offset, value in words:
            struct.pack_into('<I', data, offset, value)
        return run(bytes(data))

    def bit0(words, cell):
        out = wire(words)
        return out is not None and out[cell] & 1

    added = []
    for cell in cells:
        if any(seg[0] <= cell < seg[0] + seg[1] for seg in added):
            continue
        low, gate = 4, None
        origin = None
        while low < size - 3:
            # shortest [low, high) whose words at 0xFFFFFFFF clear bit 0 of the cell
            def clears(high):
                return not bit0([(k, 0xFFFFFFFF) for k in range(low, high - 3, 4) if not held & set(range(k, k + 4))], cell)
            top = size - size % 4
            if not clears(top):
                break
            lo4, hi4 = low, top
            while hi4 - lo4 > 4:
                middle = (lo4 + hi4) // 2 // 4 * 4
                if clears(middle):
                    hi4 = middle
                else:
                    lo4 = middle
            word = hi4 - 4
            out = wire([(word, 3)])
            if out is not None and out[cell] & 0x08:
                origin = word; break
            for k in range(word, word + 4):
                data = bytearray(base); data[k] = 0xFF
                out = run(bytes(data))
                if out is not None and not out[cell] & 1:
                    gate = k
            low = word + 4
        if origin is None:
            continue
        def sets(value):
            out = wire([(origin, value)])
            return out is not None and cell + value // 8 < len(out) and out[cell + value // 8] >> (value % 8) & 1
        if not sets(1):
            continue
        low_v, high_v = 1, 4096
        if sets(high_v):
            continue
        while high_v - low_v > 1:
            middle = (low_v + high_v) // 2
            if sets(middle):
                low_v = middle
            else:
                high_v = middle
        limit = high_v
        if not limit or limit % 8:
            continue
        capacity = None
        top = (size - origin) // 4
        low_k, high_k = 0, top
        def counts(k):
            words = [(origin + 4 * i, 0xFFFFFFFE) for i in range(k)] + ([(origin + 4 * k, 5)] if k < top else [])
            out = wire(words)
            return out is not None and out[cell] & 0x20
        if counts(top - 1):
            capacity = top
        else:
            while high_k - low_k > 1:
                middle = (low_k + high_k) // 2
                if counts(middle):
                    low_k = middle
                else:
                    high_k = middle
            capacity = high_k
        added.append([cell, limit // 8, 'ilist', origin, [capacity, limit, gate]])
    if not added:
        return False
    for seg in added:
        replaced = refine_mod._replace(segments, seg[0], seg[1], [seg])
        if replaced is None:
            return False
        segments = replaced
    learned['segments'] = sorted(segments, key=lambda x: x[0])
    learned['refined'] = list(learned.get('refined') or []) + ['index_lists']
    return True


def affine_set_floats(learned, get_row):
    """SET twin of a verified GET 'f32a' or 'f32' /1000 field (wire BE32 at o read as float32(w / 1000 +
    offset) at s): the wire word is milli32(float at s - offset) ('m32a'), the rule the
    maintenance session measured on SET_CALIBRATION. Replaces whatever the learner put on
    those four wire bytes; the checks decide. True when a segment was added."""
    import bulk_config_refine as refine_mod
    added = False
    for start, _length, kind, origin, step in get_row.get('view', []):
        # 'f32' fields (BE32 / 1000) take the same rule with no offset (SET_CAMERA_SETUPCFG:
        # the learned truncation 'f32t' missed the +1 on large values).
        if kind == 'f32a' and step[0] == 1000:
            offset = -step[1]
        elif kind == 'f32' and step == 1000:
            offset = 0.0
        else:
            continue
        segments = refine_mod._replace([list(x) for x in learned['segments']], origin, 4, [[origin, 4, 'm32a', start, offset]])
        if segments is not None:
            learned['segments'] = segments; added = True
    if added:
        learned['unmapped'] = sum(x[1] for x in learned['segments'] if x[2] == 'x')
    return added


def inverse_serializer(run, row, number, get_row, abi_size, views):
    """SET measured as the inverse of its verified GET (SET_ALARMINCFG_V40): the SDK's
    wire for the structure the GET view gives from a synthetic reply reads back, through
    that view, as the same structure, and the bytes the view does not read are constant.
    The native body (camera_native_bulk_config.invert_view, constants from the first SDK
    wire) must equal the SDK's on the GET views of seeds 0..3 and of an all-zero reply;
    random structures that no GET produces must be refused by the native side.
    True when the row was set verified."""
    view, rules = get_row['view'], get_row['view_rules']
    if any(seg[2] not in bulk.INVERTIBLE for seg in view) or rules or get_row['size']['abi_size'] != abi_size:
        return False
    size, header = get_row['size']['wire_size'], get_row['size']['header']
    zero_body = bulk._fixed(bytes(size), [(0, bulk.header_bytes(header, size).hex())] if header != 'none' else [])
    inputs = [('sdk_view_of_synthetic_get_seed%d' % seed, value) for seed, value in zip((0,) + SEEDS, views)]
    zero_view = bulk.apply(view, zero_body, abi_size, rules)
    if row.get('views_with_dwsize'):
        zero_view = struct.pack('<I', abi_size) + zero_view[4:]
    inputs.append(('sdk_view_of_zero_get', zero_view))
    wires = [(label, abi, run(abi)) for label, abi in inputs]
    if any(wire is None or len(wire) != size for _l, _a, wire in wires):
        return False
    const = wires[0][2].hex()
    checks = []
    for label, abi, wire in wires:
        try:
            native = bulk.invert_view(view, abi, size, const)
            same = native == wire and bulk.inverse_reads_back(view, rules, native, abi, row.get('views_with_dwsize'))
        except ValueError:
            same = False
        checks.append({'input': label, 'SDK_accepted': True, 'sdk_sha256': bulk.digest(wire), 'native_equal': same})
    for label in SET_CHECKS[:2]:
        abi = bulk.synthetic_input(number, label, abi_size, [(0, struct.pack('<I', abi_size).hex())])
        try:
            native = bulk.invert_view(view, abi, size, const)
            refused = not bulk.inverse_reads_back(view, rules, native, abi, row.get('views_with_dwsize'))
        except ValueError:
            refused = True
        actual = run(abi)
        checks.append({'input': label, 'SDK_accepted': actual is not None, 'sdk_sha256': bulk.digest(actual) if actual is not None else None,
                       'native_refused': refused, 'native_equal': None if refused else bulk.invert_view(view, abi, size, const) == actual})
    row.update(inverse_view=view, inverse_rules=rules, const_wire=const, inverse_dwsize=bool(row.get('views_with_dwsize')), serialize=[], serialize_rules=[], serialize_unmapped=0,
               body_size=size, abi_size=abi_size, fixed=[(0, struct.pack('<I', abi_size).hex())], verified_get_input=True, checks=checks,
               serialize_form='inverse_of_get')
    compared = [c for c in checks if not c.get('native_refused')]
    row['result'] = 'verified' if len(compared) >= 4 and all(c['native_equal'] for c in compared) and         all(c.get('native_refused') for c in checks[len(wires):]) else 'serialize_mismatch'
    return row['result'] == 'verified'


def dvr_set(bench, row, number, abi_size, get_row):
    verified_get = bool(get_row and get_row.get('result') == 'verified' and get_row.get('path') == 'dvr')
    keep = struct.pack('<I', abi_size) if abi_size >= 4 else b''; views = []  # no dwSize word in a 1..3-byte structure
    if verified_get:
        views = get_views(get_row, (0,) + SEEDS)
        if keep and views[0][:4] == bytes(4) and len(views[0]) == abi_size:
            # The GET view leaves dwSize 0 but SetDVRConfig refuses a 0 dwSize (error 17,
            # SET_PHY_RATIO): the SET structure is the GET view with dwSize set.
            views = [keep + view[4:] for view in views]; row['views_with_dwsize'] = True
        keep = keep if views[0][:4] == keep else b''
    first_abi = views[0] if verified_get else keep + bytes(abi_size - len(keep))
    sent = {}
    for channel in (1, 2):
        ok, error, packets = bench.write(number, channel, first_abi)
        sent[channel] = (ok, error, [fields(p) for p in packets])
    row['first_structure'] = {str(k): {'SDK_bool': v[0], 'SDK_error': v[1], 'requests': v[2]} for k, v in sent.items()}
    parts = request_parts(sent)
    if parts is None and (len(sent[1][2]) != 1 or len(sent[2][2]) != 1):
        return False
    row['path'] = 'dvr'
    first, second = sent[1][2][0], sent[2][2][0]
    if parts:
        row['wire'], row['family'], row['channel'] = first['command'], first['family'], 'parts'
        row['parts'] = parts
        row['parts_failure'] = part_failures(bench, number, first_abi, parts)
    else:
        row['wire'], row['family'], row['channel'] = first['command'], first['family'], mcap.channel_form(first, second)
    if row['channel'] is None:
        row['result'] = 'request_form_unclear'; return True
    skip = 32 + (4 if row['channel'] in ('tail_be32', 'header_and_tail_be32') else 0)
    fixed = [(0, keep.hex())] if keep else []

    def run(abi):
        _ok, _error, packets = bench.write(number, 1, abi)
        if parts:
            if [fields(q)['command'] for q in packets] != [part['wire'] for part in parts]:
                return None
            tails = [q[32:] for q in packets]
            return b''.join(tails) if [len(t) for t in tails] == [part['size'] for part in parts] else None
        return packets[0][skip:] if len(packets) == 1 else None
    if verified_get and any(seg[2] in LIST_KINDS for seg in get_row['view']):
        # The GET builds lists from bitmaps / flags: patterns cannot reach a valid list,
        # so the SET is measured as the inverse of the verified GET view first.
        if inverse_serializer(run, row, number, get_row, abi_size, views):
            return True
    learned = learn(run, abi_size, fixed, 'set:%d' % number, 'set')
    tables, vextra = {}, []
    if learned['result'] == 'pattern_rejected':
        learned, tables, vextra = learn_validated(run, abi_size, fixed, 'set:%d' % number, first_abi, 'set')
    if learned['result'] != 'learned':
        if verified_get and inverse_serializer(run, row, number, get_row, abi_size, views):
            return True
        row['result'] = learned['result']; row['validated_search'] = learned.get('validated'); return True
    fixed_all = fixed + vextra
    extra = [(label, bulk.synthetic_input(number, label, abi_size, fixed_all)) for label in float_labels(learned)]
    all_inputs = set_inputs(number, abi_size, fixed_all, views) + extra
    if tables:
        all_inputs.append(('validated_other', bulk.validated_other(bulk.synthetic_input(number, 'random1', abi_size, fixed_all), tables, vextra)))
    checks = improve(run, learned, all_inputs, 'set', abi_size, fixed_all, check_set(run, learned, all_inputs, []))
    if not verdict(learned, checks) and verified_get and affine_set_floats(learned, get_row):
        checks = check_set(run, learned, all_inputs, [])
    if not verdict(learned, checks) and tables and validated_flag_bits(run, learned, tables, all_inputs[0][1]):
        checks = check_set(run, learned, all_inputs, [])
    if not verdict(learned, checks) and clamped_points(run, learned, number, abi_size, fixed_all):
        checks = check_set(run, learned, all_inputs, [])
    if not verdict(learned, checks) and xor_fields(run, learned, all_inputs + [
            (label, bulk.synthetic_input(number, label, abi_size, fixed_all)) for label in ('random4', 'random5')]):
        checks = check_set(run, learned, all_inputs, [])
    if not verdict(learned, checks) and learned['unmapped'] and or_shift_words(run, learned, number, abi_size, fixed_all):
        checks = check_set(run, learned, all_inputs, [])
    if not verdict(learned, checks) and learned['unmapped'] and single_source_tables(run, learned, number, abi_size, fixed_all):
        checks = check_set(run, learned, all_inputs, [])
    if verdict(learned, checks) and index_lists(run, learned, number, abi_size, fixed_all):
        checks = check_set(run, learned, all_inputs, [])
    row.update(serialize=learned['segments'], serialize_rules=learned['rules'], serialize_unmapped=learned['unmapped'], refined=learned.get('refined'),
               body_size=learned['out_size'], abi_size=abi_size, fixed=fixed_all, verified_get_input=verified_get, checks=checks)
    if tables:
        row.update(validated={str(k): v for k, v in tables.items()})
    row['result'] = 'verified' if verdict(learned, row['checks']) else 'serialize_mismatch'
    if row['result'] == 'serialize_mismatch' and verified_get:
        learned_row = dict(row)
        if not inverse_serializer(run, row, number, get_row, abi_size, views):
            row.clear(); row.update(learned_row)  # keep the learned map's evidence
    if row['result'] == 'serialize_mismatch':
        repeat_check(run, row, all_inputs)
    return True


# ------------------------------------------------------------------ device path

def find_device_shape(bench, number, setting, abi_size=None):
    """First (count, condition size) for which the SDK sends a request; None otherwise."""
    outcomes = collections.Counter()
    shapes = [(ALL, None)] + [(1, size) for size in COND_SCAN]
    for count, size in shapes:
        cond = None if size is None else bulk.default_condition(size, 1) if size >= 4 else b''
        if setting:
            ok, error, _st, packets = bench.dwrite(number, count, cond, struct.pack('<I', abi_size or 4) + bytes(max(0, (abi_size or MAX_BODY) - 4)))
        else:
            ok, error, _out, _st, packets = bench.dread(number, count, cond)
        outcomes['ok' if ok else str(error)] += 1
        if packets:
            return {'count': count, 'cond_size': size, 'first_error': 0 if ok else error, 'packets': len(packets)}, outcomes
        if bench.faults > 8:
            break
    return None, outcomes


FAST_COND = (0,) + tuple(range(4, 2049, 4))
FAST_OUT = range(4, 16385, 4)
FAST_DVR = range(4, MAX_BODY + 1, 4)


def _sent(device):
    with device.lock:
        return any(n not in OTHER for _, n, _ in device.requests)


LARGE_LIMIT = 4 * 1024 * 1024  # largest dwOutBufferSize / dwInBufferSize of the large-size scan
# Measured as the reply-mode twin of GET_WORK_STATUS_V50 by tools/bulk_remote_capture.py twin.
LARGE_SKIP = frozenset({'NET_DVR_GET_WORK_STATUS'})
LARGE_CONDS = (0, 4)           # condition sizes of the large-size scan (none; one LE32 channel word)


def large_shape(bench, number, setting):
    """Eleventh pass: the exact-size scans stopped at 64 KiB, but some identifiers are sent
    only with a larger buffer (GET_ALL_PLAYLIST: GetDeviceConfig, 4-byte condition, output
    of at least 266200 bytes). GetDeviceConfig / SetDeviceConfig with dwCount 1 and the
    conditions of LARGE_CONDS, every size 65537..LARGE_LIMIT; the first size that sends a
    request (the smallest accepted: the structure size) is returned as a device shape.
    GetDVRConfig / SetDVRConfig are not scanned: they faulted at these sizes without a
    request (GET_RECORD_INFO) or with one whose reply could not be read (GET_WORK_STATUS)."""
    device = bench.device; device.take()
    buffer = C.create_string_buffer(LARGE_LIMIT + 65536); st = C.create_string_buffer(4096)
    conds = {size: C.create_string_buffer(bulk.default_condition(size, 1) + bytes(65536), size + 65536) if size else C.create_string_buffer(65536)
             for size in LARGE_CONDS}
    for size in range(MAX_BODY + 1, LARGE_LIMIT + 1):
        if setting:
            struct.pack_into('<I', buffer, 0, size)
        for csize, cond in conds.items():
            try:
                if setting:
                    bench.dput(bench.uid, number, 1, cond, csize, st, buffer, size)
                else:
                    bench.dget(bench.uid, number, 1, cond, csize, st, buffer, size)
            except OSError:
                bench.faults += 1; return None
            if _sent(device):
                device.take()
                return {'path': 'device', 'size': size, 'cond_size': csize, 'count': 1, 'how': 'large_size_scan'}
    return None


def fast_shape(bench, number, setting, cond_sizes=FAST_COND, out_sizes=FAST_OUT):
    """Second pass: exact-size scans without sleeps.

    Some identifiers are refused with error 17 unless the output (or parameter) size
    is exactly sizeof(structure) and the condition size exactly sizeof(condition):
    GetDVRConfig/SetDVRConfig with every size 4..64 KiB (step 4), then
    GetDeviceConfig/SetDeviceConfig with dwCount 1, every condition size 0..2048 (dwSize
    word first) times every output/parameter size 4..16 KiB. A request the SDK sends is
    recorded by the fake peer before the call returns, so no wait is needed. Returns
    ({'path', 'size', 'cond_size'} or None, outcome counts).
    """
    device = bench.device; device.take(); outcomes = collections.Counter()
    out = C.create_string_buffer(MAX_BODY); st = C.create_string_buffer(4096); returned = U32()

    def call(function):
        try:
            ok = function()
        except OSError:
            bench.faults += 1; outcomes['fault'] += 1; return False
        if not ok:
            outcomes[str(bench.sdk.last_error())] += 1
        return True
    for size in FAST_DVR:
        if setting:
            param = C.create_string_buffer(struct.pack('<I', size) + bytes(size - 4), size)
            alive = call(lambda: bench.put(bench.uid, number, 1, param, size))
        else:
            alive = call(lambda: bench.get(bench.uid, number, 1, out, size, C.byref(returned)))
        if _sent(device):
            device.take(); return {'path': 'dvr', 'size': size}, outcomes
        if not alive:
            break
    params = {}
    for csize in cond_sizes:
        cond = C.create_string_buffer(struct.pack('<I', csize) + bytes(csize - 4), csize) if csize >= 4 else None
        for size in out_sizes:
            if setting:
                if size not in params:
                    params[size] = C.create_string_buffer(struct.pack('<I', size) + bytes(size - 4), size)
                alive = call(lambda: bench.dput(bench.uid, number, 1, cond, csize, st, params[size], size))
            else:
                alive = call(lambda: bench.dget(bench.uid, number, 1, cond, csize, st, out, size))
            if _sent(device):
                device.take(); return {'path': 'device', 'size': size, 'cond_size': csize}, outcomes
            if not alive:
                break
        if bench.faults > 8:
            break
    return None, outcomes


def device_get(bench, row, number, shape=None):
    if shape is None:
        shape, outcomes = find_device_shape(bench, number, False)
        row['device_scan'] = {'shape': shape, 'outcomes': dict(outcomes)}
    else:
        row['device_scan'] = {'shape': shape, 'how': 'exact_size_scan'}
    if shape is None:
        return False
    row['path'] = 'device'
    count, csize = shape['count'], shape['cond_size']
    row['count'], row['cond_size'] = count, csize
    if count == 1 and not csize:
        return device_get_conditionless(bench, row, number)
    if count != 1 or not csize or csize < 4:
        # dwCount 0xFFFFFFFF ("all") or a condition without a channel word: record only.
        _ok, _error, _out, _st, packets = bench.dread(number, count, bulk.default_condition(csize, 1) if csize else None)
        row['requests'] = [fields(p) for p in packets]
        row['result'] = 'request_recorded_list_or_conditionless'
        if count == 0xFFFFFFFF and not csize:
            count_word_list(bench, row, number)
        return True
    sent = {}
    for channel in (1, 2):
        _ok, _error, _out, _st, packets = bench.dread(number, 1, bulk.default_condition(csize, channel))
        sent[channel] = [fields(p) for p in packets]
    row['requests_ch1'], row['requests_ch2'] = sent[1], sent[2]
    if len(sent[1]) != 1 or len(sent[2]) != 1 or sent[1][0]['command'] != sent[2][0]['command']:
        row['result'] = 'request_form_unclear'; return True
    first, second = sent[1][0], sent[2][0]
    row['wire'], row['family'] = first['command'], first['family']
    row['header_channel'] = 'cond' if (first['channel_be16'], second['channel_be16']) == (1, 2) else \
        'none' if first['channel_be16'] == second['channel_be16'] == 0 else None
    if row['header_channel'] is None:
        row['result'] = 'request_form_unclear'; return True
    wire = row['wire']
    fixed_cond = bulk.condition_fixed(csize)

    def run_cond(cond):
        _ok, _error, _out, _st, packets = bench.dread(number, 1, cond)
        return packets[0][32:] if len(packets) == 1 else None
    learned = learn(run_cond, csize, fixed_cond, 'cond:%d' % number, 'set')
    if learned['result'] != 'learned':
        row['result'] = 'condition_' + learned['result']; return True
    cond_inputs = [(label, bulk.synthetic_input(number, label, csize, fixed_cond)) for label in ('random1', 'random2', 'ones')]
    cond_checks = check(run_cond, learned, cond_inputs)
    if not verdict(learned, cond_checks) and xor_fields(run_cond, learned, cond_inputs + [
            (label, bulk.synthetic_input(number, label, csize, fixed_cond)) for label in ('random3', 'random4')]):
        cond_checks = check(run_cond, learned, cond_inputs)
    row.update(cond_serialize=learned['segments'], cond_rules=learned['rules'], tail_size=learned['out_size'],
               cond_checks=cond_checks)
    if not verdict(learned, row['cond_checks']) or learned['rules']:
        row['result'] = 'condition_serialize_mismatch'; return True
    return device_get_reply(bench, row, number, wire, bulk.default_condition(csize, 1))


ALL_LIST_GATE = {'byte': 65, 'bit': 5}  # login reply bit that switches the ALL lists to the count-word form
ALL_LIST_OUT = 65536


def count_word_list(bench, row, number):
    """dwCount 0xFFFFFFFF lists under login bit 5 of byte 65 (found by a one-bit-at-a-time
    scan of the login reply, 2026-11-30): the SDK sends one request (tail 0xFFFFFFFF) and
    reads the reply as BE32 n + n BE32 words. The structure extent is measured with an
    0xEE-filled output; every check body of bulk.count_word_input is compared (accepted
    outputs byte for byte, refusals by SDK error), and the status replies 13/2/0 against
    bulk.STATUS_ERRORS. True when the row was set verified_count_words."""
    gate = ALL_LIST_GATE
    device = oracle.FakeDevice(None, login=GatedLogin(gate['byte'], gate['bit']))
    try:
        with bench.sdk.login(device) as uid:
            gated = Bench(bench.sdk, device, uid); device.take()
            _ok, _e, _o, _s, packets = gated.dread(number, 0xFFFFFFFF, None, None, None)
            if len(packets) != 1 or fields(packets[0])['channel_be16'] != 0:
                return False
            first = fields(packets[0])
            wire = first['command']

            def read(body, status=1):
                ok, error, out, _st, _p = gated.dread(number, 0xFFFFFFFF, None, body, wire, out_size=ALL_LIST_OUT, status=status,
                                                     fill=0xEE, full=True)
                return ok, error, out
            ok, _e, out = read(b'')
            extent = len(out[:ALL_LIST_OUT].rstrip(b'\xee'))
            if not ok or extent < 8 or (extent - 4) % 4:
                return False
            capacity = (extent - 4) // 4
            checks = []
            for label in bulk.COUNT_WORD_LABELS:
                body = bulk.count_word_input(number, label, capacity)
                ok, error, out = read(body)
                try:
                    native, refused = bulk.count_words(body, capacity), None
                except bulk.BulkConfigError as refusal:
                    native, refused = None, refusal.sdk_error
                checks.append({'input': label, 'SDK_accepted': ok, 'sdk_error': None if ok else error,
                               'sdk_sha256': bulk.digest(out[:extent]) if ok else None,
                               'native_equal': out[:extent] == native if ok else refused == error})
            statuses = {str(status): read(b'', status)[1] for status in (13, 2, 0)}
    except oracle.LoginUnavailable:
        return False
    finally:
        device.close()
    row['count_word_form'] = {'login_require': gate, 'wire': wire, 'family': first['family'], 'tail_const': first['tail'],
                              'capacity': capacity, 'abi_size': extent, 'checks': checks, 'statuses': statuses}
    if all(c['native_equal'] for c in checks) and all(bulk.STATUS_ERRORS.get(int(k)) == v for k, v in statuses.items()):
        row['result'] = 'verified_count_words'
    return True


def device_get_conditionless(bench, row, number):
    """GetDeviceConfig with dwCount 1 and an EMPTY condition (non-NULL buffer, size 0;
    a NULL condition faulted): the request tail is a constant, checked twice."""
    sent = []
    for _ in range(2):
        _ok, _error, _out, _st, packets = bench.dread(number, 1, b'')
        sent.append([fields(p) for p in packets])
    row['requests_ch1'], row['requests_ch2'] = sent
    if len(sent[0]) != 1 or sent[0] != sent[1]:
        row['result'] = 'request_form_unclear'; return True
    first = sent[0][0]
    if first['channel_be16'] != 0:
        row['result'] = 'request_form_unclear'; return True
    row.update(wire=first['command'], family=first['family'], header_channel='none', tail_const=first['tail'],
               tail_size=len(first['tail']) // 2, cond_serialize=[])
    return device_get_reply(bench, row, number, row['wire'], b'')


def size_body(number, size, header, size_row):
    """The body the reply-size search accepted: a seeded random body, a framed zero body, or
    the synthetic probe body."""
    if size_row.get('how') == 'seeded':
        return seeded_body(number, size, header, size_row['seed'])
    if size_row.get('how') == 'zero_base':
        prefix = bulk.header_bytes(header, size)
        return prefix + bytes(size - len(prefix))
    return probe_body(number, size, header)


def zero_base_size(accepts, boundary):
    """Longest reply below ``boundary`` that the SDK accepts as the size word of one header
    form followed by zeros (content validated so that random bodies are all refused)."""
    for size in range(boundary - 1, 1, -1):
        for header in _headers(size):
            if header == 'none':
                continue
            prefix = bulk.header_bytes(header, size)
            if len(prefix) > size:
                continue
            if accepts(prefix + bytes(size - len(prefix))):
                return {'result': 'accepted', 'wire_size': size, 'header': header, 'how': 'zero_base', 'boundary': boundary}
    return None


def device_get_reply(bench, row, number, wire, cond1):
    """Reply shape, structure size and view of a device-path GET (condition ``cond1``)."""
    ok, error, _o, _s, _p = bench.dread(number, 1, cond1, b'', wire, status=13)
    row['status13_error'] = None if ok else error
    ok, error, _o, _s, _p = bench.dread(number, 1, cond1, b'', wire, status=1)
    row['empty_error'] = None if ok else error

    def probe(size, header):
        ok, error, _out, _st, _ = bench.dread(number, 1, cond1, probe_body(number, size, header), wire)
        return ok, error
    row['size'] = search_size(probe)
    if row['size']['result'] == 'no_accepted_length' and row['size'].get('boundary'):
        # Content validated: random seeds below the boundary, as for the dvr path.
        def read_seed(body):
            ok, _error, out, _st, _ = bench.dread(number, 1, cond1, body, wire)
            return ok
        seeded = seeded_size(None, number, wire, row['size']['boundary'], read_seed)
        if seeded:
            seeded['before'] = row['size']; row['size'] = seeded
        else:
            # Twelfth pass (GET_PREVIEW_SWITCH_CFG): the SDK accepts a framed reply only when the
            # rest of the body is zero. Zero bodies behind each size word, longest length first.
            zero = zero_base_size(read_seed, row['size']['boundary'])
            if zero:
                zero['before'] = row['size']; row['size'] = zero
    if row['size']['result'] != 'accepted':
        row['result'] = 'reply_shape_not_found'; return True
    size, header = row['size']['wire_size'], row['size']['header']
    return device_get_reply_from_size(bench, row, number, wire, cond1)


def device_get_reply_from_size(bench, row, number, wire, cond1):
    """Structure size and view of a device-path GET once ``row['size']`` holds an accepted shape."""
    size, header = row['size']['wire_size'], row['size']['header']
    body0 = size_body(number, size, header, row['size'])
    low, high = 1, MAX_BODY
    while low < high and bench.dout == MAX_BODY:  # minimal output buffer the SDK accepts = structure size
        middle = (low + high) // 2
        ok, _error, _out, _st, _ = bench.dread(number, 1, cond1, body0, wire, out_size=middle)
        if ok:
            high = middle
        else:
            low = middle + 1
    abi_size = low if bench.dout == MAX_BODY else bench.dout  # exact size required by the SDK
    if abi_size <= 1:
        # dwOutBufferSize is not checked (1 byte accepted): the structure is the extent the
        # SDK writes, measured with two output fills (a byte left unwritten inside it: none).
        outs = [bench.dread(number, 1, cond1, body0, wire, out_size=MAX_BODY, fill=f, full=True) for f in (0x00, 0xff)]
        if not (outs[0][0] and outs[1][0]):
            row['result'] = 'degenerate_empty_reply'; return True
        extent, holes = written_extent(outs[0][2], outs[1][2])
        row['out_size_unchecked'] = True
        if not extent or holes:
            # Sixteenth pass: the structure is what the SDK writes up to (guard page); the
            # bytes it leaves unwritten keep the caller's value and are zero in the views
            # (the SDK's output is read from a zeroed buffer, as the native view writes it).
            guarded = device_write_extent(bench, number, cond1, body0, wire)
            row['out_extent'] = {'guard_page': guarded, 'fill_extent': extent, 'holes': holes}
            if not guarded:
                row['unwritten_holes'] = holes
                row['result'] = 'degenerate_empty_reply'; return True
            first, second = (o[2][:guarded] for o in outs)
            row['out_extent']['unwritten'] = sum(1 for i in range(guarded) if first[i] != second[i])
            extent = guarded
        if extent > OUT_BUFFER:
            row['size']['abi_size'] = None; row['struct_size'] = extent; row['result'] = 'struct_too_large'; return True
        abi_size = extent
    ok, _error, _out, status, _ = bench.dread(number, 1, cond1, body0, wire, out_size=abi_size)
    row['size']['abi_size'] = abi_size if ok else None
    row['status_word'] = status.hex()
    if not ok or not size:
        row['result'] = 'degenerate_empty_reply'
        if abi_size > 1 and not row.get('frame_retry'):
            framed_retry(bench, row, number, wire, cond1, abi_size)
        return True
    fixed = [(0, bulk.header_bytes(header, size).hex())] if header != 'none' else []

    def run(body):
        ok, _error, out, _st, _ = bench.dread(number, 1, cond1, body, wire, out_size=abi_size, full=abi_size > MAX_BODY)
        return out[:abi_size] if ok else None
    row['header_rule'], row['header_checks'] = header_rule(run, size, header, number)
    learned = learn(run, size, fixed, 'get:%d' % number)
    tables, extra = {}, []
    if learned['result'] != 'learned':
        learned, tables, extra = learn_validated(run, size, fixed, 'get:%d' % number, body0)
    if learned['result'] != 'learned':
        row['result'] = 'pattern_rejected'; row['validated_search'] = learned.get('validated'); return True
    if row['size'].get('how') in ('seeded', 'zero_base') and not tables:
        found = find_validated(run, body0, size, held={k for o, v in fixed for k in range(o, o + len(bytes.fromhex(v)))})
        if found is None:
            row['result'] = 'pattern_rejected'; row['validated_search'] = 'too_many_validated_bytes'; return True
        tables = found[0]; extra = [(k, body0[k:k + 1].hex()) for k in sorted(tables)]
    inputs = get_check_inputs(number, size, header, fixed, tables, extra)
    checks = improve(run, learned, inputs, 'get', size, fixed + extra, check(run, learned, inputs))
    if not verdict(learned, checks) and xor_fields(run, learned, inputs + [
            ('seed%d' % seed, bulk._fixed(bulk.synthetic_body(number, seed, size, header), extra)) for seed in (4, 5)]):
        checks = check(run, learned, inputs)
    if not verdict(learned, checks) and split_lists(run, learned, size, fixed + extra):
        checks = check(run, learned, inputs)
    if not verdict(learned, checks) and cumulative_lists(run, learned, size, fixed + extra):
        # Dense bitmaps run past the structure (refused natively, not compared): more seeds.
        inputs = inputs + [('seed%d' % seed, bulk._fixed(bulk.synthetic_body(number, seed, size, header), extra)) for seed in range(4, 10)]
        checks = check(run, learned, inputs)
    for gate, values, _arms in learned.get('unions', []):
        # Union arms: their check bodies join the recorded checks (the fixture replays them).
        checks = checks + check(run, learned, [('unionarm:%d:%d:%d' % (gate, value, seed), bulk.union_arm_body(gate, value, seed, size, fixed + extra))
                                               for value in values for seed in SEEDS])
    row.update(view=learned['segments'], view_rules=learned['rules'], view_unmapped=learned['unmapped'], checks=checks,
               refined=learned.get('refined'))
    if tables:
        row.update(validated={str(k): v for k, v in tables.items()}, validated_fixed=extra)
    row['result'] = 'verified' if verdict(learned, row['checks']) else 'view_mismatch'
    if row['result'] == 'view_mismatch' and not row.get('frame_retry'):
        framed_retry(bench, row, number, wire, cond1, abi_size)
    return True


def split_lists(run, learned, size, fixed):
    """Twenty-first pass (GET_USERCFG_V40/V50/V51): the learner made one 'blistn1' list per
    user record over a region that really holds several lists, each from its own bitmap
    (GET_USERCFG_V40: 8 lists of 2048 bytes per 16384-byte region, bitmaps of 64 bits 16
    wire bytes apart). Measured on the first list segment, on a zero body: bit 0 of each
    wire byte from its origin up to the next segment's origin; a byte whose bit 0 shows as
    index 1 at some output position starts a list there; the bytes whose bit 0 shows as
    8 j + 1 at the same position belong to that bitmap. The layout found (list starts and
    bitmap origins relative to the segment) is applied to every list segment of the same
    length and width. True when segments were split; the checks decide."""
    lists = sorted((list(x) for x in learned['segments'] if x[2] == 'blistn1'), key=lambda x: x[0])
    if not lists:
        return False
    first = lists[0]
    span = (lists[1][3] - first[3]) if len(lists) > 1 else (first[4] + 7) // 8
    if span <= (first[4] + 7) // 8:
        return False
    run = retrying(run)
    base = bytearray(bulk._fixed(bytes(size), fixed))
    reference = run(bytes(base))
    if reference is None:
        return False
    starts, members = {}, {}
    for w in range(first[3], min(first[3] + span, size)):
        probe = bytearray(base); probe[w] |= 1
        out = run(bytes(probe))
        if out is None:
            continue
        changed = [k - k % 4 for k in range(first[0], first[0] + first[1]) if out[k] != reference[k]]
        if not changed:
            continue
        at = changed[0]
        value = struct.unpack_from('<I', out, at)[0]
        if value == 1:
            starts[at] = w
        elif value % 8 == 1:
            members.setdefault(at - 4 * 0, []).append(w)
    if len(starts) < 2:
        return False
    order = sorted(starts)
    lengths = {b - a for a, b in zip(order, order[1:])}
    if len(lengths) != 1:
        return False
    sub_len = lengths.pop()
    if first[0] + first[1] - order[-1] != sub_len or order[0] != first[0]:
        return False
    sub_bits = 8 * (1 + len([w for w in range(starts[order[0]] + 1, starts[order[0]] + 1 + (first[4] + 7) // 8)
                             if w in members.get(order[0], ())]))
    layout = [(at - first[0], starts[at] - first[3]) for at in order]
    segments = [list(x) for x in learned['segments'] if not (x[2] == 'blistn1' and x[1] == first[1] and x[4] == first[4])]
    for seg in lists:
        if seg[1] != first[1] or seg[4] != first[4]:
            segments.append(seg); continue
        for rel_out, rel_wire in layout:
            segments.append([seg[0] + rel_out, sub_len, 'blistn1', seg[3] + rel_wire, min(sub_bits, first[4])])
    learned['segments'] = sorted(segments, key=lambda x: x[0])
    learned['refined'] = list(learned.get('refined') or []) + ['split_lists']
    return True


def cumulative_lists(run, learned, size, fixed):
    """Eighteenth pass (GET_JPEG_CAPTURE_CFG_V40): the learner found a run of 'blistn1' lists
    (one per wire bitmap, uniform strides) but the views differ on bodies with many bits
    set. Measured on a zero body with bit 0 set in two consecutive bitmaps: the second
    list starts 4 bytes after its region when they are in the same group (the SDK keeps one
    write position per group and adds each region's start to it), at its region when a new
    group starts. The lists become one 'cumlists' segment; the 'x' and table cells the
    learner put inside the list area (indices that had run there) are dropped, copies and
    constants stay. The checks decide. True when the segment was added."""
    lists = sorted((list(x) for x in learned['segments'] if x[2] == 'blistn1'), key=lambda x: x[0])
    if len(lists) < 2:
        return False
    stride, wire_stride = lists[1][0] - lists[0][0], lists[1][3] - lists[0][3]
    if any(b[0] - a[0] != stride or b[3] - a[3] != wire_stride or b[1] != a[1] or b[4] != a[4] for a, b in zip(lists, lists[1:])):
        return False
    start, origin, list_bytes, bits = lists[0][0], lists[0][3], lists[0][1], lists[0][4]
    base = bytearray(bulk._fixed(bytes(size), fixed))
    run = retrying(run)
    groups = [0]
    for j in range(1, len(lists)):
        body = bytearray(base)
        body[origin + wire_stride * (j - 1)] |= 1; body[origin + wire_stride * j] |= 1
        out = run(bytes(body))
        if out is None:
            return False
        region = start + stride * j
        if struct.unpack_from('<I', out, region)[0] == 1:
            groups.append(j)
        elif struct.unpack_from('<I', out, region + 4)[0] != 1:
            return False
    end = len(run(bytes(base)) or b'')
    if not end:
        return False
    segment = [start, end - start, 'cumlists', origin, [len(lists), stride, list_bytes, bits, wire_stride, groups]]
    kept = [list(x) for x in learned['segments'] if x[2] != 'blistn1' and not (x[2] in ('x', 't') and x[0] >= start)]
    learned['segments'] = sorted(kept + [segment], key=lambda x: x[0])
    learned['unmapped'] = sum(x[1] for x in learned['segments'] if x[2] == 'x')
    learned['refined'] = list(learned.get('refined') or []) + ['cumulative_lists']
    return True


FRAME_FORMS = (('u16', 0), ('u32', 0), ('u16m2', 2), ('u16m4', 4), ('u32m4', 4))


def framed_retry(bench, row, number, wire, cond1, abi_size):
    """Thirteenth pass (GET_AUDIO_NAME on GetDeviceConfig with the 76-byte condition): the
    SDK accepted replies of every length, so the size search kept the longest unframed one,
    but it writes the structure only when a BE16 at the head is at least the structure size.
    When the view did not reproduce the SDK, the replies framed with the structure size
    (u16/u32 = S, u16m2/u16m4/u32m4 = S at length S + 2/4) are measured again with the
    standard steps; the first one verified replaces the row."""
    saved = dict(row)
    for header, extra_bytes in FRAME_FORMS:
        size = abi_size + extra_bytes
        if size < 4 or size > MAX_BODY:
            continue
        prefix = bulk.header_bytes(header, size)
        ok, _e, out, _s, _p = bench.dread(number, 1, cond1, prefix + bytes(size - len(prefix)), wire, out_size=abi_size)
        if not ok:
            continue
        trial = {k: v for k, v in saved.items() if k not in ('view', 'view_rules', 'view_unmapped', 'checks', 'refined', 'validated',
                                                            'validated_fixed', 'header_rule', 'header_checks', 'size', 'result')}
        trial['frame_retry'] = {'header': header, 'wire_size': size, 'before': saved.get('size')}
        trial['size'] = {'result': 'accepted', 'wire_size': size, 'header': header, 'how': 'framed_retry'}
        saved_dout = bench.dout
        bench.dout = abi_size
        try:
            device_get_reply_from_size(bench, trial, number, wire, cond1)
        finally:
            bench.dout = saved_dout
        if trial.get('result') == 'verified':
            row.clear(); row.update(trial)
            return True
    row['frame_retry'] = 'no framed form verified'
    return False


def device_set(bench, row, number, get_row, exact=None):
    shape = None
    if exact is not None:
        csize, abi_size = exact['cond_size'], exact['size']
        shape = {'count': 1, 'cond_size': csize, 'abi_size': abi_size, 'from': 'exact_size_scan'}
        if abi_size <= 4:
            # Sixteenth pass: SetDeviceConfig took any parameter size here, so the scan's first
            # accepted size says nothing; the structure is what the SDK reads (guard page),
            # or the paired device GET's structure when that one is longer (the GET writes
            # it whole, the SET ignores its tail: SET_JPEG_CAPTURE_CFG_V40).
            extent = device_read_extent(bench, number, csize)
            # A GET extent measured on the guard page counts even when its view is not verified
            # and its condition differs (GET_JPEG_CAPTURE_CFG_V40: no condition, 102160 bytes
            # written, view_mismatch).
            paired = ((get_row or {}).get('size') or {}).get('abi_size') if (get_row or {}).get('path') == 'device' \
                and ((get_row or {}).get('result') == 'verified' or ((get_row or {}).get('out_extent') or {}).get('guard_page')) else None
            row['param_extent'] = {'scan_size': abi_size, 'read_bytes': extent, 'paired_get_size': paired}
            if extent:
                abi_size = max(extent, paired or 0)
                shape = {'count': 1, 'cond_size': csize, 'abi_size': abi_size, 'from': 'guard_page_extent'}
        get_row = get_row if (get_row or {}).get('path') == 'device' and (get_row.get('size') or {}).get('abi_size') == abi_size \
            and get_row.get('cond_size') == csize else {}
    elif get_row and get_row.get('path') == 'device' and get_row.get('cond_size') is not None and (get_row.get('size') or {}).get('abi_size'):
        csize, abi_size = get_row['cond_size'], get_row['size']['abi_size']
        _ok, _error, _st, packets = bench.dwrite(number, 1, bulk.default_condition(csize, 1), struct.pack('<I', abi_size) + bytes(abi_size - 4))
        if packets:
            shape = {'count': 1, 'cond_size': csize, 'abi_size': abi_size, 'from': 'paired_get'}
    elif get_row and get_row.get('path') == 'device' and (get_row.get('cond_size') or 0) >= 4 and get_row.get('count') == 1:
        # Paired GET condition known, structure size not: scan the parameter dwSize.
        csize = get_row['cond_size']
        for abi_size in range(4, LINEAR_LIMIT + 1, 4):
            _ok, _error, _st, packets = bench.dwrite(number, 1, bulk.default_condition(csize, 1), struct.pack('<I', abi_size) + bytes(abi_size - 4))
            if packets:
                shape = {'count': 1, 'cond_size': csize, 'abi_size': abi_size, 'from': 'parameter_size_scan'}
                break
    if shape is None:
        row['device_scan'] = {'shape': None, 'note': 'needs the condition and structure size of a paired device GET'}
        return False
    row['path'] = 'device'; row['count'], row['cond_size'] = 1, csize; row['device_shape'] = shape
    verified_get = get_row.get('result') == 'verified'
    seeds = view_seeds(get_row) if verified_get else (0,) + SEEDS
    views = get_views(get_row, seeds) if verified_get else []
    keep = struct.pack('<I', abi_size)
    keep = keep if not views or views[0][:4] == keep else b''
    sent = {}
    for channel in (1, 2):
        abi = views[0] if views else keep + bytes(abi_size - len(keep))
        ok, error, status, packets = bench.dwrite(number, 1, bulk.default_condition(csize, channel), abi)
        sent[channel] = {'SDK_bool': ok, 'SDK_error': error, 'status_word': status.hex(), 'requests': [fields(p) for p in packets]}
    row['first_structure'] = {str(k): v for k, v in sent.items()}
    if len(sent[1]['requests']) != 1 or len(sent[2]['requests']) != 1:
        row['result'] = 'no_single_request'; return True
    first, second = sent[1]['requests'][0], sent[2]['requests'][0]
    row['wire'], row['family'] = first['command'], first['family']
    row['header_channel'] = 'cond' if (first['channel_be16'], second['channel_be16']) == (1, 2) else \
        'none' if first['channel_be16'] == second['channel_be16'] == 0 else None
    if row['header_channel'] is None:
        row['result'] = 'request_form_unclear'; return True
    fixed = bulk.condition_fixed(csize) + ([(csize, keep.hex())] if keep else [])

    def run(source):
        _ok, _error, _st, packets = bench.dwrite(number, 1, source[:csize], source[csize:])
        return packets[0][32:] if len(packets) == 1 else None
    learned = learn(run, csize + abi_size, fixed, 'set:%d' % number, 'set')
    tables, vextra = {}, []
    if learned['result'] == 'pattern_rejected':
        # Twelfth pass (SET_OBJECT_COLOR): the SDK validates some structure bytes; the first
        # structure it accepted (condition + dwSize + zeros, or the GET view) is the base.
        base = bulk.default_condition(csize, 1) + (views[0] if views else keep + bytes(abi_size - len(keep)))
        learned, tables, vextra = learn_validated(run, csize + abi_size, fixed, 'set:%d' % number, base, 'set')
    if learned['result'] != 'learned':
        row['result'] = learned['result']; row['validated_search'] = learned.get('validated'); return True
    fixed_all = fixed + vextra
    conds = [bulk.synthetic_input(number, 'random%d' % seed, csize, bulk.condition_fixed(csize)) for seed in seeds]
    inputs = [('sdk_view_of_synthetic_get_seed%d' % seed, cond + view) for seed, cond, view in zip(seeds, conds, views)] if views else []
    inputs += [(label, bulk.synthetic_input(number, label, csize + abi_size, fixed_all)) for label in SET_CHECKS + tuple(float_labels(learned))]
    if tables:
        inputs.append(('validated_other', bulk.validated_other(bulk.synthetic_input(number, 'random1', csize + abi_size, fixed_all), tables, vextra)))
    checks = improve(run, learned, inputs, 'set', csize + abi_size, fixed_all, check_set(run, learned, inputs, []))
    if not verdict(learned, checks) and xor_fields(run, learned, inputs + [
            (label, bulk.synthetic_input(number, label, csize + abi_size, fixed_all)) for label in ('random4', 'random5')]):
        checks = check_set(run, learned, inputs, [])
    row.update(serialize=learned['segments'], serialize_rules=learned['rules'], serialize_unmapped=learned['unmapped'], refined=learned.get('refined'),
               body_size=learned['out_size'], abi_size=abi_size, fixed=fixed_all, verified_get_input=bool(views), checks=checks)
    if tables:
        row.update(validated={str(k): v for k, v in tables.items()})
    row['result'] = 'verified' if verdict(learned, row['checks']) else 'serialize_mismatch'
    if row['result'] in ('verified', 'serialize_mismatch') and paired_index_lists(run, learned, csize, csize + abi_size, fixed_all, get_row):
        row['serialize'] = learned['segments']; row['refined'] = learned.get('refined')
        row['checks'] = check_set(run, learned, inputs, [])
        row['result'] = 'verified' if verdict(learned, row['checks']) else 'serialize_mismatch'
    if row['result'] == 'serialize_mismatch' and learned['unmapped'] == 0:
        terminated_list(run, row, learned, inputs, number, csize, csize + abi_size, fixed_all)
    if row['result'] == 'serialize_mismatch':
        repeat_check(run, row, inputs)
    return True


REPEATS = 8


def repeat_check(run, row, inputs):
    """Sixteenth pass: the same structure is sent REPEATS times. When the SDK bodies differ
    the SDK puts bytes on the wire that do not come from the input. This was first seen on
    SET_JPEG_CAPTURE_CFG_V40 measured with a 4-byte structure: 306 of 884 bytes differed, with
    7 distinct bodies in 8 identical calls. The cause was the SDK reading past the
    structure; ``device_read_extent`` now measures what it reads. The check stays as a guard
    against other memory read past the input."""
    outs = [run(inputs[0][1]) for _ in range(REPEATS)]
    outs = [o for o in outs if o is not None]
    if len({bytes(o) for o in outs}) < 2 or len({len(o) for o in outs}) != 1:
        return False
    varying = [k for k in range(len(outs[0])) if len({o[k] for o in outs}) > 1]
    row['repeat'] = {'input': inputs[0][0], 'calls': REPEATS, 'distinct': len({bytes(o) for o in outs}),
                     'varying_bytes': len(varying), 'first': varying[0], 'last': varying[-1]}
    row['result'] = 'sdk_nondeterministic_wire'
    return True


def paired_index_lists(run, learned, start, size, fixed, get_row):
    """Eighteenth pass (SET_JPEG_CAPTURE_CFG_V40): the paired GET writes index lists
    ('blistn1' or 'cumlists'); the SET reads them back into wire bitmaps. Random structures
    never hold a small index, so the learner sees constant zeros there. For each list
    region of the GET (and the next ones while they answer), on the zero structure:
    index 1 at the region start gives the wire byte of bit 0; the largest index that still
    sets its bit gives the width; the last slot that still counts gives the capacity;
    0xFFFFFFFF ends a list. Each region becomes an 'ilist' segment with ``first`` 1 (index
    1 = bit 0). True when a segment was added; the checks decide."""
    import bulk_config_refine as refine_mod
    view = (get_row or {}).get('view') or []
    lists = sorted((x for x in view if x[2] in ('blistn1', 'cumlists')), key=lambda x: x[0])
    if not lists:
        return False
    if lists[0][2] == 'cumlists':
        count, stride, list_bytes, bits = lists[0][4][:4]
        first_region = lists[0][0]
    else:
        count, stride, list_bytes, bits = len(lists), (lists[1][0] - lists[0][0]) if len(lists) > 1 else 0, lists[0][1], lists[0][4]
        first_region = lists[0][0]
    run = retrying(run)
    base = bulk.synthetic_input(0, 'zero', size, fixed)
    reference = run(base)
    if reference is None:
        return False

    def wire(words):
        data = bytearray(base)
        for offset, value in words:
            struct.pack_into('<I', data, start + offset, value)
        out = run(bytes(data))
        return None if out is None else [(i, out[i] ^ reference[i]) for i in range(len(out)) if out[i] != reference[i]]
    segments = [list(x) for x in learned['segments']]
    added = []
    i = 0
    while True:
        region = first_region + stride * i
        if start + region + 4 > size or (i >= count and not stride):
            break
        changed = wire([(region, 1)])
        if not changed or len(changed) != 1 or changed[0][1] != 1:
            break
        cell = changed[0][0]
        top = wire([(region, bits)])
        over = wire([(region, bits + 1)])
        last = wire([(region + list_bytes - 4, 1)])
        past = wire([(region + list_bytes, 1)]) if region + list_bytes + 4 <= size - start else None
        stop = wire([(region, 0xFFFFFFFF), (region + 4, 1)])
        if top != [(cell + (bits - 1) // 8, 1 << ((bits - 1) % 8))] or over or last != [(cell, 1)] or (past and past == [(cell, 1)]) or stop:
            break
        added.append([cell, (bits + 7) // 8, 'ilist', start + region, [list_bytes // 4, bits, None, 1]])
        i += 1
        if not stride:
            break
    if not added:
        return False
    for seg in added:
        replaced = refine_mod._replace(segments, seg[0], seg[1], [seg])
        if replaced is None:
            return False
        segments = replaced
    learned['segments'] = sorted(segments, key=lambda x: x[0])
    learned['refined'] = list(learned.get('refined') or []) + ['paired_index_lists']
    return True


def terminated_list(run, row, learned, inputs, number, start, size, fixed):
    """Sixteenth pass (SET_ALARM_RELATE): a list of LE32 structure entries ended by the first
    0xFFFFFFFF. Each 4-aligned structure field set to 0xFFFFFFFF alone on the first synthetic
    input shortens the body by 4 bytes per entry left out (entry i -> head + 4 i bytes). The
    list origin, its capacity, the wire offset of the entries (the head length) and the wire
    count word (the BE32 in the head that equals the number of entries sent) are measured;
    the checks cover the default inputs and terminated inputs at several indices."""
    base = bulk.synthetic_input(number, 'random1', size, fixed)
    default = run(base)
    if default is None:
        return False
    held = {k for o, v in fixed for k in range(o, o + len(bytes.fromhex(v)))}
    lengths = {}
    for offset in range(start, size - 3, 4):
        if held & set(range(offset, offset + 4)):
            continue
        out = run(bulk.sentinel_input(number, 'random1', size, fixed, (offset,)))
        if out is not None and len(out) != len(default):
            lengths[offset] = len(out)
    if not lengths:
        return False
    origin = min(lengths)
    head = lengths[origin]
    capacity = (len(default) - head) // 4
    if capacity < 1 or any(lengths.get(origin + 4 * i) != head + 4 * i for i in range(capacity)):
        row['terminated_list'] = {'result': 'not a terminated list', 'fields': len(lengths)}
        return False
    j = min(5, capacity - 1)
    cut = run(bulk.sentinel_input(number, 'random1', size, fixed, (origin + 4 * j,)))
    count_at = next((k for k in range(0, head - 3) if struct.unpack_from('!I', cut, k)[0] == j and struct.unpack_from('!I', default, k)[0] == capacity), None)
    if count_at is None:
        row['terminated_list'] = {'result': 'count word not found'}
        return False
    tlist = {'origin': origin, 'max': capacity, 'count_at': count_at, 'entries_at': head}
    spec = {'serialize': learned['segments'], 'serialize_rules': learned['rules'], 'body_size': learned['out_size'], 'tlist': tlist}

    def native(source):
        body = bulk.apply(spec['serialize'], source, spec['body_size'], spec['serialize_rules'])
        count = next((i for i in range(capacity) if struct.unpack_from('<I', source, origin + 4 * i)[0] == bulk.SENTINEL), capacity)
        body = bytearray(body[:head + 4 * count]); struct.pack_into('!I', body, count_at, count)
        return bytes(body)
    indices = sorted({0, 1, j, capacity // 2, capacity - 1})
    all_inputs = list(inputs) + [('sentinel:%d:%s' % (origin + 4 * i, label), bulk.sentinel_input(number, label, size, fixed, (origin + 4 * i,)))
                                 for i in indices for label in ('random1', 'random2', 'ones')]
    checks = []
    for label, source in all_inputs:
        actual = run(source)
        try:
            mine = native(source)
        except ValueError:
            checks.append({'input': label, 'SDK_accepted': actual is not None, 'sdk_sha256': bulk.digest(actual) if actual is not None else None,
                           'native_refused': True, 'native_equal': None}); continue
        checks.append({'input': label, 'SDK_accepted': actual is not None, 'sdk_sha256': bulk.digest(actual) if actual is not None else None,
                       'native_equal': actual == mine})
    row['checks'] = checks
    row['tlist'] = tlist
    compared = [c for c in checks if not c.get('native_refused')]
    row['result'] = 'verified' if compared and all(c['native_equal'] for c in compared) else 'serialize_mismatch'
    return row['result'] == 'verified'


# ------------------------------------------------------------------ std path

def std_probe(bench, row, number, setting, in_size=None, pair_cond=None):
    """Condition size (and, for SETs, input form) for which Get/SetSTDConfig sends a request."""
    outcomes = collections.Counter(); shape = None
    sizes = ([pair_cond] if pair_cond is not None else []) + [size for size in STD_SCAN if size != pair_cond]
    for size in sizes:
        cond = bulk.default_condition(size, 1) if size >= 4 else b''
        if setting:
            tries = [('xml', dict(data_type=1, data_in=SYNTHETIC_XML)), ('xml', dict(data_type=1, xml_in=SYNTHETIC_XML))] +                 [('struct', dict(data_in=struct.pack('<I', length) + bytes(length - 4))) for length in ((in_size,) if in_size and in_size >= 4 else ())] +                 [('struct', dict(data_size=length)) for length in (MAX_BODY, 0)]
        else:
            # XML mode last: some list GETs are only sent with byDataType 1 (alarm, face and snap records).
            tries = [('struct', dict(data_size=length)) for length in (MAX_BODY, 0)] + [('xml', dict(data_type=1, data_size=length)) for length in (MAX_BODY, 0)]
        for form, options in tries:
            options = dict(options); data_size = options.pop('data_size', None)
            ok, error, _xml, packets = bench.std(number, cond, data_size, setting, **options)
            outcomes['ok' if ok else str(error)] += 1
            if packets:
                shape = {'cond_size': size, 'data_size': data_size, 'form': form, 'first_error': 0 if ok else error}
                break
        if shape or bench.faults > 8:
            break
    row['std_scan'] = {'shape': shape, 'outcomes': dict(outcomes)}
    if shape is None:
        return False
    if not setting and shape['form'] == 'struct':
        # Smallest output buffer for which the SDK still sends the request: the structure size.
        cond = bulk.default_condition(shape['cond_size'], 1) if shape['cond_size'] >= 4 else b''
        low, high = 1, MAX_BODY
        while low < high:
            middle = (low + high) // 2
            _ok, _error, _xml, packets = bench.std(number, cond, middle, False)
            if packets:
                high = middle
            else:
                low = middle + 1
        row['struct_size'] = low if low > 1 else None  # 1: the output size is not checked
    row['path'] = 'std'; row['cond_size'] = csize = shape['cond_size']

    def cond_for(channel):
        return bulk.default_condition(csize, channel) if csize >= 4 else b''
    sent = {}
    for channel in (1, 2):
        if shape['form'] != 'struct':
            break  # XML input: recorded by xml_mode() with the input source it found
        ok, error, _xml, packets = bench.std(number, cond_for(channel), shape['data_size'] or MAX_BODY, setting)
        sent[channel] = {'SDK_bool': ok, 'SDK_error': error, 'requests': [text_fields(p) for p in packets]}
    row['std_requests'] = sent
    row['result'] = 'std_request_recorded'
    xml_mode(bench, row, number, setting, shape, cond_for)
    return True


SYNTHETIC_XML = (b'<?xml version="1.0" encoding="UTF-8"?><Synthetic version="2.0" '
                 b'xmlns="http://www.hikvision.com/ver20/XMLSchema"><id>7</id><enabled>true</enabled></Synthetic>')


def parse_tunnel(tail):
    """(request line, body) of a 0x1170xx tail in the STDXML form, or None."""
    if len(tail) < 20 or tail[:8] != bytes(8):
        return None
    blocks, offset = [], 8
    while offset < len(tail):
        if offset + 12 > len(tail):
            return None
        total, length = struct.unpack_from('!2I', tail, offset)
        if total != 12 + length or tail[offset + 8:offset + 12] != b'\1\0\0\0' or offset + total > len(tail):
            return None
        blocks.append(tail[offset + 12:offset + total]); offset += total
    # The request line is the first block; some identifiers send it without the final CRLF
    # (".../capabilities"): the template keeps the exact bytes either way.
    if not 1 <= len(blocks) <= 2 or not blocks[0].startswith((b'GET ', b'PUT ', b'POST ', b'DELETE ')):
        return None
    return blocks[0], blocks[1] if len(blocks) == 2 else b''


def template_of(lines):
    """Request-line template with ``{channel}`` from the lines sent for channels 1, 2 and 13."""
    one, two, thirteen = (line.decode('latin-1') for line in lines)
    if one.count('1') > 12:
        return None
    if one == two == thirteen:
        return one.replace('{', '{{').replace('}', '}}')
    parts = one.split('1')
    for mask in range(1, 1 << (len(parts) - 1)):
        pieces = [parts[0]]
        for index, part in enumerate(parts[1:]):
            pieces.append('{channel}' if mask >> index & 1 else '1'); pieces.append(part)
        candidate = ''.join(item.replace('{', '{{').replace('}', '}}') if item != '{channel}' else item for item in pieces)
        if all(candidate.format(channel=value) == text for value, text in ((1, one), (2, two), (13, thirteen))):
            return candidate
    return None


SLOT_ALNUM = b'abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789._-'


def _inserted(before, after, piece):
    """Index at which ``piece`` was inserted into ``before`` to give ``after``, or None."""
    if len(after) != len(before) + len(piece):
        return None
    index = next((k for k in range(len(before)) if before[k] != after[k]), len(before))
    return index if after == before[:index] + piece + before[index:] else None


def _escape(text):
    return text.decode('latin-1').replace('{', '{{').replace('}', '}}')


def render_slots(template, values):
    return template.format(**{name: value.decode('latin-1') for name, value in values.items()}).encode('latin-1')


def cond_decimal(run_text, csize, fixed, number):
    """Decimal slots of an XML-mode GET (ALARMIN_PARAM_LIST: zone ids): each LE32 word of
    the condition set alone to 7 either leaves the text unchanged or turns one '0000' into
    '0007'; consecutive words at consecutive 4-character positions form one slot
    ('%04u' per word). Every other condition byte must leave the text unchanged. Checked
    on random words 0..9999 (larger values overran the SDK's field: not compared)."""
    held = set()
    for offset, value in fixed:
        held |= set(range(offset, offset + len(bytes.fromhex(value))))
    base = bulk._fixed(bytes(csize), fixed)
    zero = run_text(base)
    if zero is None:
        return None
    found = []
    for offset in range(0, csize - 3, 4):
        if held & set(range(offset, offset + 4)):
            continue
        probe = bytearray(base); struct.pack_into('<I', probe, offset, 7)
        text = run_text(bytes(probe))
        if text is None:
            return None
        if text == zero:
            continue
        parts = [part for part in (0, 1) if text[part] != zero[part]]
        if len(parts) != 1:
            return None
        part = parts[0]; old, new = zero[part], text[part]
        position = next(k for k in range(len(old)) if old[k] != new[k]) - 3
        if position < 0 or len(old) != len(new) or old[position:position + 4] != b'0000' or \
                new != old[:position] + b'0007' + old[position + 4:]:
            return None
        found.append((offset, part, position))
    if not found:
        return None
    slots = []
    for offset, part, position in found:
        last = slots[-1] if slots else None
        if last and last['part'] == part and offset == last['offset'] + 4 * last['words'] and position == last['position'] + 4 * last['words']:
            last['words'] += 1
        else:
            slots.append({'offset': offset, 'part': part, 'position': position, 'words': 1})
    words_at = {offset + 4 * k for slot in slots for k, offset in [(k, slot['offset']) for k in range(slot['words'])]}
    for k in range(csize):
        if k in held or k - k % 4 in words_at:
            continue
        probe = bytearray(base); probe[k] = 0x43
        if run_text(bytes(probe)) != zero:
            return None
    templates = []
    for part in (0, 1):
        text = zero[part]; pieces = []; last = 0
        for number_k, slot in enumerate(slots):
            if slot['part'] != part:
                continue
            pieces.append(_escape(text[last:slot['position']])); pieces.append('{d%d}' % number_k)
            last = slot['position'] + 4 * slot['words']
        pieces.append(_escape(text[last:]))
        templates.append(''.join(pieces))
    decimal = [['d%d' % k, slot['offset'], slot['words']] for k, slot in enumerate(slots)]
    spec = {'cond_size': csize, 'decimal': decimal}
    rng = random.Random('decimal:%d' % number)
    cases = []
    for _ in range(6):
        cond = bytearray(rng.randbytes(csize))
        for offset in sorted(words_at):
            struct.pack_into('<I', cond, offset, rng.randrange(0, bulk.DECIMAL_MAX + 1))
        cases.append(bulk._fixed(bytes(cond), fixed))
    for value in (bulk.DECIMAL_MAX, 0, 1):
        cond = bytearray(base)
        for offset in words_at:
            struct.pack_into('<I', cond, offset, value)
        cases.append(bytes(cond))
    checks = []
    for cond in cases:
        values = {name: text.encode('ascii') for name, text in bulk.decimal_values(spec, cond).items()}
        native = (render_slots(templates[0], values), render_slots(templates[1], values))
        checks.append(run_text(cond) == native)
    if not all(checks):
        return None
    return {'decimal': decimal, 'template': templates[0], 'body_template': templates[1], 'checks': checks}


def cond_text(run_text, csize, fixed, number):
    """Text slots of an XML-mode GET whose request line / body carries bytes of the
    condition structure: each byte set alone to 'C' (others zero) either leaves the text
    unchanged or inserts one 'C' (start of a NUL-terminated string slot); the slot length
    is the longest run of 'C' the SDK inserts. Any other change: None (not a string).
    Checked on random alphanumeric and random nonzero strings."""
    held = set()
    for offset, value in fixed:
        held |= set(range(offset, offset + len(bytes.fromhex(value))))
    base = bulk._fixed(bytes(csize), fixed)
    zero = run_text(base)
    if zero is None:
        return None
    starts = []
    for k in range(csize):
        if k in held:
            continue
        probe = bytearray(base); probe[k] = 0x43
        text = run_text(bytes(probe))
        if text is None:
            return None
        if text == zero:
            continue
        place = [(part, _inserted(zero[part], text[part], b'C')) for part in (0, 1) if zero[part] != text[part]]
        if len(place) != 1 or place[0][1] is None:
            return None
        starts.append((k, place[0][0], place[0][1]))
    if not starts:
        return None
    slots = []
    for number_k, (k, part, position) in enumerate(starts):
        limit = min([s[0] for s in starts if s[0] > k] + [csize]) - k
        length = 0
        for m in range(1, limit + 1):
            probe = bytearray(base); probe[k:k + m] = b'C' * m
            text = run_text(bytes(probe))
            if text is None or _inserted(zero[part], text[part], b'C' * m) != position:
                break
            length = m
        slots.append(('s%d' % number_k, k, length, part, position))
    templates = []
    for part in (0, 1):
        text = zero[part]; pieces = []; last = 0
        for name, _k, _n, slot_part, position in sorted((x for x in slots if x[3] == part), key=lambda x: x[4]):
            pieces.append(_escape(text[last:position])); pieces.append('{%s}' % name); last = position
        pieces.append(_escape(text[last:]))
        templates.append(''.join(pieces))
    # Byte values the SDK copies verbatim into the text (each one between 'A' and 'B' in the
    # first slot wide enough): the native renderer accepts only those.
    verbatim = ['0'] * 256
    wide = next((x for x in slots if x[2] >= 4), None)
    if wide is not None:
        name, k, length, _part, _pos = wide
        for value in range(1, 256):
            cond = bytearray(base); piece = bytes((0x41, value, 0x42)); cond[k:k + 3] = piece
            values = {x[0]: (piece if x[0] == name else b'') for x in slots}
            text = run_text(bytes(cond))
            if text == (render_slots(templates[0], values), render_slots(templates[1], values)):
                verbatim[value] = '1'
    verbatim = ''.join(verbatim)
    allowed = bytes(v for v in range(256) if verbatim[v] == '1') or SLOT_ALNUM
    rng = random.Random('slots:%d' % number)
    checks = {}
    for label, alphabet in (('alnum', SLOT_ALNUM), ('verbatim', allowed)):
        good = []
        for _ in range(3):
            cond = bytearray(base); values = {}
            for name, k, length, _part, _pos in slots:
                if length < 2:
                    value = b''
                else:
                    value = bytes(rng.choice(alphabet) for _ in range(rng.randrange(1, length)))
                cond[k:k + length] = value + bytes(length - len(value)); values[name] = value
            text = run_text(bytes(cond))
            native = (render_slots(templates[0], values), render_slots(templates[1], values))
            good.append(text == native)
        checks[label] = good
    if not all(checks['alnum']) or not all(checks['verbatim']):
        return None
    return {'slots': [[name, k, length] for name, k, length, _p, _q in slots], 'template': templates[0],
            'body_template': templates[1], 'charset': verbatim if wide is not None else 'alnum', 'checks': checks}


def xml_mode(bench, row, number, setting, shape, cond_for):
    """byDataType 1: the XML travels as is. Request line template, body and reply passthrough."""
    lines, bodies, requests = [], [], {}
    # GET output size: some list GETs are refused with a large dwOutSize (measured: <= 64 accepted).
    out = shape['data_size'] if shape.get('form') == 'xml' and shape.get('data_size') is not None else MAX_BODY
    source = {'data_in': SYNTHETIC_XML}
    if setting:
        _ok, _error, _xml, packets = bench.std(number, cond_for(1), None, True, 1, data_in=SYNTHETIC_XML)
        parsed = parse_tunnel(packets[0][32:]) if len(packets) == 1 else None
        if parsed is None or parsed[1] != SYNTHETIC_XML:
            source = {'xml_in': SYNTHETIC_XML}
        row['xml_source'] = next(iter(source))
    for channel in (1, 2, 13):
        if setting:
            ok, error, _xml, packets = bench.std(number, cond_for(channel), None, True, 1, **source)
        else:
            ok, error, _xml, packets = bench.std(number, cond_for(channel), out, False, 1)
        requests[channel] = {'SDK_bool': ok, 'SDK_error': error, 'requests': [fields(p) for p in packets]}
        parsed = parse_tunnel(packets[0][32:]) if len(packets) == 1 else None
        if parsed is None:
            row['xml_mode'] = {'result': 'request_not_in_tunnel_form', 'requests': {k: {**v, 'requests': _compact_requests(v['requests'])} for k, v in requests.items()}}
            return
        lines.append(parsed[0]); bodies.append(parsed[1])
    first, second = requests[1]['requests'][0], requests[2]['requests'][0]
    mode = {'wire': first['command'], 'family': first['family'],
            'header_channel': 'cond' if (first['channel_be16'], second['channel_be16']) == (1, 2) else
            'none' if first['channel_be16'] == second['channel_be16'] == 0 else None,
            'template': template_of(lines), 'body_is_input_xml': all(body == SYNTHETIC_XML for body in bodies) if setting else None,
            'requests_ch1': _compact_requests(requests[1]['requests']), 'requests_ch2': _compact_requests(requests[2]['requests']),
            'requests_ch13': _compact_requests(requests[13]['requests'])}
    if requests[13]['requests'][0]['channel_be16'] != 13 and mode['header_channel'] == 'cond':
        mode['header_channel'] = None
    if not setting and row.get('cond_size') and (mode['template'] is None or any(bodies)) and mode['header_channel'] == 'none':
        # Request text built from string fields of the condition structure (picture ids,
        # firmware codes, zone lists): text slots measured byte by byte.
        def run_text(cond):
            _ok, _error, _xml, packets = bench.std(number, cond, out, False, 1)
            return parse_tunnel(packets[0][32:]) if len(packets) == 1 else None
        found = cond_text(run_text, row['cond_size'], bulk.condition_fixed(row['cond_size']), number)
        mode['slot_search'] = 'found' if found else 'none'
        if found:
            mode.update(template=found['template'], body_template=found['body_template'], slots=found['slots'],
                        charset=found['charset'], slot_checks=found['checks'])
        else:
            found = cond_decimal(run_text, row['cond_size'], bulk.condition_fixed(row['cond_size']), number)
            mode['decimal_search'] = 'found' if found else 'none'
            if found:
                mode.update(template=found['template'], body_template=found['body_template'], decimal=found['decimal'],
                            decimal_checks=found['checks'])
    reply = oracle.frame(7, 1, struct.pack('<3I', 12 + len(SYNTHETIC_XML), 0, 1) + SYNTHETIC_XML)
    if setting:
        ok, error, _xml, _p = bench.std(number, cond_for(1), None, True, 1, **source)
        mode['ack'] = {'SDK_bool': ok, 'SDK_error': error}
        ok, error, _xml, _p = bench.std(number, cond_for(1), None, True, 1, body=b'', wire=mode['wire'], status=13, **source)
        mode['status13_error'] = None if ok else error
        ok, error, _xml, _p = bench.std(number, cond_for(1), None, True, 1, body=b'', wire=mode['wire'], status=2, **source)
        mode['status2_error'] = None if ok else error
    else:
        ok, error, xml, _p = bench.std(number, cond_for(1), out, False, 1, body=reply[16:], wire=mode['wire'])
        mode['passthrough'] = {'SDK_bool': ok, 'SDK_error': error, 'xml_equal': xml[:len(SYNTHETIC_XML) + 1] == SYNTHETIC_XML + b'\0'}
        ok, error, _xml, _p = bench.std(number, cond_for(1), out, False, 1, body=b'', wire=mode['wire'], status=13)
        mode['status13_error'] = None if ok else error
    good = mode['template'] is not None and mode['header_channel'] is not None and \
        (mode.get('body_is_input_xml') if setting else mode['passthrough']['SDK_bool'] and mode['passthrough']['xml_equal'])
    mode['result'] = 'verified' if good else 'xml_mode_mismatch'
    row['xml_mode'] = mode
    if good:
        row['result'] = 'verified_xml_mode'


# ------------------------------------------------------------------ per identifier

DEGENERATE_DVR = frozenset({'degenerate_empty_reply'})
DEVICE_CONDITIONS = (76, 4)


def device_condition_get(bench, name, info, number):
    """GetDeviceConfig (dwCount 1) with the channel conditions of DEVICE_CONDITIONS: the
    first condition size and output size (4..16 KiB) that send a request, then the standard
    device-path measurement. The row when it is verified, else None."""
    for csize in DEVICE_CONDITIONS:
        cond = bulk.default_condition(csize, 1)
        for out_size in range(4, 16385, 4):
            _ok, error, _o, _s, packets = bench.dread(number, 1, cond, None, None, out_size=out_size)
            if packets:
                break
            if error != 17:
                continue
        else:
            continue
        row = {'name': name, 'sdk': number, 'family_group': info['family'], 'direction': info['direction'], 'path': None}
        saved = bench.dout
        bench.dout = MAX_BODY
        try:
            device_get(bench, row, number, {'count': 1, 'cond_size': csize, 'how': 'device_condition_after_degenerate_dvr'})
        finally:
            bench.dout = saved
        if row.get('result') == 'verified':
            return row
    return None


# GETs whose request changes under one login reply bit to a form the plain login does not
# reach (fourteenth pass, one-bit-at-a-time scan of the request forms): name -> (byte, bit).
LOGIN_VARIANTS = {'NET_DVR_GET_ALARMIN_PARAM_V50': (95, 7)}


def survey_with_login_variant(bench, name, info, get_row, hints):
    """survey(); for a LOGIN_VARIANTS row that is not verified with the plain login, the
    same survey under a login whose reply has the bit set. A verified variant replaces the
    row and records ``login_require`` (the native reader sends only under that login)."""
    row = survey(bench, name, info, get_row, hints)
    variant = LOGIN_VARIANTS.get(name)
    if variant is None or row.get('result') in ('verified', 'verified_xml_mode'):
        return row
    byte, bit = variant
    device = oracle.FakeDevice(None, login=GatedLogin(byte, bit))
    try:
        with bench.sdk.login(device) as uid:
            gated = Bench(bench.sdk, device, uid); device.take()
            gated_row = survey(gated, name, info, get_row, hints)
    except oracle.LoginUnavailable:
        return row
    finally:
        device.close()
    if gated_row.get('result') == 'verified':
        gated_row['login_require'] = {'byte': byte, 'bit': bit}
        gated_row['plain_login_row'] = {k: row.get(k) for k in ('result', 'path', 'wire', 'size')}
        return gated_row
    row['login_variant_row'] = {k: gated_row.get(k) for k in ('result', 'path', 'wire', 'size')}
    return row


def survey(bench, name, info, get_row, hints):
    number = info['sdk']
    row = {'name': name, 'sdk': number, 'family_group': info['family'], 'direction': info['direction'], 'path': None}
    if info['direction'] == 'GET':
        if dvr_get(bench, row, number):
            if row.get('result') in DEGENERATE_DVR:
                # Thirteenth pass (AUDIO_NAME; the maintenance session's VCA GETs, 18d0ef8):
                # GetDVRConfig returns TRUE without writing the structure, while GetDeviceConfig
                # with a channel condition sends the request in the SDK's internal form.
                alternative = device_condition_get(bench, name, info, number)
                if alternative is not None:
                    alternative['dvr_row'] = {k: row.get(k) for k in ('result', 'path', 'size')}
                    return alternative
            return row
        if device_get(bench, row, number) or std_probe(bench, row, number, False):
            return row
        shape, outcomes = fast_shape(bench, number, False)
        row['exact_scan'] = {'shape': shape, 'outcomes': dict(outcomes)}
        if shape and shape['path'] == 'dvr':
            bench.gout = shape['size']; row['out_size'] = shape['size']
            if dvr_get(bench, row, number):
                return row
        elif shape:
            bench.dout = shape['size']; row['out_size'] = shape['size']
            if device_get(bench, row, number, {'count': 1, 'cond_size': shape['cond_size'], 'how': 'exact_size_scan'}):
                return row
        if shape is None and name not in LARGE_SKIP:
            large = large_shape(bench, number, False)
            row['large_scan'] = large
            if large:
                bench.dout = large['size']; row['out_size'] = large['size']
                if device_get(bench, row, number, large):
                    return row
        row['result'] = 'refused_all_shapes'
        other_api(bench, row, number); return row
    abi_size = ((get_row or {}).get('size') or {}).get('abi_size') if (get_row or {}).get('path') == 'dvr' else None
    abi_size = abi_size or hints.get(name)
    if abi_size and abi_size < 4:
        # dwInBufferSize not checked by the SDK (a 1-byte structure was accepted): the
        # structure is the number of input bytes the SDK actually reads, the larger of the
        # bytes that change the request and the bytes read before the guard page.
        extent, guarded = set_extent(bench, number), dvr_read_extent(bench, number)
        row['in_size_unchecked'] = {'extent': extent, 'guard_page': guarded}
        abi_size = max([x for x in (extent, guarded) if x], default=None)
    if abi_size and dvr_set(bench, row, number, abi_size, get_row):
        return row
    if device_set(bench, row, number, get_row):
        return row
    pair_size = ((get_row or {}).get('size') or {}).get('abi_size') or (get_row or {}).get('struct_size')
    pair_cond = (get_row or {}).get('cond_size') if (get_row or {}).get('path') in ('std', 'device') else None
    if std_probe(bench, row, number, True, pair_size, pair_cond):
        return row
    shape, outcomes = fast_shape(bench, number, True)
    row['exact_scan'] = {'shape': shape, 'outcomes': dict(outcomes)}
    if shape and shape['path'] == 'dvr' and dvr_set(bench, row, number, shape['size'], get_row):
        return row
    if shape and shape['path'] == 'device' and device_set(bench, row, number, get_row, shape):
        return row
    row['result'] = 'refused_all_shapes' if abi_size is None else 'no_single_request'
    if row['result'] == 'refused_all_shapes':
        other_api(bench, row, number)
    return row


EXTENT_LIMIT = 65536


def set_extent(bench, number):
    """Input bytes SetDVRConfig reads when it does not check dwInBufferSize: the shortest
    prefix of a random 64 KiB structure after which other random bytes no longer change the
    request (binary search, confirmed with a third tail). None when unclear."""
    tails = [random.Random('extent:%d:%d' % (number, n)).randbytes(EXTENT_LIMIT) for n in range(3)]
    base = tails[0]

    def tail(data):
        _ok, _error, packets = bench.write(number, 1, data)
        return packets[0][32:] if len(packets) == 1 else None
    reference = tail(base)
    if reference is None or tail(base) != reference:
        return None
    low, high = 1, EXTENT_LIMIT
    while low < high:
        middle = (low + high) // 2
        if tail(base[:middle] + tails[1][middle:]) == reference:
            high = middle
        else:
            low = middle + 1
    if low >= EXTENT_LIMIT or tail(base[:low] + tails[2][low:]) != reference or (low > 1 and tail(base[:low - 1] + tails[1][low - 1:]) == reference):
        return None
    return low


GUARD_LIMIT = 1 << 20


class GuardPage:
    """GUARD_LIMIT read-write bytes followed by a PAGE_NOACCESS page: a buffer of n bytes at
    ``end - n`` faults on any access past its last byte."""

    def __enter__(self):
        kernel = self.kernel = C.WinDLL('kernel32', use_last_error=True)
        kernel.VirtualAlloc.restype = C.c_void_p
        kernel.VirtualAlloc.argtypes = [C.c_void_p, C.c_size_t, C.c_uint32, C.c_uint32]
        kernel.VirtualProtect.argtypes = [C.c_void_p, C.c_size_t, C.c_uint32, C.POINTER(C.c_uint32)]
        kernel.VirtualFree.argtypes = [C.c_void_p, C.c_size_t, C.c_uint32]
        self.base = kernel.VirtualAlloc(None, GUARD_LIMIT + 4096, 0x3000, 0x04)  # MEM_COMMIT|MEM_RESERVE, PAGE_READWRITE
        old = C.c_uint32()
        if not self.base or not kernel.VirtualProtect(self.base + GUARD_LIMIT, 4096, 0x01, C.byref(old)):  # PAGE_NOACCESS
            raise OSError('guard page not available')
        self.end = self.base + GUARD_LIMIT
        return self

    def __exit__(self, *exc):
        self.kernel.VirtualFree(self.base, 0, 0x8000)  # MEM_RELEASE


def smallest_clean(works, step):
    """Smallest size (a multiple of ``step``, up to GUARD_LIMIT) for which ``works`` holds and
    the next smaller size does not; None otherwise. ``works`` is monotonic: a buffer too short
    faults."""
    if not works(GUARD_LIMIT):
        return None
    low, high = step, GUARD_LIMIT
    while high - low > step:
        middle = (low + high) // 2 // step * step
        if works(middle):
            high = middle
        else:
            low = middle
    return high if works(high) and (high == step or not works(high - step)) else None


GUARD_FILLS = (0x00, 0x41)  # text fields are read up to their NUL: SET_SOCKS_CFG reads 169 zero bytes, 263 filled


def guarded_extent(call, step):
    """Largest, over GUARD_FILLS, of the smallest structure ending at the guard page that
    ``call(address, size)`` accepts (one request, no fault); dwSize = the size in the first
    word. A fill the SDK refuses is skipped. None when no fill is accepted."""
    found = []
    with GuardPage() as guard:
        for fill in GUARD_FILLS:
            def works(size):
                C.memset(guard.end - size, fill, size)
                C.memmove(guard.end - size, struct.pack('<I', size)[:size], min(size, 4))
                return call(C.c_void_p(guard.end - size), size)
            found.append(smallest_clean(works, step))
    found = [x for x in found if x]
    return max(found) if found else None


def request_parts(sent):
    """Twentieth pass (SET_CCDPARAMCFG_EX): a SET that sends several requests for one
    structure, with the same commands and tail sizes on channels 1 and 2. Each part keeps
    its command, family, tail size and header channel form (the channel, or one constant
    value). None when the requests are not such a sequence or a tail depends on the channel."""
    one, two = sent[1][2], sent[2][2]
    if len(one) < 2 or len(one) != len(two):
        return None
    parts = []
    for a, c in zip(one, two):
        if a['command'] != c['command'] or a['family'] != c['family'] or a['tail'] != c['tail'] and len(a['tail']) != len(c['tail']):
            return None
        if a['tail'] != c['tail']:
            return None
        header = 'channel' if (a['channel_be16'], c['channel_be16']) == (1, 2) else a['channel_be16'] if a['channel_be16'] == c['channel_be16'] else None
        if header is None:
            return None
        parts.append({'wire': a['command'], 'family': a['family'], 'size': len(a['tail']) // 2, 'header': header})
    return parts


def part_failures(bench, number, abi, parts):
    """How the SDK goes on when one part is answered with status 0, 2 or 13 (measured per
    part): the parts it still sends and its result. A part whose status 13 the SDK passes
    over (it sends the next parts and returns TRUE) is marked ``skip_unsupported``."""
    table = {}
    for index, part in enumerate(parts):
        for status in (0, 2, 13):
            bench.device.handlers.clear()
            bench.device.handlers[part['wire']] = lambda packet, device, s=status: oracle.frame(1, s, b'')
            buffer = C.create_string_buffer(abi, len(abi))
            ok, error = bench.guarded(lambda: bench.put(bench.uid, number, 1, buffer, len(abi)))
            sent = [fields(q)['command'] for q in bench.requests()]
            table['%d:%d' % (index, status)] = {'SDK_bool': ok, 'SDK_error': error, 'sent': len(sent)}
            if status == 13 and ok and len(sent) == len(parts):
                part['skip_unsupported'] = True
    bench.device.handlers.clear()
    return table


def device_read_extent(bench, number, csize):
    """Parameter bytes SetDeviceConfig reads (sixteenth pass: SET_JPEG_CAPTURE_CFG_V40 reads
    100132, SET_IPADDR_FILTERCFG_V50 1048, SET_SNAPINFO_CFG_V40 12, though all three accept
    a 4-byte dwInParamBufferSize and then put the bytes past it on the wire): the structure
    ends right before the guard page, a read past it faults (guarded_extent, 4-byte sizes)."""
    cond = C.create_string_buffer(bulk.default_condition(csize, 1), max(csize, 4)) if csize else None

    def sends(address, size):
        bench.device.handlers.clear()
        status = C.create_string_buffer(4096)
        _ok, error = bench.guarded(lambda: bench.dput(bench.uid, number, 1, cond, csize, status, address, size))
        return error != 'fault' and len(bench.requests()) == 1
    return guarded_extent(sends, 4)


def dvr_read_extent(bench, number):
    """Input bytes SetDVRConfig reads when it does not check dwInBufferSize, with the guard
    page (seventeenth pass: SET_PICCFG_V40 reads 77032 bytes, past the 64 KiB set_extent
    could see; SET_POE_CFG reads 17 bytes of a zero structure, set_extent saw 1)."""
    def sends(address, size):
        bench.device.handlers.clear()
        _ok, error = bench.guarded(lambda: bench.put(bench.uid, number, 1, address, size))
        return error != 'fault' and len(bench.requests()) >= 1  # several for a SET sent in parts
    return guarded_extent(sends, 1)


def device_write_extent(bench, number, cond, body, wire):
    """Output bytes GetDeviceConfig writes when it does not check dwOutBufferSize (sixteenth
    pass: GET_JPEG_CAPTURE_CFG_V40 writes 102160 bytes, GET_IPADDR_FILTERCFG_V50 1048,
    GET_SNAPINFO_CFG_V40 12). The two-fill extent cannot be used there: the SDK leaves bytes
    inside the structure unwritten (holes). The output buffer ends right before the guard
    page: the smallest size for which the call succeeds without a fault is the extent."""
    cbuf = C.create_string_buffer(cond + bytes(PAD), len(cond) + PAD)
    with GuardPage() as guard:
        def fits(size):
            C.memset(guard.end - size, 0, size)
            bench.reply(wire, body, 1)
            status = C.create_string_buffer(4096)
            ok, _error = bench.guarded(lambda: bench.dget(bench.uid, number, 1, cbuf, len(cond), status, C.c_void_p(guard.end - size), size))
            bench.requests()
            return ok
        return smallest_clean(fits, 1)


OTHER_SCAN = (0,) + tuple(range(4, 4097, 4))


def other_api(bench, row, number):
    """Classification only (nothing is mapped): an identifier every Get/Set*Config shape
    refused may belong to another SDK call. NET_DVR_StartRemoteConfig (in-buffer size
    0..4096 with dwSize first, no callback; the handle is stopped at once) and
    NET_DVR_GetDeviceStatus (dwCount 1 and 0xFFFFFFFF, condition 0..1024) are tried;
    the first shape that makes the SDK send a request is recorded."""
    start = bench.sdk.fn('NET_DVR_StartRemoteConfig', [I32, U32, P, U32, P, P], I32)
    stop = bench.sdk.fn('NET_DVR_StopRemoteConfig', [I32], I32)
    status = bench.sdk.fn('NET_DVR_GetDeviceStatus', [I32, U32, U32, P, U32, P, P, U32], I32)
    bench.device.handlers.clear(); bench.device.take()
    for size in OTHER_SCAN:
        buffer = C.create_string_buffer(struct.pack('<I', size) + bytes(max(0, size - 4)), max(4, size)) if size else None
        try:
            handle = start(bench.uid, number, buffer, size, None, None)
        except OSError:
            bench.faults += 1; break
        packets = bench.requests(.005)
        if handle >= 0:
            stop(handle); bench.device.take()
        if packets:
            first = fields(packets[0])
            row['other_api'] = {'api': 'NET_DVR_StartRemoteConfig', 'in_size': size, 'handle_ok': handle >= 0,
                                'command': first['command'], 'request_size': first['size']}
            row['result'] = 'remote_config_request'; return
    out = C.create_string_buffer(MAX_BODY); st = C.create_string_buffer(4096)
    for csize in (0,) + tuple(range(4, 1025, 4)):
        cond = C.create_string_buffer(bulk.default_condition(csize, 1), max(4, csize)) if csize else None
        for count in (1, ALL):
            try:
                status(bench.uid, number, count, cond, csize, st, out, MAX_BODY)
            except OSError:
                bench.faults += 1; return
            packets = bench.requests(.005)
            if packets:
                first = fields(packets[0])
                row['other_api'] = {'api': 'NET_DVR_GetDeviceStatus', 'count': count, 'cond_size': csize,
                                    'command': first['command'], 'request_size': first['size']}
                row['result'] = 'device_status_request'; return


def one(args):
    """Child process: one identifier; JSON row on stdout."""
    QUIET['on'] = bool(getattr(args, 'zero_bodies', False))
    info = json.loads(args.info) if getattr(args, 'info', None) else targets(implemented_families(args))[args.item]
    get_row = json.loads(sys.stdin.read() or 'null')
    try:
        with oracle.bench(args) as (sdk, device, uid):
            sdk.fn('NET_DVR_SetRecvTimeOut', [U32], I32)(1000)
            bench = Bench(sdk, device, uid); device.take()
            result = {'row': survey_with_login_variant(bench, args.item, info, get_row, set_size_hints()), 'DLL_sha256': sdk.dll_sha256}
            result['row']['sdk_faults'] = bench.faults
    except oracle.LoginUnavailable as error:
        result = {'login_unavailable': str(error)}
    sys.stdout.write('\nRESULT ' + json.dumps(result) + '\n')
    return 0


def child_options(args):
    """Bench options forwarded to every child (``--sdk-log-dir`` is honoured there)."""
    return ['--sdk-dir', args.sdk_dir] + (['--sdk-log-dir', args.sdk_log_dir] if getattr(args, 'sdk_log_dir', None) else []) +         (['--also-implemented', args.also_implemented] if getattr(args, 'also_implemented', None) else [])


def _child(args, item, get_row=None, zero_bodies=False, info=None):
    command = [sys.executable, str(Path(__file__).resolve()), 'one'] + child_options(args) + ['--item', item] + \
        (['--zero-bodies'] if zero_bodies else []) + (['--info', json.dumps(info)] if info else [])
    try:
        done = subprocess.run(command, input=json.dumps(get_row), capture_output=True, text=True, timeout=getattr(args, 'item_timeout', 1200))
    except subprocess.TimeoutExpired:
        return {'row': {'result': 'sdk_timeout'}}
    marker = [line for line in done.stdout.splitlines() if line.startswith('RESULT ')]
    if done.returncode != 0 or not marker:
        if done.returncode > 0xC0000000 and not zero_bodies:
            # A real SDK crash (Windows exception code): once more with zero reply bodies in
            # the size search, the content (not the shape) often triggers it.
            retry = _child(args, item, get_row, zero_bodies=True, info=info)
            retry.setdefault('row', {})['first_crash_exit_code'] = done.returncode
            return retry
        return {'row': {'result': 'sdk_crashed' if done.returncode > 0xC0000000 or done.returncode < 0 else 'capture_error',
                        'exit_code': done.returncode, 'stderr_tail': done.stderr[-400:]}}
    return json.loads(marker[-1][7:])


def _journal_path(journal, name):
    return Path(journal) / (name + '.json')


LOGIN_GATE_FIXTURE = ROOT / 'tests' / 'fixtures' / 'test_bulk_config_login_gate_fixtures.json'
LOGIN_GATE = {'byte': 86, 'bit': 7}
LOGIN_GATE_INPUTS = ('random1', 'random2', 'random3', 'ones')  # a text field may be empty in one of them


class GatedLogin(oracle.SyntheticLogin):
    """Synthetic login whose second reply has bit ``bit`` of device-info byte ``byte`` set."""
    def __init__(self, byte=None, bit=None):
        super().__init__(); self.byte, self.bit = byte, bit

    def reply(self, step, packet):
        out = super().reply(step, packet)
        if step == 0 or self.byte is None:
            return out
        out = bytearray(out); out[16 + self.byte] |= 1 << self.bit
        return bytes(out)


# Rows the maintenance capture saw transformed (de406fd) although login-gates did not with its
# four inputs: gated anyway (fail closed).
EXTRA_LOGIN_GATES = frozenset({'NET_DVR_SET_SNMPCFG_V30'})


# GETs whose request changes under a login bit (another command, reply not measured):
# GET_AID_RULECFG_V41 sends 0x115035 instead of 0x1000b5 with bit 3 of byte 64 (reported by
# the maintenance session, 18d0ef8; checked on the bench 2026-11-30, channels 1 and 2).
GET_LOGIN_GATES = {'NET_DVR_GET_AID_RULECFG_V41': {'byte': 64, 'bit': 3}}


def apply_get_login_gates(gets):
    for spec in gets.values():
        gate = GET_LOGIN_GATES.get(spec['name'])
        if gate:
            spec['login_gate'] = dict(gate)


def apply_login_gates(sets, stds):
    """``login_gate`` on the SET / STD SET layouts whose tail changed with bit 7 of login byte 86."""
    changed = set(EXTRA_LOGIN_GATES)
    if LOGIN_GATE_FIXTURE.is_file():
        rows = json.loads(LOGIN_GATE_FIXTURE.read_text(encoding='utf-8'))['rows']
        changed |= {row['name'] for row in rows.values() if row['changed']}
    for table in (sets, stds):
        for spec in table.values():
            if spec['name'] in changed and (table is sets or spec['direction'] == 'SET'):
                spec['login_gate'] = dict(LOGIN_GATE)


def login_gates(args):
    """SET requests with and without bit 7 of login device-info byte 86 (found by the
    maintenance capture, 2026-11-30: the SDK then transforms the SET tail). Every SET and
    STD SET layout is sent the same structure / XML under both logins; a different tail
    marks the row (``login_gate`` in the layouts: the native writer refuses when the bit is
    set). Writes test_bulk_config_login_gate_fixtures.json."""
    from localcamhub_app.cameras.hikvision import camera_native_bulk_config_layouts as layouts
    sdk = oracle.Sdk.load(args.sdk_dir)
    sdk.fn('NET_DVR_SetRecvTimeOut', [U32], I32)(1000)
    device = oracle.FakeDevice(None)
    tails = {}
    try:
        for label, login in (('plain', GatedLogin()), ('bit86_7', GatedLogin(LOGIN_GATE['byte'], LOGIN_GATE['bit']))):
            device.login = login
            with sdk.login(device) as uid:
                bench = Bench(sdk, device, uid)
                for number, spec in sorted(layouts.SETS.items()):
                    size = spec['abi_size']; sent = []
                    for kind in LOGIN_GATE_INPUTS:
                        abi = bulk.synthetic_input(number, kind, size, [(0, struct.pack('<I', size).hex())] if size >= 4 else [])
                        if spec['path'] == 'device':
                            cond = bulk.default_condition(spec['cond_size'], 1)
                            _ok, _e, _st, packets = bench.dwrite(number, spec.get('count', 1), cond, abi)
                        else:
                            _ok, _e, packets = bench.write(number, 1, abi)
                        sent.append([hashlib.sha256(p[32:]).hexdigest() for p in packets])
                    tails.setdefault(('set', number), {})[label] = sent
                for number, spec in sorted(layouts.STDS.items()):
                    if spec['direction'] != 'SET':
                        continue
                    cond = bulk.default_condition(spec['cond_size'], 1) if spec.get('cond_size') else None
                    _ok, _e, _x, packets = bench.std(number, cond, None, True, 1, xml_in=SYNTHETIC_XML)
                    tails.setdefault(('std', number), {})[label] = [[hashlib.sha256(p[32:]).hexdigest() for p in packets]]
    finally:
        device.close(); sdk.cleanup()
    rows = {}
    for (kind, number), item in sorted(tails.items()):
        table = layouts.SETS if kind == 'set' else layouts.STDS
        rows['%s:%d' % (kind, number)] = {'name': table[number]['name'], 'kind': kind, 'sdk': number,
                                          'plain': item.get('plain'), 'bit86_7': item.get('bit86_7'),
                                          'changed': item.get('plain') != item.get('bit86_7')}
    data = {'reference_sdk': 'HCNetSDK V6.1.9.4', 'loopback_peer_only': True, 'synthetic_only': True,
            'no_camera_contacted': True, 'date': time.strftime('%Y-%m-%d'), 'gate': LOGIN_GATE, 'rows': rows}
    LOGIN_GATE_FIXTURE.write_text(json.dumps(data, indent=1) + '\n', encoding='utf-8')
    changed = [row['name'] for row in rows.values() if row['changed']]
    print('changed with bit 7 of byte 86:', len(changed), 'of', len(rows)); print('\n'.join(changed))
    return 0


IPV6_FIXTURE = ROOT / 'tests' / 'fixtures' / 'test_bulk_config_ipv6_fixtures.json'
IPV6_CASES = ('::1.2.3.4', '::ffff:0.0.0.0', '::ffff:10.20.30.40', '::', '1::', '::1', '::2:0', '::ffff:0:1',
              '1:0:0:2::3', '1::2:0:0:3', 'fe80::1:0:0:1', '0:0:0:0:0:0:1:0', '2001:db8::', '::0.0.1.2',
              '0:0:0:0:1::', 'ffff::', '::fffe:1.2.3.4', 'a:b:c:d:e:f:1:2', '0:1:0:1:0:1:0:1', '::1:0:0:0')


def ipv6_text_capture(args):
    """IPv6 text the SDK writes for a 'v6' cell (GET_PU_STREAMCFG view) for edge-case
    addresses; the test compares camera_native_bulk_config.ipv6_text with it."""
    import ipaddress
    from localcamhub_app.cameras.hikvision import camera_native_bulk_config_layouts as layouts
    number = next(n for n, spec in sorted(layouts.GETS.items()) if spec['name'] == 'NET_DVR_GET_PU_STREAMCFG')
    spec = layouts.GETS[number]; cell = next(seg for seg in spec['view'] if seg[2] == 'v6')
    rows = {}
    with oracle.bench(args) as (sdk, device, uid):
        bench = Bench(sdk, device, uid)
        for text in IPV6_CASES:
            body = bytearray(bulk.synthetic_body(number, 1, spec['wire_size'], spec['header']))
            body[cell[3]:cell[3] + 16] = ipaddress.IPv6Address(text).packed
            ok, _error, abi, _ = bench.read(number, 1, bytes(body), spec['wire'])
            rows[ipaddress.IPv6Address(text).packed.hex()] = abi[cell[0]:cell[0] + cell[1]].split(b'\0', 1)[0].decode('ascii') if ok else None
    data = {'reference_sdk': 'HCNetSDK V6.1.9.4', 'loopback_peer_only': True, 'synthetic_only': True, 'no_camera_contacted': True,
            'date': time.strftime('%Y-%m-%d'), 'identifier': spec['name'], 'texts': rows}
    IPV6_FIXTURE.write_text(json.dumps(data, indent=1) + '\n', encoding='utf-8')
    for raw, text in rows.items():
        print(raw, text)
    return 0


def remeasure(args):
    """Size-word rule of every verified GET row of the journal with a size word, measured
    again and written into the row (no relearning): see header_rule."""
    journal = Path(args.journal).resolve()
    only = set(args.only.split(',')) if args.only else None
    with oracle.bench(args) as (sdk, device, uid):
        sdk.fn('NET_DVR_SetRecvTimeOut', [U32], I32)(1000)
        bench = Bench(sdk, device, uid); device.take()
        for path in sorted(journal.glob('NET_DVR_GET_*.json')):
            row = json.loads(path.read_text(encoding='utf-8'))
            if row.get('result') != 'verified' or (only and row['name'] not in only):
                continue
            number, wire = row['sdk'], row['wire']
            size, header, abi_size = row['size']['wire_size'], row['size']['header'], row['size']['abi_size']
            if row['path'] == 'dvr':
                def run(body):
                    ok, _error, abi, _ = bench.read(number, 1, body, wire)
                    return abi if ok else None
            else:
                cond1 = bulk.default_condition(row['cond_size'], 1) if row.get('cond_size') else b''

                def run(body):
                    ok, _error, out, _st, _ = bench.dread(number, 1, cond1, body, wire, out_size=abi_size)
                    return out[:abi_size] if ok else None
            row['header_rule'], row['header_checks'] = header_rule(run, size, header, number)
            path.write_text(json.dumps(row) + '\n', encoding='utf-8')
            print('%-48s %s' % (row['name'], row['header_rule']), flush=True)
    return 0


def capture(args):
    journal = Path(args.journal).resolve()
    if ROOT in journal.parents or journal == ROOT:
        raise SystemExit('The journal must be outside the repository.')
    journal.mkdir(parents=True, exist_ok=True)
    found = targets(implemented_families(args)); only = set(args.only.split(',')) if args.only else None
    for name in sorted(only or ()):
        # Explicit re-run of an identifier no longer listed as a target (the inventory now
        # credits it elsewhere): its journal row gives number, family and direction.
        path = _journal_path(journal, name)
        if name not in found and path.is_file():
            old = json.loads(path.read_text(encoding='utf-8'))
            found[name] = {'sdk': old['sdk'], 'family': old['family_group'], 'direction': old['direction'], 'from_journal': True}
    names = [n for n in sorted(found, key=lambda n: found[n]['sdk']) if not only or n in only]

    def run(name):
        path = _journal_path(journal, name)
        if path.is_file() and not args.redo:
            return name, json.loads(path.read_text(encoding='utf-8'))['result']
        get_row = None
        if found[name]['direction'] == 'SET':
            pair = _journal_path(journal, pair_name(name))
            get_row = json.loads(pair.read_text(encoding='utf-8')) if pair.is_file() else None
        result = _child(args, name, get_row, info=found[name] if found[name].get('from_journal') else None)
        if 'login_unavailable' in result:
            return name, 'NOT CAPTURED: ' + result['login_unavailable']
        row = dict(result['row'], name=name, sdk=found[name]['sdk'], family_group=found[name]['family'],
                   direction=found[name]['direction'], DLL_sha256=result.get('DLL_sha256'))
        path.write_text(json.dumps(row) + '\n', encoding='utf-8')
        return name, row['result']
    for direction in ('GET', 'SET'):
        batch = [n for n in names if found[n]['direction'] == direction]
        with concurrent.futures.ThreadPoolExecutor(max_workers=args.jobs) as pool:
            for name, result in pool.map(run, batch):
                print('%-52s %6d %s' % (name, found[name]['sdk'], result), flush=True)
                if result.startswith('NOT CAPTURED'):
                    # No bench login: nothing was captured. Fail loudly (nonzero exit).
                    print(result, file=sys.stderr)
                    return EXIT_LOGIN_UNAVAILABLE
    return 0


# ------------------------------------------------------------------ generate

GET_KEYS = ('name', 'path', 'wire', 'family', 'channel', 'count', 'cond_size', 'cond_serialize', 'tail_size', 'tail_const', 'header_channel',
            'status13_error', 'empty_error', 'tail_template', 'channel_offset', 'header_rule')
SET_KEYS = ('name', 'path', 'wire', 'family', 'channel', 'count', 'cond_size', 'header_channel', 'abi_size', 'body_size',
            'serialize', 'serialize_rules', 'inverse_view', 'inverse_rules', 'const_wire', 'inverse_dwsize', 'tlist', 'parts')


def _segments(value):
    # Lists of segments become tuples; lists of records (SET 'parts') stay dicts.
    return [item if isinstance(item, dict) else tuple(item) for item in value] if isinstance(value, list) else value


def layout_get(row):
    spec = {key: _segments(row[key]) for key in GET_KEYS if key in row and row[key] is not None}
    spec.update(wire_size=row['size']['wire_size'], header=row['size']['header'], abi_size=row['size']['abi_size'],
                view=_segments(row['view']), view_rules=_segments(row['view_rules']))
    if row.get('validated'):
        spec['validated'] = {int(k): v for k, v in row['validated'].items()}
    if row.get('validated_gate'):
        spec['validated_gate'] = {int(k): tuple(v) for k, v in row['validated_gate'].items()}
    if row.get('login_require'):
        spec['login_require'] = dict(row['login_require'])
    return spec


def layout_all_list(row):
    form = row['count_word_form']
    return {'name': row['name'], 'path': 'device', 'count': 0xFFFFFFFF, 'wire': form['wire'], 'family': form['family'],
            'tail_const': form['tail_const'], 'capacity': form['capacity'], 'abi_size': form['abi_size'],
            'login_require': dict(form['login_require'])}


def layout_set(row):
    spec = {key: _segments(row[key]) for key in SET_KEYS if key in row and row[key] is not None}
    if row.get('validated'):
        spec['validated'] = {int(k): v for k, v in row['validated'].items()}
    return spec


def layout_std(row):
    mode = row['xml_mode']
    spec = {'name': row['name'], 'direction': row['direction'], 'path': 'std', 'wire': mode['wire'], 'family': mode['family'],
            'header_channel': mode['header_channel'], 'template': mode['template'], 'cond_size': row['cond_size']}
    for key in ('status13_error', 'status2_error', 'slots', 'body_template', 'charset', 'decimal'):
        if mode.get(key) is not None:
            spec[key] = mode[key]
    return spec


def _compact_requests(packets):
    out = []
    for item in packets or []:
        item = dict(item)
        tail = item.pop('tail', None)
        if tail is not None:
            item['tail_len'] = len(tail) // 2; item['tail_sha256'] = hashlib.sha256(bytes.fromhex(tail)).hexdigest()
            if len(tail) <= 64:
                item['tail'] = tail
        out.append(item)
    return out


def fixture_row(row):
    keep = {key: row.get(key) for key in ('name', 'sdk', 'family_group', 'direction', 'path', 'result', 'sdk_faults')}
    for key in ('wire', 'family', 'channel', 'count', 'cond_size', 'header_channel', 'status13_error', 'empty_error',
                'abi_size', 'body_size', 'fixed', 'verified_get_input', 'tail_size', 'returned_unset', 'unwritten_holes', 'out_size_unchecked', 'in_size_unchecked', 'status_word', 'checks', 'cond_checks',
                'validated', 'validated_fixed', 'header_rule', 'header_checks', 'views_with_dwsize', 'validated_gate', 'count_gate',
                'login_require', 'plain_login_row'):
        if row.get(key) is not None:
            keep[key] = row[key]
    if row.get('size'):
        keep['size'] = {k: v for k, v in row['size'].items()}
    if row.get('ack_only') and row.get('path') == 'dvr':
        keep['requests_ch1'] = _compact_requests(row['ack_only']['requests_ch1'])
        keep['requests_ch2'] = _compact_requests(row['ack_only']['requests_ch2'])
    for key in ('requests_ch1', 'requests_ch2'):
        if row.get(key) and key not in keep:
            keep[key] = _compact_requests(row[key])
    if row.get('first_structure'):
        keep['first_structure'] = {k: dict(v, requests=_compact_requests(v['requests'])) for k, v in row['first_structure'].items()}
    for key in ('device_scan', 'std_scan', 'requests', 'xml_mode', 'xml_source', 'struct_size', 'fallback_commands', 'other_api', 'count_word_form'):
        if row.get(key) is not None:
            keep[key] = row[key] if key != 'requests' else _compact_requests(row[key])
    if keep.get('xml_mode'):
        keep['xml_mode'] = {k: ([{f: v for f, v in item.items() if f != 'tail' or len(v) <= 64} for item in value]
                                if k.startswith('requests') and isinstance(value, list) else value) for k, value in keep['xml_mode'].items()}
    if row.get('std_requests') and row['result'] != 'verified_xml_mode':
        keep['std_requests'] = {k: dict(v, requests=[dict(item, tail_text=item['tail_text'][:160]) for item in v['requests']])
                                for k, v in row['std_requests'].items()}
    for key in ('view', 'serialize'):
        if row.get(key) is not None:
            keep[key + '_sha256'] = hashlib.sha256(json.dumps(row[key]).encode()).hexdigest()
    verified = row.get('result') in ('verified', 'verified_xml_mode')
    for key in ('checks', 'cond_checks'):
        if keep.get(key) and verified:
            # Verified rows: every compared input matched; keep the input label and the SDK digest.
            keep[key] = [{k: v for k, v in item.items() if k in ('input', 'sdk_sha256', 'native_refused')} for item in keep[key]]
    for key in ('device_scan', 'std_scan'):
        if keep.get(key) and verified:
            keep[key] = {'shape': keep[key].get('shape')}
    return keep


class _Stub:
    """Header framing of camera_native.Session.command only (no session secrets)."""
    def command(self, number, tail=b''):
        return struct.pack('!4I', 32 + len(tail), bulk.FAMILY, 0, number) + bytes(16) + tail


def _same(packet, captured):
    tail = packet[32:]
    return (len(packet), struct.unpack_from('!I', packet, 4)[0], struct.unpack_from('!I', packet, 12)[0],
            struct.unpack_from('!H', packet, 30)[0], tail.hex()) == \
        (captured['size'], captured['family'], captured['command'], captured['channel_be16'], captured['tail'])


def cross_check(rows, gets, sets, stds):
    """Rebuild every captured request of a verified row with the native builders; a row
    whose request differs from the SDK's is demoted (``request_mismatch``). Returns True
    when something was demoted (the tables must then be rebuilt)."""
    bulk.GETS.clear(); bulk.GETS.update(gets); bulk.SETS.clear(); bulk.SETS.update(sets)
    bulk.STDS.clear(); bulk.STDS.update(stds)
    stub = _Stub(); demoted = False
    for row in rows.values():
        number = row['sdk']; good = True
        try:
            if row['result'] == 'verified' and row['direction'] == 'GET':
                sent = row['ack_only'] if row['path'] == 'dvr' else row
                good = all(_same(bulk.request(stub, gets[number], channel), sent['requests_ch%d' % channel][0]) for channel in (1, 2))
            elif row['result'] == 'verified':
                get_row = rows.get(pair_name(row['name']))
                if row.get('verified_get_input'):
                    abi = bulk.sdk_view(get_row['sdk'], bulk.synthetic_body(get_row['sdk'], view_seeds(get_row, 1)[0], get_row['size']['wire_size'], get_row['size']['header']))
                    if row.get('views_with_dwsize'):
                        abi = struct.pack('<I', len(abi)) + abi[4:]
                elif row['abi_size'] >= 4:
                    abi = struct.pack('<I', row['abi_size']) + bytes(row['abi_size'] - 4)
                else:
                    abi = bytes(row['abi_size'])  # 1..3-byte extents: no dwSize word (as dvr_set sent them)
                if row.get('parts'):
                    for channel in (1, 2):
                        packets = bulk.part_requests(stub, sets[number], channel, bulk.wire_body(number, abi))
                        captured = row['first_structure'][str(channel)]['requests']
                        good = good and len(packets) == len(captured) and all(_same(q, c) for q, c in zip(packets, captured))
                    if not good:
                        row['result'] = 'request_mismatch'; demoted = True
                    continue
                for channel in (1, 2):
                    captured = row['first_structure'][str(channel)]['requests'][0]
                    if row['path'] == 'device':
                        cond = bulk.default_condition(row['cond_size'], channel)
                        packet = bulk.request(stub, sets[number], channel, bulk.wire_body(number, abi, cond), cond=cond)
                    else:
                        packet = bulk.request(stub, sets[number], channel, bulk.wire_body(number, abi))
                    good = good and _same(packet, captured)
            elif row['result'] == 'verified_xml_mode':
                mode = row['xml_mode']
                body = SYNTHETIC_XML if row['direction'] == 'SET' else b''
                for channel in (1, 2, 13):
                    captured = mode['requests_ch%d' % channel][0]
                    cond = bulk.default_condition(row['cond_size'], channel) if mode.get('slots') or mode.get('decimal') else None
                    packet = bulk.std_request(stub, stds[number], channel, body, cond=cond)
                    tail = packet[32:]
                    good = good and (len(packet), struct.unpack_from('!I', packet, 4)[0], struct.unpack_from('!I', packet, 12)[0],
                                     struct.unpack_from('!H', packet, 30)[0], len(tail), hashlib.sha256(tail).hexdigest()) == \
                        (captured['size'], captured['family'], captured['command'], captured['channel_be16'], captured['tail_len'], captured['tail_sha256'])
            else:
                continue
        except (ValueError, KeyError, IndexError, bulk.BulkConfigError) as error:
            good = False; row['cross_check_error'] = type(error).__name__
        if not good:
            row['result'] = 'request_mismatch'; demoted = True
    return demoted


def write_all(outputs):
    """Write every generated file to a temporary sibling first and replace the targets
    only once all of them were produced (no partial fixture, layout or coverage)."""
    temporary = {}
    try:
        for path, text in outputs.items():
            temp = path.with_name(path.name + '.tmp')
            temp.write_text(text, encoding='utf-8', newline='\n'); temporary[path] = temp
        for path, temp in temporary.items():
            os.replace(temp, path)
    finally:
        for temp in temporary.values():
            if temp.exists():
                temp.unlink()


def layout_std_struct(row):
    return {'name': row['name'], 'direction': 'SET', 'path': 'std_struct', 'wire': row['wire'], 'family': row['family'],
            'header_channel': row['header_channel'], 'template': row['template'], 'cond_size': row['cond_size'],
            'size': row['spec']['size'], 'root': row['spec']['root'], 'version': row['spec']['version'],
            'fields': row['spec']['fields']}


def struct_requests_match(row):
    """Generate-time cross-check of a structure-mode row: the native request built from
    the zero structure must equal the SDK's for channels 1, 2 and 13 (the capture's
    element map is learned on channel 1 only)."""
    spec = layout_std_struct(row)
    zero = dict(bulk.std_struct_inputs(row['sdk'], spec))['zero']
    for channel in (1, 2, 13):
        captured = row['requests'][str(channel)][0]
        packet = bulk.std_request(_Stub(), spec, channel, bulk.std_struct_xml(spec, zero))
        tail = packet[32:]
        if (len(packet), struct.unpack_from('!I', packet, 4)[0], struct.unpack_from('!I', packet, 12)[0],
                struct.unpack_from('!H', packet, 30)[0], len(tail), hashlib.sha256(tail).hexdigest()) !=                 (captured['size'], captured['family'], captured['command'], captured['channel_be16'], captured['tail_len'], captured['tail_sha256']):
            return False
    return True


def struct_fixture_row(row):
    keep = {key: row.get(key) for key in ('name', 'sdk', 'result', 'cond_size', 'in_size', 'wire', 'family', 'header_channel', 'template',
                                         'requests', 'checks')}
    if row.get('spec'):
        keep['spec_sha256'] = hashlib.sha256(json.dumps(row['spec'], sort_keys=True).encode()).hexdigest()
    return {k: v for k, v in keep.items() if v is not None}


def generate(args):
    journal = Path(args.journal)
    rows = {}
    for path in sorted(journal.glob('NET_DVR_*.json')):
        row = json.loads(path.read_text(encoding='utf-8')); rows[row['name']] = row
    structs = {}
    for path in sorted(journal.glob('std_struct_*.json')):
        row = json.loads(path.read_text(encoding='utf-8')); structs[row['name']] = row
    found = targets()
    for name, row in rows.items():  # rows verified by an earlier capture stay covered
        found.setdefault(name, {'sdk': row['sdk'], 'family': row['family_group'], 'direction': row['direction']})
    missing = sorted(set(found) - set(rows))
    if missing and not args.allow_partial:
        # Never replace the committed layouts/fixture/coverage with a partial journal.
        print('Journal incomplete (%d targets not captured, e.g. %s): nothing written.' % (len(missing), missing[0]), file=sys.stderr)
        return EXIT_INCOMPLETE
    while True:
        gets = {row['sdk']: layout_get(row) for row in rows.values() if row['direction'] == 'GET' and row['result'] == 'verified'}
        sets = {row['sdk']: layout_set(row) for row in rows.values() if row['direction'] == 'SET' and row['result'] == 'verified'}
        stds = {row['sdk']: layout_std(row) for row in rows.values() if row['result'] == 'verified_xml_mode'}
        apply_login_gates(sets, stds)
        apply_get_login_gates(gets)
        if not cross_check(rows, gets, sets, stds):
            break
    lines = ['# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception',
             '"""GENERATED by tools/bulk_config_capture.py generate. Do not edit by hand.', '',
             'Byte layouts measured from the original HCNetSDK V6.1.9.4 on a loopback fake peer with',
             'synthetic data only. Segments: (start, length, kind, origin, step); kind "w" copies',
             'input bytes (step +1 or -1), kind "c" writes the constant ``origin``, "v4"/"v6" write',
             'four/sixteen input bytes as IPv4/IPv6 text. Device-path SET segments index the',
             'condition structure followed by the parameter structure. STDS: Get/SetSTDConfig in XML',
             'mode (byDataType 1): ISAPI request-line template, wire command, family, header channel.',
             'Second-pass kinds (value sweeps): "z" NUL-terminated string, "a4"/"a6" IPv4/IPv6 text to',
             'binary, "bl"/"b1" bit fields, "t" value table, "g16"/"g32" single-precision floats.',
             'Third-pass kinds: "f16k" two-branch float, "f32t"/"f32r" BE32 floats, "tor" OR tables,',
             '"sbd"/"sba" sequential bit words; reply prefix "z32" = zero first DWORD.',
             'STD_STRUCTS: SetSTDConfig structure mode (byDataType 0), flat XML documents only',
             '(tools/bulk_config_std_struct.py).', '"""', '']
    for row in structs.values():
        if row.get('result') == 'verified' and not struct_requests_match(row):
            row['result'] = 'request_mismatch'  # e.g. a channel the SDK writes into the XML body
    std_structs = {row['sdk']: layout_std_struct(row) for row in structs.values() if row.get('result') == 'verified'}
    all_lists = {row['sdk']: layout_all_list(row) for row in rows.values() if row['result'] == 'verified_count_words'}
    lines[-2:-1] = ['ALL_LISTS: dwCount 0xFFFFFFFF lists in the count-word form, read only under the login bit',
                    '``login_require`` (camera_native_bulk_config.read_all_list).', '"""']
    for label, table in (('GETS', gets), ('SETS', sets), ('STDS', stds), ('STD_STRUCTS', std_structs), ('ALL_LISTS', all_lists)):
        lines.append('%s = {' % label)
        for number in sorted(table):
            lines.append('    %d: %r,' % (number, table[number]))
        lines.extend(['}', ''])
    outputs = {LAYOUT_MODULE: '\n'.join(lines)}
    dll = next((row.get('DLL_sha256') for row in rows.values() if row.get('DLL_sha256')), None)
    data = {'reference_sdk': 'HCNetSDK V6.1.9.4', 'DLL_sha256': dll, 'loopback_peer_only': True, 'synthetic_only': True,
            'no_camera_contacted': True, 'date': time.strftime('%Y-%m-%d'),
            'compared_fields': 'tail, size, command word, family word, header bytes 30:32 (not bytes 24:30 nor the auth word)',
            'set_check_inputs': list(SET_CHECKS), 'synthetic_xml': SYNTHETIC_XML.decode('ascii'), 'not_captured': missing,
            'std_struct_rows': {name: struct_fixture_row(structs[name]) for name in sorted(structs)},
            'rows': {name: fixture_row(rows[name]) for name in sorted(rows, key=lambda n: rows[n]['sdk'])}}
    rows_json = data.pop('rows')
    text = json.dumps(data, indent=1)[:-2] + ',\n "rows": {\n' + ',\n'.join(
        '  %s: %s' % (json.dumps(name), json.dumps(row, separators=(',', ':'))) for name, row in rows_json.items()) + '\n }\n}\n'
    outputs[FIXTURE] = text
    outputs[COVERAGE] = json.dumps(keep_foreign_rows(coverage_rows(rows, found, structs)), indent=1) + '\n'
    write_all(outputs)
    print('Written %s (%d GET, %d SET, %d STD layouts), %s, %s; %d not captured' % (LAYOUT_MODULE.name, len(gets), len(sets), len(stds), FIXTURE.name, COVERAGE.name, len(missing)))
    print(collections.Counter((row['direction'], row.get('path'), row['result']) for row in rows.values()))
    return 0


OTHER_DEVICE = frozenset({'other_device', 'vca_analytics', 'face_db'})
DEVICE_NOTE = ' Matches the SDK, but no device of this family exists to verify it on hardware.'
BLOCKERS = {
    'view_mismatch': 'the learned wire->structure map did not match the SDK on every synthetic body (non-copy conversion)',
    'serialize_mismatch': 'the learned structure->wire map did not match the SDK on every synthetic structure (text or computed fields)',
    'reply_shape_not_found': 'no single reply length accepted by the SDK (no error 6/43 boundary, or every size word refused)',
    'pattern_rejected': 'the SDK rejected the index-pattern bodies (content validation of some field)',
    'degenerate_empty_reply': 'the SDK accepted an empty body or reported no structure: nothing to map',
    'request_form_unclear': 'channel placement or command word differed between channel 1 and 2 in an unmodelled way',
    'no_single_request': 'the SDK sent no single request for the measured structure size',
    'refused_all_shapes': 'GetDVRConfig/SetDVRConfig, GetDeviceConfig/SetDeviceConfig (dwCount 1, condition 0..2048) and '
                          'GetSTDConfig/SetSTDConfig (condition 0..1024) all refused locally (error 17 or other) without a request',
    'std_request_recorded': 'the SDK tunnels an ISAPI request (recorded); its XML <-> structure conversion is not reproduced',
    'request_recorded_list_or_conditionless': 'list form (dwCount 0xFFFFFFFF or no channel condition): request recorded, reply list format not measured',
    'request_mismatch': 'the native request builder did not reproduce a captured SDK request (generate-time cross-check)',
    'condition_serialize_mismatch': 'condition structure serialization not reproduced byte for byte',
    'condition_pattern_rejected': 'the SDK rejected patterned condition structures',
    'sdk_crashed': 'the SDK process crashed on synthetic input (recorded, skipped)',
    'remote_config_request': 'every Get/Set*Config shape refused; the SDK sends this identifier through '
                             'NET_DVR_StartRemoteConfig (long connection, start request recorded): its block replies and '
                             'GetNextRemoteConfig output are not measured (camera_native_remote_config has no measured form)',
    'device_status_request': 'every Get/Set*Config shape refused; the SDK sends this identifier through '
                             'NET_DVR_GetDeviceStatus (request recorded): its reply format is not measured',
    'sdk_timeout': 'the SDK did not return within the bench timeout',
    'sdk_nondeterministic_wire': 'the SDK sent different bodies for the same structure (bytes not taken from the input, '
                                 'read past the structure given): no native serializer can match it byte for byte',
    'output_size_varies': 'SDK output length varied with the input',
    'structure_size_unknown': 'structure size unknown (no accepted dwSize and no paired GET)',
}


# Rows handed to other sessions (the coordinator's twentieth round): their entries in
# docs/coverage/bulk_config.json are edited by those sessions and kept as they are.
HANDED_OVER = frozenset({
    'NET_DVR_GET_FORM_DATA', 'NET_DVR_SET_FORM_DATA', 'NET_DVR_GET_ALARM_INFO', 'NET_DVR_GET_REC_PASSBACK_TASK_EXECUTABLE',
    'NET_DVR_GET_FIGURE', 'NET_DVR_GET_NOTICE_VIDEO_DATA', 'NET_DVR_GET_STREAM_TRANS_STATUS', 'NET_DVR_GET_ALLSTREAM_SRC_INFO',
    'NET_DVR_GET_GOP_INFO', 'NET_DVR_GET_STREAM_ATTACHINFO_CFG', 'NET_DVR_GET_RECORD_INFO', 'NET_DVR_GET_CHANS_RECORD_STATUS_CFG',
    'NET_DVR_SET_CHANS_RECORD_STATUS_CFG', 'NET_DVR_GET_USER_RIGHT_CFG', 'NET_DVR_GET_IPADDR_FILTERCFG_V50',
    'NET_DVR_SET_IPADDR_FILTERCFG_V50', 'NET_DVR_SET_RULECFG_V42',
    # preview session, from its round 24
    'NET_DVR_GET_ALARM_RELATE', 'NET_DVR_GET_SECURITY_CFG', 'NET_DVR_GET_FUZZY_UPGRADE', 'NET_DVR_SET_INPUTSTREAMCFG',
    'NET_DVR_SET_INPUTSTREAMCFG_V40', 'NET_DVR_SET_PLAYPLAN_TEMPLATE',
    # maintenance session, twenty-first round: compared "without data" (508 zero bytes)
    'NET_DVR_GET_CLOUDSTORAGE_CFG'})


def keep_foreign_rows(entries):
    """The generated coverage, except where the file on disk holds another session's entry:
    a row handed over (HANDED_OVER) or one whose module is not this codec (another module
    implemented and compared it). Those entries are kept as they are on disk."""
    if not COVERAGE.is_file():
        return entries
    current = {row['name']: row for row in json.loads(COVERAGE.read_text(encoding='utf-8'))}
    out = []
    for entry in entries:
        old = current.get(entry['name'])
        if old is not None and (entry['name'] in HANDED_OVER or old.get('module') != 'camera_native_bulk_config'):
            out.append(old)
        elif old is not None and old.get('status') == entry.get('status') == 'not_done' and \
                len(old.get('blocker') or '') > len(entry.get('blocker') or '') and (old.get('blocker') or '').startswith(entry.get('blocker') or ''):
            out.append(old)  # notes another session appended to an open row's blocker
        else:
            out.append(entry)
    return out


def coverage_rows(rows, found, structs=None):
    out = []
    structs = structs or {}
    for name in sorted(found, key=lambda n: found[n]['sdk']):
        row = rows.get(name); info = found[name]
        entry = {'name': name, 'kind': 'command', 'module': 'camera_native_bulk_config'}
        struct_row = structs.get(name) if (structs.get(name) or {}).get('result') == 'verified' else None
        if struct_row is not None:
            evidence = ('SetSTDConfig structure mode (byDataType 0): structure size %d, request %r and the XML the SDK builds '
                        'from the structure byte-identical to the native renderer on zero, index and random structures '
                        '(loopback bench, channels 1/2/13).' % (struct_row['spec']['size'], struct_row['template'].strip()))
            if row is not None and row.get('result') == 'verified_xml_mode':
                evidence += ' XML mode (byDataType 1) also compared.'
            if info['family'] in OTHER_DEVICE:
                evidence += DEVICE_NOTE
            entry.update(status='sdk_compared', module='camera_native_bulk_config.write_struct', evidence=evidence,
                         blocker='no physical check; GET structure mode not reproduced')
            out.append(entry); continue
        if row is None:
            entry.update(status='not_done', evidence='not captured by tools/bulk_config_capture.py', blocker='capture not run for this identifier')
        elif row['result'] == 'verified_xml_mode':
            mode = row['xml_mode']
            evidence = ('%s XML mode (byDataType 1): request %r and %s byte-identical to the SDK on the loopback bench, '
                        'channels 1/2/13. Structure mode not reproduced.' %
                        ('GetSTDConfig' if info['direction'] == 'GET' else 'SetSTDConfig', mode['template'].strip(),
                         'reply XML passthrough' if info['direction'] == 'GET' else 'XML body passthrough'))
            if info['family'] in OTHER_DEVICE:
                evidence += DEVICE_NOTE
            entry.update(status='sdk_compared', module='camera_native_bulk_config.read_xml/write_xml', evidence=evidence,
                         blocker='structure mode (byDataType 0) XML schema conversion not reproduced; no physical check')
        elif row['result'] == 'verified_count_words':
            form = row['count_word_form']
            evidence = ('GetDeviceConfig, dwCount 0xFFFFFFFF, no condition, under login bit %d of byte %d: one request %#x '
                        '(tail %s); reply BE32 n + n BE32 words -> LE32 n + the words as LE32, %d entries (%d bytes); short '
                        'bodies as if zero-padded, n above %d refused (SDK error 43), statuses 13/2/0 -> errors 23/2/9; '
                        'byte-identical to the SDK on the loopback bench (%d check bodies).'
                        % (form['login_require']['bit'], form['login_require']['byte'], form['wire'], form['tail_const'],
                           form['capacity'], form['abi_size'], form['capacity'], len(form['checks'])))
            entry.update(status='sdk_compared', module='camera_native_bulk_config.read_all_list', evidence=evidence,
                         blocker='no physical check; without that login bit the SDK uses another exchange (requests 0x11000 '
                                 'and %s), not measured: refused natively before any I/O'
                                 % ', '.join(hex(r['command']) for r in row.get('requests', [])[1:]))
        elif row['result'] == 'verified':
            how = ('GetDVRConfig' if info['direction'] == 'GET' else 'SetDVRConfig') if row['path'] == 'dvr' else \
                  ('GetDeviceConfig' if info['direction'] == 'GET' else 'SetDeviceConfig')
            what = 'request, reply length and view' if info['direction'] == 'GET' else 'request and serialization'
            inputs = 'patterns, random, all-0xFF' if info['direction'] == 'GET' else \
                     ('SDK GET views, ' if row.get('verified_get_input') else '') + 'random, all-0xFF, IPv4/IPv6 text'
            evidence = ('%s: %s byte-identical to the SDK on the loopback bench (%s). Raw offset-based bytes.' % (how, what, inputs))
            size = row.get('size') or {}
            if info['direction'] == 'GET' and size.get('how') == 'variable_shortest':
                evidence += (' The SDK accepts replies of any length and reads a fixed prefix: measured shape %d bytes '
                             '(size word %s), views equal for 4/64/1024 extra bytes; only that length is accepted natively.'
                             % (size['wire_size'], size['header']))
            if info['direction'] == 'GET' and size.get('how') == 'prefixed_twin':
                evidence += (' Output of at least %d bytes (smaller: error 17, no request): the SDK skips 4 reply bytes and reads '
                             'one %s reply after them (its view, then zeros); prefix and extra bytes ignored, shorter bodies '
                             'also accepted by the SDK; only %d bytes are accepted natively.'
                             % (size['abi_size'], size['twin'][8:], size['wire_size']))
            if info['direction'] == 'GET' and size.get('header') == 'z32':
                evidence += ' Reply %d bytes whose first DWORD must be zero (any nonzero byte there: SDK error 6).' % size['wire_size']
            if row.get('returned_unset'):
                evidence += ' The SDK returns TRUE without writing lpBytesReturned: structure size = extent it writes (two fills).'
            if info['family'] in OTHER_DEVICE:
                evidence += DEVICE_NOTE
            blocker = 'no physical check; field meaning and camera-side validation unknown'
            if row.get('login_require'):
                need = row['login_require']
                evidence += (' Measured under a login whose reply has bit %d of byte %d set (another request); with the plain '
                             'login the SDK sends %s and the reply was not reproduced (%s).'
                             % (need['bit'], need['byte'], hex(row['plain_login_row'].get('wire') or 0), row['plain_login_row'].get('result')))
                blocker += '; read natively only under that login (refused before any I/O otherwise)'
            gate = GET_LOGIN_GATES.get(name) if info['direction'] == 'GET' else None
            if gate:
                blocker += ('; with bit %d of login byte %d the SDK sends another command (not measured): refused natively '
                            'before any I/O' % (gate['bit'], gate['byte']))
            entry.update(status='sdk_compared', evidence=evidence, blocker=blocker)
        else:
            result = row['result']
            detail = BLOCKERS.get(result, result)
            if result == 'std_request_recorded':
                first = (row.get('std_requests') or {}).get('1', {}).get('requests') or []
                urls = sorted({_request_line(item) for item in first})
                detail += ' (request: %s)' % '; '.join(urls[:3])
            if row.get('other_api'):
                api = row['other_api']
                detail += ' (start command %#x, in-buffer %s)' % (api['command'], api.get('in_size', api.get('cond_size')))
            evidence = 'bench result %s on path %s' % (result, row.get('path'))
            if info['family'] in OTHER_DEVICE:
                evidence += '; other-device family: no such device to verify against.'
            entry.update(status='not_done', evidence=evidence, blocker=detail)
        out.append(entry)
    return out


def _request_line(item):
    text = item.get('tail_text', '')
    for method in ('GET ', 'PUT ', 'POST ', 'DELETE '):
        index = text.find(method)
        if index >= 0:
            return text[index:].split('\r\n', 1)[0][:160]
    return '%#x' % item['command']


# GET_ALL_* lists measured as one prefixed reply of their single GET (2026-11-30): name -> single.
PREFIXED_TWINS = {'NET_DVR_GET_ALL_PLAYPLAN_TEMPLATE': 'NET_DVR_GET_PLAYPLAN_TEMPLATE',
                  'NET_DVR_GET_ALL_PLAYLIST': 'NET_DVR_GET_PLAYLIST'}
PREFIX = 4


def prefixed_survey(bench, row, single):
    """GET_ALL_PLAYPLAN_TEMPLATE (device path, output >= 295000 = 50 x the single structure):
    the SDK skips the first 4 reply bytes and reads one reply of the single GET after them;
    the structure is the single GET's view followed by zeros. Measured here: the single's
    check bodies behind two random prefixes (structures equal, the prefix ignored), the
    body one byte shorter (accepted, as for the single GET: recorded), extra bytes
    after it ignored, then the standard checks on the shifted layout."""
    number, size_single = row['sdk'], single['size']['wire_size']
    out_size, abi_single = row['out_size'], single['size']['abi_size']
    cond1 = bulk.default_condition(row['cond_size'], 1)
    size = PREFIX + size_single

    def run(body):
        ok, _error, out, _st, _ = bench.dread(number, 1, cond1, body, row['wire'], out_size=out_size, full=True)
        return out[:out_size] if ok else None
    view = [[s[0], s[1], s[2], s[3] + PREFIX if s[2] != 'c' else s[3], s[4]] for s in single['view']]
    if any(s[2] not in ('c', 'w', 'cgate') for s in single['view']) or single['view_rules']:
        row['result'] = 'prefixed_kinds_not_modelled'; return row
    view.append([abi_single, out_size - abi_single, 'c', 0, 1])
    tables = {int(k) + PREFIX: v for k, v in (single.get('validated') or {}).items()}
    extra = [(int(k) + PREFIX, v) for k, v in single.get('validated_fixed', [])]
    vgate = {int(k) + PREFIX: [g[0] + PREFIX, g[1]] for k, g in (single.get('validated_gate') or {}).items()}
    header = single['size']['header']
    if header != 'none':
        # The single reply's size word behind the prefix: each of its bytes is swept on a
        # body with the word in place; the accepted values become validated tables.
        word = bulk.header_bytes(header, size_single)
        probe_base = bulk._fixed(bulk.synthetic_body(number, 1, size, 'none'), extra + [(PREFIX, word.hex())])
        for k in range(PREFIX, PREFIX + len(word)):
            table = ''
            for value in range(256):
                probe = bytearray(probe_base); probe[k] = value
                table += '1' if run(bytes(probe)) is not None else '0'
            if '0' in table:
                tables[k] = table
            extra.append((k, word[k - PREFIX:k - PREFIX + 1].hex()))
        extra.sort()
    seed_body = bulk._fixed(bulk.synthetic_body(number, 1, size, 'none'), extra)
    reference = run(seed_body)
    prefixes = [random.Random('prefix:%d:%d' % (number, n)).randbytes(PREFIX) for n in (1, 2)]
    shorter = run(seed_body[:-1])
    longer = run(seed_body + random.Random('prefixtail:%d' % number).randbytes(64))
    row['prefix_checks'] = {'prefix_ignored': reference is not None and all(run(p + seed_body[PREFIX:]) == reference for p in prefixes),
                            'longer_equal': longer == reference}
    # As for the single GET, shorter bodies are accepted too (recorded); natively only the
    # measured length 4 + single wire size is accepted.
    row['one_shorter_accepted'] = shorter is not None
    learned = {'segments': view, 'rules': [], 'unmapped': 0, 'out_size': out_size}
    inputs = get_check_inputs(number, size, 'none', [], tables, extra)
    if single.get('count_gate'):
        origin = single['count_gate']['origin'] + PREFIX
        inputs += [('unionarm:%d:%d:%d' % (origin, value, seed), bulk.union_arm_body(origin, value, seed, size, extra))
                   for value in COUNT_ARMS for seed in SEEDS]
    checks = check(run, learned, inputs)
    row.update(size={'result': 'accepted', 'wire_size': size, 'header': 'none', 'how': 'prefixed_twin', 'abi_size': out_size,
                     'twin': single['name']},
               view=view, view_rules=[], view_unmapped=0, checks=checks, validated={str(k): v for k, v in tables.items()},
               validated_fixed=extra, validated_gate={str(k): v for k, v in vgate.items()})
    row['result'] = 'verified' if verdict(learned, checks) and all(row['prefix_checks'].values()) else 'view_mismatch'
    return row


# GETs whose records are gated by a count byte (2026-11-30, GET_PLAYLIST): measured by
# ``counted``; the count byte and the record extent are found on the bench.
COUNTED = ('NET_DVR_GET_PLAYLIST',)
COUNT_ARMS = (0, 1, 5, 63, 64, 255)


def counted_survey(bench, row):
    """dvr GET whose records are copied only below a count byte: the validated bytes are
    found on a seeded body (count byte at its random value), the count byte is the one
    whose zero wipes the most output cells, the full view is learned with the count held
    at 255, each gated cell gets the smallest count that writes it ('cgate', index =
    count - 1, checked on two bodies), each validated byte the smallest count from which
    a refused value is refused ('validated_gate'). Checked on the standard bodies (random
    counts) and on count arms 0/1/5/63/64/255 (union_arm_body)."""
    number, wire = row['sdk'], row['wire']
    size, header = row['size']['wire_size'], row['size']['header']
    abi_size = row['size']['abi_size']
    fixed = [(0, bulk.header_bytes(header, size).hex())] if header != 'none' else []
    held = {k for o, v in fixed for k in range(o, o + len(bytes.fromhex(v)))}

    def run(body):
        ok, _error, out, _ = bench.read(number, 1, body, wire)
        return out[:abi_size] if ok and len(out) >= abi_size else None
    base = next((b for b in (bulk._fixed(bulk.synthetic_body(number, seed, size, header), fixed) for seed in (2, 1, 3)) if run(b) is not None), None)
    if base is None:
        row['result'] = 'counted_base_refused'; return row
    found = find_validated(run, base, size, held)
    if not found:
        row['result'] = 'counted_validated_not_found'; return row
    tables = found[0]
    full = run(base)
    best, origin = 0, None
    for k in range(size):
        if k in held or k in tables:
            continue
        probe = bytearray(base); probe[k] = 0
        out = run(bytes(probe))
        if out is None:
            continue
        wiped = sum(1 for i in range(abi_size) if out[i] == 0 and full[i] != 0)
        if wiped > best:
            best, origin = wiped, k
    if origin is None or best < 64:
        row['result'] = 'counted_origin_not_found'; return row
    bodies = [bytearray(base), bytearray(bulk._fixed(bulk.synthetic_body(number, 4, size, header), fixed + [(k, base[k:k + 1].hex()) for k in tables]))]
    for body in bodies:
        body[origin] = 255
    outs_full = [run(bytes(b)) for b in bodies]
    if None in outs_full:
        row['result'] = 'counted_base_refused'; return row
    index = {}
    for c in range(0, 257):
        if c == 256:
            break
        outs = []
        for body in bodies:
            probe = bytearray(body); probe[origin] = c
            outs.append(run(bytes(probe)))
        if None in outs:
            row['result'] = 'counted_arm_refused'; return row
        for i in range(abi_size):
            if i not in index and all(o[i] == f[i] for o, f in zip(outs, outs_full)) and \
                    any(f[i] != 0 for f in outs_full) and c > 0:
                index[i] = c - 1
        if all(o == f for o, f in zip(outs, outs_full)):
            break
    gated = {i: v for i, v in index.items() if v >= 0}
    # Cells already equal at count 0 are not gated (index would be -1): drop them.
    zero_outs = []
    for body in bodies:
        probe = bytearray(body); probe[origin] = 0
        zero_outs.append(run(bytes(probe)))
    gated = {i: v for i, v in gated.items() if not all(z[i] == f[i] for z, f in zip(zero_outs, outs_full))}
    vgate = {}
    for k, table in tables.items():
        refused = table.index('0') if '0' in table else None
        if refused is None:
            continue
        low, high = 0, 256
        while low < high:  # smallest count at which the refused value is refused
            middle = (low + high) // 2
            probe = bytearray(bodies[0]); probe[origin] = middle; probe[k] = refused
            if run(bytes(probe)) is None:
                high = middle
            else:
                low = middle + 1
        if 0 < low < 256:
            vgate[k] = [origin, low - 1]
    extra = [(k, base[k:k + 1].hex()) for k in sorted(tables)]

    def run_full(body):
        probe = bytearray(body); probe[origin] = 255
        return run(bytes(probe))
    learned = learn(run_full, size, fixed + extra + [(origin, 'ff')], 'get:%d' % number)
    if learned['result'] != 'learned':
        row['result'] = 'counted_' + learned['result']; return row
    # The count byte itself: copied where the full view says (learned with it held at 255);
    # the cells that copy it are not record cells.
    segments = [list(s) for s in learned['segments']]
    # Learned with the count held at 255, the cells that copy it look constant: found by
    # two counts (3 and 77) and made copies of the count byte.
    probes = []
    for value in (3, 77):
        probe = bytearray(bodies[0]); probe[origin] = value
        probes.append((value, run(bytes(probe))))
    count_cells = {i for i in range(abi_size) if all(out is not None and out[i] == value for value, out in probes)}
    import bulk_config_refine as refine_mod
    for i in sorted(count_cells):
        segments = refine_mod._replace(segments, i, 1, [[i, 1, 'w', origin, 1]]) or segments
    runs = []
    for i in sorted(i for i in gated if i not in count_cells):
        if runs and runs[-1][0] + runs[-1][1] == i and runs[-1][4] == gated[i]:
            runs[-1][1] += 1
        else:
            runs.append([i, 1, 'cgate', origin, gated[i]])
    learned['segments'] = segments + runs
    inputs = get_check_inputs(number, size, header, fixed, tables, extra)
    inputs += [('unionarm:%d:%d:%d' % (origin, value, seed), bulk.union_arm_body(origin, value, seed, size, fixed + extra))
               for value in COUNT_ARMS for seed in SEEDS]
    spec = {'validated': tables, 'validated_gate': vgate}

    def native(body):
        bulk.check_validated(spec, body)
        return bulk.apply(learned['segments'], body, abi_size, learned['rules'])
    checks = []
    for label, body in inputs:
        actual = run(body)
        try:
            mine = native(body)
        except bulk.BulkConfigError:
            mine = None
        checks.append({'input': label, 'SDK_accepted': actual is not None, 'sdk_sha256': bulk.digest(actual) if actual is not None else None,
                       'native_equal': actual == mine})
    row.update(view=learned['segments'], view_rules=learned['rules'], view_unmapped=learned['unmapped'], checks=checks,
               validated={str(k): v for k, v in tables.items()}, validated_fixed=extra,
               validated_gate={str(k): v for k, v in vgate.items()}, count_gate={'origin': origin, 'records': len(runs)})
    row['result'] = 'verified' if learned['unmapped'] == 0 and all(c['native_equal'] for c in checks) else 'view_mismatch'
    return row


def counted(args):
    journal = Path(args.journal)
    for name in COUNTED:
        path = _journal_path(journal, name)
        row = json.loads(path.read_text(encoding='utf-8'))
        if row.get('path') != 'dvr' or (row.get('size') or {}).get('result') != 'accepted':
            print('%s: no accepted dvr shape; skipped.' % name); continue
        with oracle.bench(args) as (sdk, device, uid):
            sdk.fn('NET_DVR_SetRecvTimeOut', [U32], I32)(1000)
            bench = Bench(sdk, device, uid); device.take()
            counted_survey(bench, row)
        path.write_text(json.dumps(row) + '\n', encoding='utf-8')
        print('%-52s %6d %s' % (name, row['sdk'], row['result']), flush=True)
    return 0


# SETs whose SDK corrupts its heap after a few structures in one process (sixteenth pass):
# each structure is written by a fresh process (login, one SET, exit). name -> structure size.
ISOLATED_SETS = {'NET_DVR_SET_LAYOUTCFG': 9912, 'NET_DVR_SET_START_VIDEOAUDIO': 44}


class IsolatedBench:
    """Bench whose ``write`` runs in a new process every time (``isolated-write``): the SDK
    state never carries over from one structure to the next."""
    def __init__(self, args, journal):
        self.args, self.dir = args, Path(journal) / 'isolated'
        self.dir.mkdir(parents=True, exist_ok=True)
        self.faults, self.calls, self.crashed_after = 0, 0, 0

    def write(self, number, channel, abi):
        self.calls += 1
        path = self.dir / ('abi_%d.bin' % number)
        path.write_bytes(bytes(abi))
        command = [sys.executable, str(Path(__file__).resolve()), 'isolated-write', '--sdk-dir', self.args.sdk_dir,
                   '--number', str(number), '--channel', str(channel), '--abi', str(path)]
        try:
            done = subprocess.run(command, capture_output=True, text=True, timeout=120)
        except subprocess.TimeoutExpired:
            self.faults += 1
            return False, 'timeout', []
        marker = [line for line in done.stdout.splitlines() if line.startswith('RESULT ')]
        if not marker:
            self.faults += 1
            return False, 'fault', []
        if done.returncode != 0:
            # The SDK sent the request and returned, then crashed later in the same process
            # (reply handling or logout): the request is the SDK's, kept and counted.
            self.crashed_after += 1
        result = json.loads(marker[-1][7:])
        return result['ok'], result['error'], [bytes.fromhex(p) for p in result['packets']]


def isolated_write(args):
    """Child of IsolatedBench: one login, one SetDVRConfig, the request packets."""
    with oracle.bench(args) as (sdk, device, uid):
        sdk.fn('NET_DVR_SetRecvTimeOut', [U32], I32)(1000)
        bench = Bench(sdk, device, uid); device.take()
        ok, error, packets = bench.write(int(args.number), int(args.channel), Path(args.abi).read_bytes())
    sys.stdout.write('RESULT ' + json.dumps({'ok': bool(ok), 'error': error if isinstance(error, int) else str(error),
                                             'packets': [bytes(p).hex() for p in packets]}) + '\n')
    return 0


def isolated_set(args):
    journal = Path(args.journal)
    for name, size in ISOLATED_SETS.items():
        path = _journal_path(journal, name)
        old = json.loads(path.read_text(encoding='utf-8')) if path.is_file() else {}
        row = {'name': name, 'sdk': old['sdk'], 'family_group': old['family_group'], 'direction': 'SET', 'path': None}
        bench = IsolatedBench(args, journal)
        dvr_set(bench, row, row['sdk'], size, None)
        row['isolated_writes'] = bench.calls; row['crashed_after_write'] = bench.crashed_after
        row['sdk_faults'] = bench.faults
        path.write_text(json.dumps(row) + '\n', encoding='utf-8')
        print('%-52s %6d %s (%d isolated writes)' % (name, row['sdk'], row.get('result'), bench.calls), flush=True)
    return 0


def prefixed(args):
    journal = Path(args.journal)
    for name, single_name in PREFIXED_TWINS.items():
        row = json.loads(_journal_path(journal, name).read_text(encoding='utf-8'))
        single = json.loads(_journal_path(journal, single_name).read_text(encoding='utf-8'))
        if single.get('result') != 'verified' or row.get('path') != 'device' or not row.get('out_size'):
            print('%s: single GET not verified or ALL request not found; skipped.' % name); continue
        with oracle.bench(args) as (sdk, device, uid):
            sdk.fn('NET_DVR_SetRecvTimeOut', [U32], I32)(1000)
            bench = Bench(sdk, device, uid); device.take()
            prefixed_survey(bench, row, single)
        _journal_path(journal, name).write_text(json.dumps(row) + '\n', encoding='utf-8')
        print('%-52s %6d %s' % (name, row['sdk'], row['result']), flush=True)
    return 0


def main():
    parser = argparse.ArgumentParser(description=__doc__.split('\n')[0])
    sub = parser.add_subparsers(dest='mode', required=True)
    run = sub.add_parser('capture'); oracle.add_bench_arguments(run); run.add_argument('--journal', required=True)
    run.add_argument('--only', help='comma-separated identifier names'); run.add_argument('--jobs', type=int, default=4)
    run.add_argument('--redo', action='store_true', help='re-run identifiers already in the journal')
    run.add_argument('--item-timeout', type=int, default=1200, help='seconds per identifier (large structures: GET_JPEG_CAPTURE_CFG_V40)')
    run.add_argument('--also-implemented', help='comma-separated families whose implemented identifiers are captured too')
    run = sub.add_parser('one'); oracle.add_bench_arguments(run); run.add_argument('--item', required=True)
    run.add_argument('--also-implemented', help='as for capture')
    run.add_argument('--info', help='identifier info (JSON) for an explicit re-run of a journal row')
    run.add_argument('--zero-bodies', action='store_true', help='size search with zero bodies (retry after an SDK crash)')
    run = sub.add_parser('login-gates'); oracle.add_bench_arguments(run)
    run = sub.add_parser('ipv6-text'); oracle.add_bench_arguments(run)
    run = sub.add_parser('prefixed'); oracle.add_bench_arguments(run); run.add_argument('--journal', required=True)
    run = sub.add_parser('counted'); oracle.add_bench_arguments(run); run.add_argument('--journal', required=True)
    run = sub.add_parser('isolated-set'); oracle.add_bench_arguments(run); run.add_argument('--journal', required=True)
    run = sub.add_parser('isolated-write'); oracle.add_bench_arguments(run)
    run.add_argument('--number', required=True); run.add_argument('--channel', required=True); run.add_argument('--abi', required=True)
    run = sub.add_parser('remeasure'); oracle.add_bench_arguments(run); run.add_argument('--journal', required=True)
    run.add_argument('--only', help='comma-separated identifier names')
    run = sub.add_parser('generate'); run.add_argument('--journal', required=True)
    run.add_argument('--allow-partial', action='store_true', help='write even when some targets were not captured')
    args = parser.parse_args()
    if getattr(args, 'relay_ini', None) or getattr(args, 'relay_camera', None):
        raise SystemExit('Relay mode is not offered by this capture.')
    return {'capture': capture, 'one': one, 'generate': generate, 'remeasure': remeasure, 'login-gates': login_gates, 'ipv6-text': ipv6_text_capture,
            'prefixed': prefixed, 'counted': counted, 'isolated-set': isolated_set, 'isolated-write': isolated_write}[args.mode](args)


if __name__ == '__main__':
    raise SystemExit(main())
