# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Owner-run original-SDK capture of the long-connection (NET_DVR_StartRemoteConfig) GETs.

NOT part of the runtime package and never imported by it. Modes:

    python tools/bulk_remote_capture.py capture  --sdk-dir <folder> --bulk-journal <bulk capture journal> --journal <dir outside the repo> [--only N,...] [--jobs 4]
    python tools/bulk_remote_capture.py generate --journal <dir> [--bulk-journal <bulk capture journal>] [--allow-partial]

generate stops (exit 4, nothing written) when an identifier of the committed coverage, or
a long-connection target of --bulk-journal, has no row in the journal.

Targets: the rows of the tools/bulk_config_capture.py journal whose result is
``remote_config_request`` (every Get/Set*Config shape refused, StartRemoteConfig sends a
start request) and whose direction is GET.

Protocol measured black-box on the loopback fake peer of tools/sdk_oracle.py
(2026-11-27, HCNetSDK V6.1.9.4, synthetic data only):

* StartRemoteConfig sends one request on a new connection (in-buffer = the start
  structure, dwSize first) and accepts the 16-byte positive ACK (16, 1, 1, 0) (a
  status-13 reply gives SDK error 23);
* then the device sends blocks with an 8-byte header (BE32 size including the header,
  BE32 kind). The kind is a status: 1001 = data, payload BE32 count + items; 1000 =
  success / end, payload BE32 0; 1002 = failed. Any other kind fails the handle;
* with a callback, each item arrives as one data callback (type 2) holding the SDK
  structure, and the end as a status callback (type 0, 1000). In polling mode
  (no callback) NET_DVR_GetNextRemoteConfig returned 1001 forever for the same blocks on
  this bench, so the capture uses the callback mode (public API);
* the SDK validates some item bytes (an item it rejects produces no data callback);
* GetNext-only identifiers (2026-11-28): for some identifiers the SDK ignores the callback
  and runs the session in GetNext mode whatever the caller passes (its own log names
  ``CLongConfigSession::ProcessDataWithGetNext``): same device blocks and acknowledgements,
  no callback at all, the structures are read with NET_DVR_GetNextRemoteConfig
  (1000 = one structure copied, 1001 = wait, 1002 = finished after the 1000 block). The
  block payload starts with the BE32 structure count (more than 128 refused) and the
  item bytes are validated as in callback mode (for example a leading BE32 or BE16 equal
  to the structure size); an item the SDK refuses queues nothing. GetNext copies from a
  byte queue: dwOutBuffSize below the queued bytes copies that many, above it waits, so
  the capture reads with dwOutBuffSize = the structure size (measured by draining one
  accepted item byte by byte).

* structure in the start reply (2026-11-30, GET_WORK_STATUS_V50): the SDK takes the
  reply to the start request (status 1) as the whole structure: callbacks 1001, one data
  callback with the structure, 1000; later blocks play no part. The body -> structure view
  is learned on 65000-byte random bodies (BE32 words, IPv4/IPv6 text, bit fields and
  byte-flag lists 'flist1': each flag byte equal to 1 lists its index + 1); the SDK reads a
  fixed prefix, a shorter body as if zero-padded (compared at several short lengths);

Per identifier the capture records the delivery mode (callback, or GetNext when the
callback stays silent), the start request form (in-buffer -> request tail,
learned from index patterns and checked on random structures), the item length the SDK
reads (shortest prefix whose structure no longer changes; one item per block), the
validated item bytes (each swept 0..255: accepted values recorded) and the item ->
structure view (index patterns, second-pass refinements, checks on random items).
Lists of several items per block and the status block with a nonzero count are NOT
mapped (the native reader refuses them).
"""
from __future__ import annotations
import argparse
import concurrent.futures
import ctypes as C
import hashlib
import json
import os
from pathlib import Path
import random
import struct
import subprocess
import sys
import time

ROOT = Path(__file__).resolve().parents[1]
for _path in (ROOT, ROOT / 'tools'):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))
import sdk_oracle as oracle  # noqa: E402
import bulk_config_capture as cap  # noqa: E402
from localcamhub_app.cameras.hikvision import camera_native_bulk_config as bulk  # noqa: E402

LAYOUT_MODULE = ROOT / 'localcamhub_app/cameras/hikvision/camera_native_bulk_remote_layouts.py'
FIXTURE = ROOT / 'tests' / 'fixtures' / 'test_bulk_remote_sdk_fixtures.json'
COVERAGE = ROOT / 'docs' / 'coverage' / 'bulk_remote.json'
I32, U32, P = oracle.I32, oracle.U32, C.c_void_p
CALLBACK = C.WINFUNCTYPE(None, U32, P, U32, P) if sys.platform == 'win32' else C.CFUNCTYPE(None, U32, P, U32, P)
ACK = struct.pack('!4I', 16, 1, 1, 0)
DATA, SUCCESS, FAILED = 1001, 1000, 1002
END = oracle.block(SUCCESS, struct.pack('!I', 0))
MAX_ITEM = 4096
MAX_STRUCT = 65536
MAX_VALIDATED = 32
SEEDS = (1, 2, 3)


def item_block(item, count=1):
    return oracle.block(DATA, struct.pack('!I', count) + item)


class Remote:
    """Callback-mode StartRemoteConfig against the fake peer."""
    def __init__(self, sdk, device, uid, number, in_size):
        self.sdk, self.device, self.uid, self.number, self.in_size = sdk, device, uid, number, in_size
        self.start = sdk.fn('NET_DVR_StartRemoteConfig', [I32, U32, P, U32, CALLBACK, P], I32)
        self.stop = sdk.fn('NET_DVR_StopRemoteConfig', [I32], I32)
        self.events = []
        self.faults = 0
        self.mode = 'callback'
        self.struct_size = None
        self.next = sdk.fn('NET_DVR_GetNextRemoteConfig', [I32, P, U32], I32)

        @CALLBACK
        def callback(kind, buffer, length, user):
            self.events.append((kind, C.string_at(buffer, length) if buffer and length else b''))
        self.callback = callback

    def default_input(self):
        return struct.pack('<I', self.in_size) + bytes(max(0, self.in_size - 4)) if self.in_size else b''

    def call(self, chunks, start_input=None, settle=.05, limit=2.0):
        """(handle, SDK error, events, requests) for one start with the peer sending ``chunks``."""
        self.device.handlers.clear(); self.events.clear(); self.device.take()
        if chunks is not None:
            self.device.handlers[self.wire] = lambda packet, device, reply=list(chunks): reply
        data = self.default_input() if start_input is None else start_input
        buffer = C.create_string_buffer(data, max(4, len(data))) if self.in_size else None
        try:
            handle = self.start(self.uid, self.number, buffer, self.in_size, self.callback, None)
        except OSError:
            self.faults += 1
            return -1, 'fault', [], []
        error = 0 if handle >= 0 else self.sdk.last_error()
        deadline = time.monotonic() + limit
        time.sleep(settle)
        while handle >= 0 and chunks and time.monotonic() < deadline and not any(k == 0 for k, _ in self.events):
            time.sleep(.01)
        if handle >= 0:
            self.stop(handle)
        with self.device.lock:
            packets = [p for _, n, p in self.device.requests if n not in cap.OTHER]
        self.device.take()
        return handle, error, list(self.events), packets

    def poll(self, chunks, out_size, start_input=None, limit=3.0):
        """GetNext mode (NULL callback): (handle, SDK error, GetNext codes, structures copied).
        The end block follows a pause scaled to the data sent: an end block that reaches
        the SDK while it is still queueing earlier blocks ends the session with 1003
        (measured from about 16 KiB back to back)."""
        chunks = list(chunks)
        if len(chunks) > 2 and chunks[-1] == END:
            sent = sum(len(c) for c in chunks if isinstance(c, bytes))
            chunks.insert(-1, .02 + sent / 4e6)
        self.device.handlers.clear(); self.events.clear(); self.device.take()
        self.device.handlers[self.wire] = lambda packet, device, reply=list(chunks): reply
        data = self.default_input() if start_input is None else start_input
        buffer = C.create_string_buffer(data, max(4, len(data))) if self.in_size else None
        try:
            handle = self.start(self.uid, self.number, buffer, self.in_size, CALLBACK(), None)
        except OSError:
            self.faults += 1
            return -1, 'fault', [], []
        error = 0 if handle >= 0 else self.sdk.last_error()
        codes, structs = [], []
        out = C.create_string_buffer(b'\xee' * (out_size + 64), out_size + 64)
        deadline = time.monotonic() + limit
        while handle >= 0 and time.monotonic() < deadline:
            code = self.next(handle, out, out_size)
            if code == 1001:
                time.sleep(.003); continue
            codes.append(code)
            if code == 1000:
                structs.append(out.raw[:out_size])
                if out.raw[out_size:] != b'\xee' * 64:
                    codes.append('overrun'); break
                C.memset(out, 0xee, out_size + 64)
                continue
            break
        if handle >= 0:
            self.stop(handle)
        self.device.take()
        return handle, error, codes, structs

    def queued(self, items):
        """GetNext mode: bytes the SDK queued for ``items`` (one block each), drained one
        byte per call; -1 when the session did not finish."""
        _h, _e, codes, structs = self.poll([ACK] + [item_block(item) for item in items] + [END], 1, limit=20.0)
        return len(structs) if codes and codes[-1] == 1002 else -1

    def collect(self, chunks):
        """(marks, structures) for one session: callback mode marks are the callback types
        (2 data, 0 status), GetNext marks the GetNext codes."""
        if self.mode == 'getnext':
            _h, _e, codes, structs = self.poll(chunks, self.struct_size)
            return codes, structs
        _h, _e, events, _p = self.call(chunks)
        return [k for k, _d in events], [d for k, d in events if k == 2]

    def expected(self, count):
        return [1000] * count + [1002] if self.mode == 'getnext' else [2] * count + [0]

    def item(self, item, count=1):
        """SDK structure of one delivered item, or None when not exactly one structure
        followed by the end status arrived."""
        if self.mode == 'getnext':
            handle, _e, codes, structs = self.poll([ACK, item_block(item, count), END], self.struct_size)
            return structs[0] if handle >= 0 and codes == [1000, 1002] else None
        handle, _error, events, _p = self.call([ACK, item_block(item, count), END])
        data = [d for k, d in events if k == 2]
        status = [d for k, d in events if k == 0]
        if handle < 0 or len(data) != 1 or status != [struct.pack('<I', SUCCESS)]:
            return None
        return data[0]


def request_form(remote, row):
    """Start request: wire, family, header channel word, in-buffer -> tail map."""
    handle, error, _e, packets = remote.call(None)
    if not packets:
        row['result'] = 'no_start_request'; return False
    first = cap.fields(packets[0])
    remote.wire = first['command']
    row.update(wire=first['command'], family=first['family'], header_channel=first['channel_be16'],
               start_handle_without_reply=handle, start_error_without_reply=error)
    size = remote.in_size
    fixed = [(0, struct.pack('<I', size).hex())] if size >= 4 else []

    def run(data):
        _h, _e, _ev, sent = remote.call(None, data)
        if len(sent) != 1:
            return None
        item = cap.fields(sent[0])
        if (item['command'], item['family'], item['channel_be16']) != (row['wire'], row['family'], row['header_channel']):
            return None
        return sent[0][32:]
    if size < 4:
        tails = [run(b'') for _ in range(2)]
        if None in tails or tails[0] != tails[1]:
            row['result'] = 'start_request_varies'; return False
        row.update(start_tail=tails[0].hex(), start_serialize=None); return True
    learned = cap.learn(run, size, fixed, 'remotestart:%d' % row['sdk'], 'set')
    if learned['result'] != 'learned':
        row['result'] = 'start_' + learned['result']; return False
    inputs = [(label, bulk.synthetic_input(row['sdk'], label, size, fixed)) for label in ('random1', 'random2', 'random3', 'ones', 'zero')]
    checks = cap.improve(run, learned, inputs, 'set', size, fixed, cap.check(run, learned, inputs))
    row.update(start_serialize=learned['segments'], start_rules=learned['rules'], start_tail_size=learned['out_size'],
               start_fixed=fixed, start_checks=checks)
    if not cap.verdict(learned, checks):
        row['result'] = 'start_serialize_mismatch'; return False
    return True


def statuses(remote, row):
    """Measured status semantics (callbacks) for the fixed block forms the native reader uses."""
    found = {}
    for label, chunks in (('ack_end', [ACK, END]), ('ack_failed', [ACK, oracle.block(FAILED)]),
                          ('status13', [oracle.frame(1, 13)]), ('unknown_kind', [ACK, oracle.block(27, bytes(8))])):
        handle, error, events, _p = remote.call(chunks)
        found[label] = {'handle_ok': handle >= 0, 'error': error, 'events': [[k, d.hex()] for k, d in events]}
    row['statuses'] = found
    return found['ack_end']['events'] == [[0, struct.pack('<I', SUCCESS).hex()]] and \
        found['ack_failed']['events'] == [[0, struct.pack('<I', FAILED).hex()]]


def getnext_statuses(remote, row):
    """GetNext semantics of the fixed block forms (NULL callback): the end block must
    give 1002 (finished) with nothing copied."""
    found = {}
    for label, chunks in (('ack_end', [ACK, END]), ('ack_failed', [ACK, oracle.block(FAILED)]),
                          ('status13', [oracle.frame(1, 13)]), ('unknown_kind', [ACK, oracle.block(27, bytes(8))])):
        handle, error, codes, structs = remote.poll(chunks, 4, limit=1.5)
        found[label] = {'handle_ok': handle >= 0, 'error': error, 'codes': codes, 'copied': len(structs)}
    row['getnext_statuses'] = found
    return found['ack_end']['codes'] == [1002] and found['ack_end']['copied'] == 0


def getnext_base(remote, number):
    """GetNext mode: (base item, structure size) of an item the SDK queues. Random items
    first; then each of the first 64 bytes of an all-zero, all-0xFF and a random
    background swept 0..255 (256 candidates per session, the accepted one found by
    bisection on the queued byte count)."""
    def accepted(items):
        return remote.queued(items) > 0
    candidates = [random.Random('remotebase:%d:%d' % (number, seed)).randbytes(MAX_ITEM) for seed in range(4)]
    candidates += [bytes(MAX_ITEM), b'\xff' * MAX_ITEM]
    for item in candidates:
        size = remote.queued([item])
        if size > 0:
            return item, size
    backgrounds = (bytes(MAX_ITEM), b'\xff' * MAX_ITEM, random.Random('remoteback:%d' % number).randbytes(MAX_ITEM))
    for back in backgrounds:
        for k in range(64):
            items = []
            for value in range(256):
                item = bytearray(back); item[k] = value; items.append(bytes(item))
            if not accepted(items):
                continue
            while len(items) > 1:
                half = items[:len(items) // 2]
                items = half if accepted(half) else items[len(items) // 2:]
            size = remote.queued(items)
            if size > 0:
                return items[0], size
    return None, None


def getnext_mode(remote, row):
    """Switch to GetNext mode when the callback stays silent: (base, reference) or None."""
    remote.mode = 'getnext'
    if not getnext_statuses(remote, row):
        row['result'] = 'status_semantics_unclear'; return None
    base, size = getnext_base(remote, row['sdk'])
    if base is None:
        row['result'] = 'no_item_accepted'; return None
    if size > MAX_STRUCT:
        row['struct_size'] = size; row['result'] = 'struct_too_large'; return None
    remote.struct_size = size
    reference = remote.item(base)
    if reference is None or len(reference) != size:
        row['result'] = 'getnext_struct_unclear'; return None
    row['delivery'] = 'getnext'
    return base, reference


def base_item(remote, number):
    """A random item the SDK accepts (byte 0 forced nonzero first, then other seeds)."""
    candidates = []
    for seed in range(8):
        item = bytearray(random.Random('remotebase:%d:%d' % (number, seed)).randbytes(MAX_ITEM))
        if seed % 2 == 0:
            item[0] |= 1
        candidates.append(bytes(item))
    # Items whose validated bytes must be small: mostly zero, random bytes only at every
    # eighth offset (then every sixteenth), then all zero.
    for step in (8, 16):
        rng = random.Random('remotesparse:%d:%d' % (number, step))
        candidates.append(bytes(rng.randrange(1, 256) if k % step == 0 else 0 for k in range(MAX_ITEM)))
    candidates += [b'\1' + bytes(MAX_ITEM - 1), bytes(MAX_ITEM)]
    for item in candidates:
        view = remote.item(item)
        if view is not None:
            return item, view
    return None, None


def tail_ignored(remote, base, length):
    """True when two different random tails after ``base[:length]`` give the same accepted
    structure (the SDK reads only ``length`` item bytes)."""
    views = [remote.item(base[:length] + random.Random('lentail:%d' % n).randbytes(256)) for n in (1, 2)]
    return views[0] is not None and views[0] == views[1]


def item_length(remote, base, reference):
    """Shortest item length after which the bytes no longer matter (binary search)."""
    low, high = 1, MAX_ITEM
    while low < high:
        middle = (low + high) // 2
        if tail_ignored(remote, base, middle):
            high = middle
        else:
            low = middle + 1
    return low


def validated(remote, base, length):
    """{offset: accepted value table (256 x 0/1)} for the item bytes the SDK validates."""
    suspect = []
    for k in range(length):
        for value in (0, 0xff, base[k] ^ 0x80):
            item = bytearray(base[:length]); item[k] = value
            if remote.item(bytes(item)) is None:
                suspect.append(k); break
    if len(suspect) > MAX_VALIDATED:
        return None
    tables = {}; remote.sweeps = {}
    for k in suspect:
        table = []; views = []
        for value in range(256):
            item = bytearray(base[:length]); item[k] = value
            view = remote.item(bytes(item))
            table.append(1 if view is not None else 0); views.append(view)
        tables[k] = ''.join(map(str, table)); remote.sweeps[k] = views
    return tables


def validated_cells(segments, sweeps, base):
    """Cells of the view that follow one validated byte: one 256-entry table per cell
    from the acceptance sweep (rejected values never reach the view: they are refused)."""
    import bulk_config_refine as refiner
    owner = {}
    for k, views in sweeps.items():
        accepted = [v for v in views if v is not None]
        for cell in range(len(accepted[0])):
            if len({view[cell] for view in accepted}) > 1:
                owner.setdefault(cell, []).append(k)
    for cell, sources in sorted(owner.items()):
        if len(sources) != 1:
            return None  # a cell fed by two validated bytes: not a per-byte table
        k = sources[0]; views = sweeps[k]; fallback = views[base[k]]
        table = bytes((view if view is not None else fallback)[cell] for view in views)
        segments = refiner._replace([list(x) for x in segments], cell, 1, [[cell, 1, 't', k, table.hex()]])
        if segments is None:
            return None
    return segments


REPLY_BODY = 65000      # random body length the reply-mode view is learned on
REPLY_LARGE = 1024 ** 2 - 16  # largest frame body tried (the native reader's frame limit)
REPLY_SHORT = (0, 1, 7, 100)


def reply_struct(remote, body, status=1):
    """'reply' delivery: the structure of the single data callback for a start reply
    carrying ``body``, or None unless the callbacks are exactly 1001, data, 1000."""
    handle, _e, events, _p = remote.call([oracle.frame(1, status, body)], limit=3.0)
    if handle < 0 or [k for k, _d in events] != [0, 2, 0] or events[0][1] != struct.pack('<I', DATA) or \
            events[2][1] != struct.pack('<I', SUCCESS):
        return None
    return events[1][1]


def flag_lists(run, segments, size, out_size):
    """Byte-flag lists ('flist1') under the cells the learner left unexplained: with every
    body byte 1 the SDK writes LE32 1, 2, 3... there; the flag bytes are found by bisection
    on the number of entries written, then checked (only the value 1 lists an entry)."""
    ones = run(b'\1' * size)
    zero = run(bytes(size))
    native = bulk.apply([tuple(x) for x in segments if x[2] != 'x'], b'\1' * size, out_size)
    unexplained = {x[0] + k for x in segments if x[2] == 'x' for k in range(x[1])}
    differ = sorted(i for i in range(out_size) if ones[i] != native[i] and i in unexplained)
    found = []
    while differ:
        start = differ[0] - differ[0] % 4
        count = 0
        while start + 4 * count + 4 <= out_size and struct.unpack_from('<I', ones, start + 4 * count)[0] == count + 1:
            count += 1
        if count == 0:
            return None

        def entries(body, start=start, count=count):
            words = struct.unpack_from('<%dI' % count, run(body), start)
            return sum(1 for w in words if w != 0xffffffff)
        low, high = 1, size
        while low < high:  # shortest all-ones prefix that lists one entry
            middle = (low + high) // 2
            if entries(b'\1' * middle + bytes(size - middle)) >= 1:
                high = middle
            else:
                low = middle + 1
        origin = low - 1
        if entries(bytes(origin) + b'\1' * count + bytes(size - origin - count)) != count:
            return None
        for value in (0, 2, 0x81, 0xff):
            if entries(bytes(origin) + bytes([value]) * count + bytes(size - origin - count)) != 0:
                return None
        if struct.unpack_from('<%dI' % count, zero, start) != (0xffffffff,) * count:
            return None
        found.append([start, 4 * count, 'flist1', origin, count])
        differ = [i for i in differ if not start <= i < start + 4 * count]
    return found


def reply_check_input(number, label, view, size):
    """Check bodies of the reply mode (the tests rebuild them): random seeds whose flag
    bytes of each 'flist1' segment are 1 or 0 at random, all-0xFF and all-zero."""
    if label == 'ones':
        return b'\xff' * size
    if label == 'zero':
        return bytes(size)
    seed = int(label[4:])
    body = bytearray(random.Random('remotecheck:%d:%d' % (number, seed)).randbytes(size))
    flags = random.Random('remoteflags:%d:%d' % (number, seed))
    for _start, _length, kind, origin, count in view:
        if kind == 'flist1':
            for k in range(count):
                body[origin + k] = 1 if flags.random() < .5 else 0
    return bytes(body)


def reply_mode(remote, row):
    """True when the SDK hands one structure for the start reply itself (no blocks); then
    the body -> structure view, the body length read and the byte-flag lists are learned
    and compared."""
    reference = reply_struct(remote, b'')
    if reference is None:
        return False
    row['delivery'] = 'reply'; remote.mode = 'reply'
    row['struct_size'] = len(reference)

    def run(body):
        return reply_struct(remote, body)
    learned = cap.learn(run, REPLY_BODY, [], 'remotereply:%d' % row['sdk'])
    if learned['result'] != 'learned':
        row['result'] = 'reply_' + learned['result']; return True
    segments = [list(x) for x in learned['segments']]
    if any(x[2] == 'x' for x in segments):
        lists = flag_lists(run, segments, REPLY_BODY, len(reference)) or []
        import bulk_config_refine as refiner
        for item in lists:
            segments = refiner._replace(segments, item[0], item[1], [item]) or segments
        spans = [(x[0], x[0] + x[1]) for x in lists]
        learned['rules'] = [r for r in learned['rules'] if not any(a <= r[0] < b for a, b in spans)]
    learned['segments'] = segments
    learned['unmapped'] = sum(x[1] for x in segments if x[2] == 'x')
    # One past the last body byte each segment reads ('w' runs forwards or backwards).
    reads = [max(x[3], x[3] + (x[1] - 1) * x[4]) + 1 if x[2] == 'w' else
             max(x[3], x[3] + 3 * x[4]) + 1 if x[2] == 'v4' else
             x[3] + (x[4] if x[2] == 'flist1' else 16 if x[2] == 'v6' else 1)
             for x in segments if x[2] not in ('c', 'x')]
    size = max(reads + [r[2] + 1 for r in learned['rules']]) if reads else 0
    row['item_size'] = size
    base = random.Random('remotereplybase:%d' % row['sdk']).randbytes(size)
    whole = run(base)
    tails = [run(base + random.Random('replytail:%d' % n).randbytes(4096)) for n in (1, 2)]
    row['prefix_checks'] = {'longer_equal': whole is not None and tails[0] == tails[1] == whole,
                            'one_shorter_differs': run(base[:-1] + bytes([base[-1] ^ 0xff])) != whole}
    large = run(base + bytes(REPLY_LARGE - size))
    row['max_body'] = REPLY_LARGE if large is not None and large == whole else REPLY_BODY
    inputs = [(label, reply_check_input(row['sdk'], label, segments, size)) for label in ('seed1', 'seed2', 'seed3', 'ones', 'zero')]
    checks = cap.check(run, learned, inputs)
    short = []
    for n in REPLY_SHORT + (size - 1,):
        body = inputs[0][1][:n]
        observed = run(body)
        native = bulk.apply([tuple(x) for x in learned['segments']], body + bytes(size - n), len(reference), learned['rules'])
        short.append({'length': n, 'sdk_sha256': bulk.digest(observed) if observed is not None else None,
                      'native_equal': observed == native})
    row['short_checks'] = short
    _h, _e, events, _p = remote.call([oracle.frame(1, 13)])
    row['status13_events'] = [[k, d.hex()] for k, d in events]
    row.update(view=learned['segments'], view_rules=learned['rules'], view_unmapped=learned['unmapped'], checks=checks,
               item_fixed=[], validated={})
    ok = cap.verdict(learned, checks) and all(x['native_equal'] for x in short) and all(row['prefix_checks'].values()) \
        and row['status13_events'] == [[0, struct.pack('<I', 1003).hex()]]
    row['result'] = 'verified' if ok else 'view_mismatch'
    return True


# Long connections whose item is a BE32 length followed by that many buffer bytes; the SDK
# structure holds the length and a pointer to its copy of the buffer (sixteenth pass).
LENGTH_BUFFER_ITEMS = frozenset({'NET_DVR_GET_THUMBNAILS'})
BUFFER_CHECK_LENGTHS = (0, 1, 16, 100, 1000, 4096)


def buffer_call(remote, item):
    """One callback session; inside the data callback the structure is copied and, when
    ``remote.ptr`` is known, the buffer bytes it points to are read before the SDK frees them.
    Returns (structure, buffer) or None."""
    captured = []

    @CALLBACK
    def callback(kind, buffer, length, user):
        if kind == 2 and buffer and length:
            data = C.string_at(buffer, length)
            copy = None
            if remote.ptr is not None:
                pointer = struct.unpack_from('<Q', data, remote.ptr[0])[0]
                size = struct.unpack_from('<I', data, remote.ptr[1])[0]
                copy = C.string_at(pointer, size) if pointer and size else b''
            captured.append((data, copy))
        elif kind == 0:
            captured.append(('status', C.string_at(buffer, 4) if buffer else b''))
    saved = remote.callback
    remote.callback = callback
    try:
        remote.call([ACK, item_block(item), END])
    finally:
        remote.callback = saved
    data = [c for c in captured if c[0] != 'status']
    return data[0] if len(data) == 1 else None


def length_buffer_survey(remote, row):
    """GET_THUMBNAILS: the item is a BE32 length then that many bytes (bytes after them are
    ignored, a shorter item is refused); the structure is a constant template, the length
    as LE32 and an 8-byte pointer to the SDK's copy of the buffer. Measured: the pointer
    cells (they change between two identical calls), the length cell (from a 16-byte item),
    the template (zero-length item, pointer masked); checked: masked structures and buffer
    bytes (read through the pointer inside the callback) for several lengths with random
    tails, the short item refused, the largest length accepted."""
    remote.ptr = None
    empty = struct.pack('>I', 0)
    calls = [buffer_call(remote, empty) for _ in range(4)]
    if any(c is None for c in calls):
        row['result'] = 'length_buffer_not_accepted'; return row
    size = len(calls[0][0])
    varying = sorted({i for c in calls[1:] for i in range(size) if c[0][i] != calls[0][0][i]})
    sixteen = buffer_call(remote, struct.pack('>I', 16) + bytes(range(16)))
    if sixteen is None or not varying:
        row['result'] = 'length_buffer_not_accepted'; return row
    ptr_out = varying[0] - varying[0] % 8
    if any(not ptr_out <= i < ptr_out + 8 for i in varying):
        row['result'] = 'length_buffer_pointer_unclear'; return row
    masked = lambda data: bytes(0 if ptr_out <= i < ptr_out + 8 else data[i] for i in range(len(data)))
    template = masked(calls[0][0])
    diff = [i for i in range(size) if masked(sixteen[0])[i] != template[i]]
    if len(diff) != 1 or struct.unpack_from('<I', masked(sixteen[0]), diff[0] - diff[0] % 4)[0] != 16:
        row['result'] = 'length_buffer_length_unclear'; return row
    len_out = diff[0] - diff[0] % 4
    remote.ptr = (ptr_out, len_out)
    checks = []
    for n in BUFFER_CHECK_LENGTHS:
        data = random.Random('lb:%d:%d' % (row['sdk'], n)).randbytes(n)
        item = struct.pack('>I', n) + data + random.Random('lbtail:%d' % n).randbytes(64)
        got = buffer_call(remote, item)
        expected = bytearray(template); struct.pack_into('<I', expected, len_out, n)
        ok = got is not None and masked(got[0]) == bytes(expected) and got[1] == data
        checks.append({'input': 'length%d' % n, 'SDK_accepted': got is not None,
                       'sdk_sha256': bulk.digest(masked(got[0]) + (got[1] or b'')) if got is not None else None, 'native_equal': ok})
    short = buffer_call(remote, struct.pack('>I', 100) + bytes(50))
    large = buffer_call(remote, struct.pack('>I', 1 << 20) + bytes(1 << 20))
    row.update(delivery='callback', item_form='length_buffer', item_size=4, struct_size=size, struct_template=template.hex(),
               len_out=len_out, ptr_out=ptr_out, data_at=4, view=[], view_rules=[], validated={}, item_fixed=[],
               checks=checks, short_item_refused=short is None, max_measured=(1 << 20) if large is not None else None)
    row['result'] = 'verified' if all(c['native_equal'] for c in checks) and short is None and large is not None else 'length_buffer_mismatch'
    return row


def survey(remote, row):
    if not request_form(remote, row):
        return row
    callback = statuses(remote, row)
    if not callback and reply_mode(remote, row):
        return row
    if callback and row['name'] in LENGTH_BUFFER_ITEMS:
        return length_buffer_survey(remote, row)
    if callback:
        row['delivery'] = 'callback'
        base, reference = base_item(remote, row['sdk'])
        if base is None:
            row['result'] = 'no_item_accepted'; return row
        if len(reference) > MAX_STRUCT:
            row['struct_size'] = len(reference); row['result'] = 'struct_too_large'; return row
    else:
        # The callback stayed silent: the SDK may run this identifier in GetNext mode.
        found = getnext_mode(remote, row)
        if found is None:
            return row
        base, reference = found
    length = item_length(remote, base, reference)
    row['item_size'] = length; row['struct_size'] = len(reference)
    longer = [remote.item(base[:length] + random.Random('tail:%d' % n).randbytes(n)) == remote.item(base[:length] + bytes(n)) for n in (4, 64)]
    shorter = tail_ignored(remote, base, length - 1) if length > 1 else False
    row['prefix_checks'] = {'longer_equal': longer, 'one_shorter_differs': not shorter}
    if not all(longer) or shorter:
        row['result'] = 'item_length_unclear'; return row
    tables = validated(remote, base, length)
    if tables is None:
        row['result'] = 'too_many_validated_bytes'; return row
    row['validated'] = tables
    fixed = [(k, base[k:k + 1].hex()) for k in sorted(tables)]

    def run(item):
        return remote.item(item)
    learned = cap.learn(run, length, fixed, 'remoteitem:%d' % row['sdk'])
    if learned['result'] != 'learned':
        row['result'] = 'item_' + learned['result']; return row
    if tables:
        mapped = validated_cells(learned['segments'], remote.sweeps, base)
        if mapped is not None:
            learned['segments'] = [list(x) for x in mapped]
            learned['unmapped'] = sum(x[1] for x in mapped if x[2] == 'x')
    if learned['out_size'] != len(reference):
        row['result'] = 'struct_size_varies'; return row
    inputs = [('seed%d' % seed, bulk._fixed(random.Random('remotecheck:%d:%d' % (row['sdk'], seed)).randbytes(length), fixed)) for seed in SEEDS]
    inputs.append(('ones', bulk._fixed(b'\xff' * length, fixed)))
    # Validated bytes at other accepted values (the map must not depend on them beyond their own cells).
    other = bytearray(inputs[0][1])
    for k, table in tables.items():
        accepted = [v for v in range(256) if table[v] == '1' and v != base[k]]
        if accepted:
            other[k] = accepted[len(accepted) // 2]
    inputs.append(('validated_other', bytes(other)))
    checks = cap.improve(run, learned, inputs, 'get', length, fixed, cap.check(run, learned, inputs))
    row.update(view=learned['segments'], view_rules=learned['rules'], view_unmapped=learned['unmapped'], checks=checks,
               refined=learned.get('refined'), item_fixed=fixed)
    marks, two = remote.collect([ACK, item_block(inputs[1][1]), item_block(inputs[2][1]), END])
    row['two_blocks'] = marks
    two_ok = marks == remote.expected(2) and two == [remote.item(inputs[1][1]), remote.item(inputs[2][1])]
    # Several items in one block. Callback mode: items back to back at the measured length.
    # GetNext mode: records of the structure size (the item, then bytes the SDK ignores,
    # random here), counts 2, 3 and 5, then the 128 / 129 edge (the SDK log refuses more
    # than 128 structures in one block).
    stride = length if remote.mode == 'callback' else len(reference)

    def records(items):
        return b''.join(x + random.Random('remotepad:%d:%d' % (row['sdk'], k)).randbytes(stride - length) for k, x in enumerate(items))
    marks, views = remote.collect([ACK, item_block(records([inputs[1][1], inputs[2][1]]), 2), END])
    row['two_in_one_block'] = marks
    row['multi_item_block'] = marks == remote.expected(2) and views == [remote.item(inputs[1][1]), remote.item(inputs[2][1])]
    if remote.mode == 'getnext' and row['multi_item_block']:
        many = [bulk._fixed(random.Random('remotemany:%d:%d' % (row['sdk'], k)).randbytes(length), fixed) for k in range(129)]
        singles = [remote.item(x) for x in many]
        measured = {}
        for count in (3, 5, 128, 129):
            marks, views = remote.collect([ACK, item_block(records(many[:count]), count), END])
            measured[count] = marks == remote.expected(count) and views == singles[:count]
        row['max_count_measured'] = measured
        row['max_count'] = 128 if measured[3] and measured[5] and measured[128] and not measured[129] else None
        row['multi_item_block'] = row['max_count'] == 128
        row['item_stride'] = stride if row['multi_item_block'] else None
    row['result'] = 'verified' if cap.verdict(learned, checks) and two_ok else 'view_mismatch'
    return row


# ------------------------------------------------------------------ driver

def targets(bulk_journal):
    found = {}
    for path in sorted(Path(bulk_journal).glob('NET_DVR_*.json')):
        row = json.loads(path.read_text(encoding='utf-8'))
        if row.get('result') == 'remote_config_request' and row.get('direction') == 'GET':
            found[row['name']] = {'sdk': row['sdk'], 'family': row['family_group'], 'in_size': row['other_api']['in_size'],
                                  'start_command': row['other_api']['command']}
    return found


def one(args):
    info = json.loads(args.info)
    try:
        with oracle.bench(args) as (sdk, device, uid):
            sdk.fn('NET_DVR_SetRecvTimeOut', [U32], I32)(1000)
            remote = Remote(sdk, device, uid, info['sdk'], info['in_size'])
            row = {'name': args.item, 'sdk': info['sdk'], 'family_group': info['family'], 'in_size': info['in_size'],
                   'DLL_sha256': sdk.dll_sha256}
            survey(remote, row)
            row['sdk_faults'] = remote.faults
    except oracle.LoginUnavailable as error:
        row = {'login_unavailable': str(error)}
    sys.stdout.write('\nRESULT ' + json.dumps(row) + '\n')
    return 0


def capture(args):
    journal = Path(args.journal).resolve()
    if ROOT in journal.parents or journal == ROOT:
        raise SystemExit('The journal must be outside the repository.')
    journal.mkdir(parents=True, exist_ok=True)
    found = targets(args.bulk_journal); only = set(args.only.split(',')) if args.only else None
    names = [n for n in sorted(found, key=lambda n: found[n]['sdk']) if not only or n in only]

    def run(name):
        path = journal / (name + '.json')
        if path.is_file() and not args.redo:
            return name, json.loads(path.read_text(encoding='utf-8'))['result']
        command = [sys.executable, str(Path(__file__).resolve()), 'one'] + cap.child_options(args) + \
            ['--item', name, '--info', json.dumps(found[name])]
        try:
            done = subprocess.run(command, capture_output=True, text=True, timeout=1800)
            marker = [line for line in done.stdout.splitlines() if line.startswith('RESULT ')]
            row = json.loads(marker[-1][7:]) if done.returncode == 0 and marker else {'result': 'sdk_crashed'}
        except subprocess.TimeoutExpired:
            row = {'result': 'sdk_timeout'}
        if 'login_unavailable' in row:
            return name, 'NOT CAPTURED: ' + row['login_unavailable']
        row = dict(row, name=name, sdk=found[name]['sdk'], family_group=found[name]['family'], in_size=found[name]['in_size'])
        path.write_text(json.dumps(row) + '\n', encoding='utf-8')
        return name, row['result']
    with concurrent.futures.ThreadPoolExecutor(max_workers=args.jobs) as pool:
        for name, result in pool.map(run, names):
            print('%-48s %6d %s' % (name, found[name]['sdk'], result), flush=True)
            if result.startswith('NOT CAPTURED'):
                print(result, file=sys.stderr)
                return cap.EXIT_LOGIN_UNAVAILABLE
    return 0


# ------------------------------------------------------------------ generate

def layout(row):
    return {'name': row['name'], 'wire': row['wire'], 'family': row['family'], 'header_channel': row['header_channel'],
            'in_size': row['in_size'], 'start_tail': row.get('start_tail'), 'start_serialize': row.get('start_serialize'),
            'start_tail_size': row.get('start_tail_size'), 'start_rules': row.get('start_rules') or [], 'item_size': row['item_size'], 'struct_size': row['struct_size'],
            'validated': {int(k): v for k, v in row['validated'].items()}, 'view': row['view'], 'view_rules': row['view_rules'],
            'multi_item_block': bool(row.get('multi_item_block')), 'delivery': row.get('delivery', 'callback'),
            'max_count': row.get('max_count'), 'item_stride': row.get('item_stride'), 'max_body': row.get('max_body'),
            'item_form': row.get('item_form'), 'struct_template': row.get('struct_template'), 'len_out': row.get('len_out'),
            'ptr_out': row.get('ptr_out'), 'data_at': row.get('data_at')}


def fixture_row(row):
    keep = {k: row.get(k) for k in ('name', 'sdk', 'family_group', 'result', 'in_size', 'wire', 'family', 'header_channel',
                                    'item_size', 'struct_size', 'item_fixed', 'start_fixed', 'two_blocks', 'two_in_one_block', 'multi_item_block', 'prefix_checks',
                                    'statuses', 'sdk_faults', 'delivery', 'getnext_statuses', 'max_count', 'max_count_measured', 'item_stride',
                                    'max_body', 'short_checks', 'status13_events', 'twin', 'api', 'out_size_edges',
                                    'item_form', 'len_out', 'ptr_out', 'data_at', 'short_item_refused', 'max_measured',
                                    'request_equal_to_twin', 'beyond_max_body', 'status13_item_status')}
    for key in ('checks', 'start_checks'):
        if row.get(key):
            keep[key] = [{k: v for k, v in item.items() if k in ('input', 'sdk_sha256', 'native_equal', 'native_refused')} for item in row[key]]
    for key in ('view', 'start_serialize'):
        if row.get(key) is not None:
            keep[key + '_sha256'] = hashlib.sha256(json.dumps(row[key]).encode()).hexdigest()
    if row.get('start_tail') is not None:
        keep['start_tail'] = row['start_tail']
    if keep.get('statuses'):
        # Status callbacks in full; data callbacks only by length and digest (some are megabytes).
        keep['statuses'] = {label: dict(item, events=[[k, d] if k == 0 else [k, len(d) // 2, hashlib.sha256(bytes.fromhex(d)).hexdigest()]
                                                       for k, d in item['events']])
                            for label, item in keep['statuses'].items()}
    return {k: v for k, v in keep.items() if v is not None}


BLOCKERS = {
    'no_item_accepted': 'no random item was accepted by the SDK (no data callback): the item validation is outside the scan',
    'item_length_unclear': 'the structure kept changing with the item length (no fixed item prefix found)',
    'view_mismatch': 'the item -> structure view did not reproduce the SDK on every item (conversions outside the learned kinds)',
    'start_serialize_mismatch': 'the start structure -> request tail map did not reproduce the SDK',
    'item_pattern_rejected': 'the SDK rejected the index-pattern items',
    'status_semantics_unclear': 'the status blocks 1000/1002 gave neither the status callbacks measured on the other '
                                'identifiers nor, in GetNext mode, 1002 (finished) after the end block: another block form, not found',
    'getnext_struct_unclear': 'GetNext mode: the queued byte count of one item did not read back as one structure',
    'struct_too_large': 'the SDK structure exceeds 64 KiB (not mapped)',
    'too_many_validated_bytes': 'more than 32 item bytes are validated by the SDK (acceptance tables not swept)',
    'sdk_crashed': 'the SDK process crashed on synthetic input (recorded, skipped)',
    'start_pattern_rejected': 'the SDK rejected the index-pattern start structures',
    'length_buffer_mismatch': 'item = BE32 length + that many bytes (bytes after them ignored, a shorter item refused); the '
                              'structure is reproduced (constant template, LE32 length at 268, pointer at 272), but the buffer '
                              'the pointer designates reads as zeros inside the data callback, not the item bytes: content not modelled',
}


def expected_names(bulk_journal):
    """Identifiers the generated files must cover: every row of the committed coverage
    (a row never disappears silently) and, with ``bulk_journal``, every long-connection
    GET target of the bulk capture journal."""
    names = set()
    if COVERAGE.is_file():
        names |= {entry['name'] for entry in json.loads(COVERAGE.read_text(encoding='utf-8'))}
    if bulk_journal:
        names |= set(targets(bulk_journal))
    return names


def generate(args):
    rows = {}
    for path in sorted(Path(args.journal).glob('NET_DVR_*.json')):
        row = json.loads(path.read_text(encoding='utf-8')); rows[row['name']] = row
    missing = sorted(expected_names(getattr(args, 'bulk_journal', None)) - set(rows))
    if missing and not getattr(args, 'allow_partial', False):
        # Never replace the committed layouts/fixture/coverage with a partial journal.
        print('Journal incomplete (%d identifiers not captured: %s): nothing written.' % (len(missing), ', '.join(missing)),
              file=sys.stderr)
        return cap.EXIT_INCOMPLETE
    verified = {row['sdk']: layout(row) for row in rows.values() if row['result'] == 'verified'}
    lines = ['# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception',
             '"""GENERATED by tools/bulk_remote_capture.py generate. Do not edit by hand.', '',
             'Long-connection (NET_DVR_StartRemoteConfig) GETs measured from the original HCNetSDK V6.1.9.4',
             'on a loopback fake peer with synthetic data only: start request form, item length (one item',
             'per 1001 block), validated item bytes (256-value acceptance tables) and item -> SDK',
             'structure view (segments as in camera_native_bulk_config.apply).', '"""', '', 'REMOTES = {']
    for number in sorted(verified):
        lines.append('    %d: %r,' % (number, verified[number]))
    lines.extend(['}', ''])
    dll = next((row.get('DLL_sha256') for row in rows.values() if row.get('DLL_sha256')), None)
    data = {'reference_sdk': 'HCNetSDK V6.1.9.4', 'DLL_sha256': dll, 'loopback_peer_only': True, 'synthetic_only': True,
            'no_camera_contacted': True, 'date': time.strftime('%Y-%m-%d'), 'callback_mode': True, 'not_captured': missing,
            'rows': {name: fixture_row(rows[name]) for name in sorted(rows, key=lambda n: rows[n]['sdk'])}}
    coverage = []
    for name in sorted(rows, key=lambda n: rows[n]['sdk']):
        row = rows[name]
        entry = {'name': name, 'kind': 'command', 'module': 'camera_native_bulk_remote'}
        if row['result'] == 'verified':
            if row.get('twin'):
                evidence = ('NET_DVR_GetDeviceConfig with dwOutBufferSize exactly %d (other sizes: error 17, no request; dwCount and '
                            'condition are not sent): the same request %#x as %s and the same body -> structure view; bodies up to %d '
                            'bytes give item status 0 (longer: 43), a status-13 reply item status %s; structures byte-identical to the SDK '
                            'on the loopback bench (the twin check bodies, short bodies, the longest body). Raw offset-based bytes.'
                            % (row['struct_size'], row['wire'], row['twin'][8:], row['max_body'], row['status13_item_status']))
            elif row.get('item_form') == 'length_buffer':
                evidence = ('NET_DVR_StartRemoteConfig (callback mode): start request %#x; item = BE32 length + that many buffer '
                            'bytes (bytes after them ignored, a shorter item refused, 1 MiB accepted); the %d-byte structure is a '
                            'constant template, the length as LE32 at %d and a pointer to the SDK copy of the buffer at %d. Masked '
                            'structures and the buffer bytes read through the pointer inside the callback equal the native view '
                            'for lengths %s. Raw offset-based bytes; the native reader returns the structure with the pointer at 0 '
                            'and the buffer apart.' % (row['wire'], row['struct_size'], row['len_out'], row['ptr_out'],
                                                       '/'.join(str(n) for n in BUFFER_CHECK_LENGTHS)))
            elif row.get('delivery') == 'reply':
                evidence = ('NET_DVR_StartRemoteConfig, structure in the start reply (no blocks): start request %#x, reply body '
                            '(%d bytes read, shorter bodies as if zero-padded, up to %d bytes accepted) -> the %d-byte structure '
                            'of the single data callback between statuses 1001 and 1000; request and structure byte-identical to '
                            'the SDK on the loopback bench (patterns, random with flag bytes, all-0xFF, all-zero and short bodies). '
                            'Raw offset-based bytes.' % (row['wire'], row['item_size'], row['max_body'], row['struct_size']))
            elif row.get('delivery') == 'getnext':
                evidence = ('NET_DVR_StartRemoteConfig in GetNext mode (the SDK ignores the callback for this identifier): '
                            'start request %#x, item of %d bytes in a 1001 block (BE32 count%s), end block 1000 (BE32 0); '
                            'request, validated bytes and the %d-byte structure copied by NET_DVR_GetNextRemoteConfig '
                            'byte-identical to the SDK on the loopback bench (patterns, random, all-0xFF items). Raw offset-based bytes.'
                            % (row['wire'], row['item_size'], (' 1..128, records of %d bytes' % row['item_stride']) if row.get('max_count') == 128 else ' 1', row['struct_size']))
            else:
                evidence = ('NET_DVR_StartRemoteConfig (callback mode): start request %#x, item of %d bytes in a 1001 block '
                            '(BE32 count 1), end block 1000 (BE32 0); request, validated bytes and the %d-byte structure '
                            'byte-identical to the SDK on the loopback bench (patterns, random, all-0xFF items). Raw offset-based bytes.'
                            % (row['wire'], row['item_size'], row['struct_size']))
            if row['family_group'] in cap.OTHER_DEVICE:
                evidence += cap.DEVICE_NOTE
            entry.update(status='sdk_compared', evidence=evidence,
                         blocker='no physical check; one structure per reply' if row.get('delivery') == 'reply' else
                         'no physical check; one item per block only (several items per block or a nonzero end count refused)')
        else:
            entry.update(status='not_done', evidence='long-connection bench result %s' % row['result'],
                         blocker=BLOCKERS.get(row['result'], row['result']))
        coverage.append(entry)
    cap.write_all({LAYOUT_MODULE: '\n'.join(lines), FIXTURE: json.dumps(data, indent=1) + '\n',
                   COVERAGE: json.dumps(coverage, indent=1) + '\n'})
    print('Written %d long-connection layouts of %d rows; %d not captured' % (len(verified), len(rows), len(missing)))
    return 0


# ------------------------------------------------------------------ twins

# Identifiers that every Get/Set*Config scan up to 64 KiB refused but that GetDeviceConfig
# sends when dwOutBufferSize is exactly the structure size of a reply-mode twin
# (2026-11-30): name -> (SDK number, twin name).
TWINS = {'NET_DVR_GET_WORK_STATUS': (6189, 'NET_DVR_GET_WORK_STATUS_V50')}


def twin_survey(bench, name, twin):
    """GetDeviceConfig read of ``name`` against its 'reply' twin: exact output size, the
    request compared with the twin's start request, outputs compared with the twin's view on
    the twin's check bodies and on short bodies, the longest body with item status 0, and
    the item status of a status-13 reply."""
    number = TWINS[name][0]
    size = twin['struct_size']
    row = {'name': name, 'sdk': number, 'twin': twin['name'], 'family_group': twin['family_group'], 'delivery': 'reply',
           'api': 'NET_DVR_GetDeviceConfig', 'struct_size': size, 'item_size': twin['item_size'], 'in_size': 0}
    for key in ('wire', 'family', 'header_channel', 'start_tail', 'view', 'view_rules', 'view_unmapped', 'validated', 'item_fixed'):
        row[key] = twin.get(key)

    def read(body, out_size=size, status=1):
        ok, error, out, st, packets = bench.dread(number, 1, b'', body, twin['wire'], out_size=out_size, status=status, full=True)
        return ok, error, out[:out_size], struct.unpack('<I', st[:4])[0], packets
    edges = {}
    for out_size in (size - 1, size + 1, 65536):
        ok, error, _o, _s, packets = read(b'', out_size)
        edges[str(out_size)] = {'ok': ok, 'error': error, 'requests': len(packets)}
    row['out_size_edges'] = edges
    ok, _e, _o, item, packets = read(b'')
    remote = Remote(bench.sdk, bench.device, bench.uid, twin['sdk'], 0); remote.wire = twin['wire']
    _h, _e2, _ev, started = remote.call(None)
    row['request_equal_to_twin'] = bool(ok and item == 0 and len(packets) == 1 and len(started) == 1 and packets[0][16:] == started[0][16:])
    low, high = 0, REPLY_LARGE
    while low < high:  # longest body with item status 0
        middle = (low + high + 1) // 2
        ok, _e, _o, item, _p = read(bytes(middle))
        if ok and item == 0:
            low = middle
        else:
            high = middle - 1
    row['max_body'] = low
    beyond = [read(random.Random('twinbeyond:%d' % n).randbytes(low + n))[:4:3] for n in (1, 64)]
    row['beyond_max_body'] = [[ok, item] for ok, item in beyond]
    view = [tuple(x) for x in twin['view']]
    inputs = [(label, reply_check_input(twin['sdk'], label, twin['view'], twin['item_size'])) for label in ('seed1', 'seed2', 'seed3', 'ones', 'zero')]
    checks = []
    for label, body in inputs + [('short%d' % n, inputs[0][1][:n]) for n in REPLY_SHORT] + [('longest', inputs[1][1] + bytes(low - twin['item_size']))]:
        ok, _e, out, item, _p = read(body)
        padded = body[:twin['item_size']] + bytes(max(0, twin['item_size'] - len(body)))
        native = bulk.apply(view, padded, size, twin['view_rules'])
        checks.append({'input': label, 'SDK_accepted': bool(ok and item == 0), 'sdk_sha256': bulk.digest(out) if ok and item == 0 else None,
                       'native_equal': bool(ok and item == 0 and out == native)})
    row['checks'] = checks
    ok, _e, _o, item, _p = read(b'', status=13)
    row['status13_item_status'] = item if ok else None
    good = row['request_equal_to_twin'] and all(c['native_equal'] for c in checks) and \
        all(not e['ok'] and e['requests'] == 0 for e in edges.values()) and all(ok and item == 43 for ok, item in row['beyond_max_body'])
    row['result'] = 'verified' if good else 'twin_mismatch'
    return row


def twin(args):
    rows = {}
    for name, (_number, twin_name) in TWINS.items():
        twin_row = json.loads((Path(args.journal) / (twin_name + '.json')).read_text(encoding='utf-8'))
        if twin_row.get('result') != 'verified' or twin_row.get('delivery') != 'reply':
            raise SystemExit('%s: twin %s is not a verified reply-mode row.' % (name, twin_name))
        with oracle.bench(args) as (sdk, device, uid):
            sdk.fn('NET_DVR_SetRecvTimeOut', [U32], I32)(1000)
            bench = cap.Bench(sdk, device, uid); device.take()
            row = twin_survey(bench, name, twin_row)
            row['DLL_sha256'] = sdk.dll_sha256; row['sdk_faults'] = bench.faults
        (Path(args.journal) / (name + '.json')).write_text(json.dumps(row) + '\n', encoding='utf-8')
        rows[name] = row['result']
        print('%-48s %6d %s' % (name, row['sdk'], row['result']), flush=True)
    return 0


def main():
    parser = argparse.ArgumentParser(description=__doc__.split('\n')[0])
    sub = parser.add_subparsers(dest='mode', required=True)
    run = sub.add_parser('capture'); oracle.add_bench_arguments(run)
    run.add_argument('--bulk-journal', required=True); run.add_argument('--journal', required=True)
    run.add_argument('--only'); run.add_argument('--jobs', type=int, default=4); run.add_argument('--redo', action='store_true')
    run = sub.add_parser('one'); oracle.add_bench_arguments(run); run.add_argument('--item', required=True); run.add_argument('--info', required=True)
    run = sub.add_parser('twin'); oracle.add_bench_arguments(run); run.add_argument('--journal', required=True)
    run = sub.add_parser('generate'); run.add_argument('--journal', required=True)
    run.add_argument('--bulk-journal', help='bulk capture journal: its long-connection targets must all be captured')
    run.add_argument('--allow-partial', action='store_true', help='write even when some identifiers were not captured')
    args = parser.parse_args()
    if getattr(args, 'relay_ini', None) or getattr(args, 'relay_camera', None):
        raise SystemExit('Relay mode is not offered by this capture.')
    return {'capture': capture, 'one': one, 'twin': twin, 'generate': generate}[args.mode](args)


if __name__ == '__main__':
    raise SystemExit(main())
