# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Capture the device-family functions the owner's cameras do not declare, loopback only.

NOT part of the runtime package and never imported by it. Families face_db,
vca_analytics and other_device of docs/sdk-api-inventory.json (plus a few
not_applicable functions of other device families). Uses tools/sdk_oracle.py: the
original SDK logs in to a fake device on 127.0.0.1 (synthetic login) and every request
is answered by the fake device with synthetic data. No camera or other host is
contacted.

    python tools/devfam_functions_sdk_capture.py capture --sdk-dir <folder with HCNetSDK.dll> [--only NAME,...]
    python tools/devfam_functions_sdk_capture.py generate      # writes camera_native_devfam_layouts.py
    python tools/devfam_functions_sdk_capture.py compare

Method (black-box only, no DLL code or data is read):

* the argument shapes come from the public function pages (open.hikvision.com); where a
  structure size is checked the size word was scanned until the SDK stopped answering
  error 17; a structure the SDK does not check is passed as a large synthetic buffer and
  the bytes it reads are found from the learned map;
* the integer arguments and the input structure form one "virtual input" (integers as
  four little-endian bytes each, then the structure bytes). Three index patterns (low
  byte, high byte, random) identify every input offset; the request bytes 30:32 + tail
  are mapped to the input byte they copy or to a constant (the learner of
  tools/maintenance_sdk_capture.py), then the map is checked on three random inputs and
  an all-0xFF input;
* for reads, the one accepted reply body length is found (the SDK answers error 6 below
  it and 43 above it), and the reply -> output-structure map is learned and checked the
  same way; output bytes the SDK never writes are recorded as ``untouched``;
* replies with header status 13 and an empty positive reply are recorded with the SDK
  error they produce.

One child process (and one bench login) per function, so an SDK crash on synthetic
input costs only that function. Results: test_devfam_sdk_fixtures.json. Header bytes
8:12 (auth word) and 24:30 (client MAC) are bench-specific and never compared.
"""
from __future__ import annotations
import argparse
import ctypes as C
import hashlib
import json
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

FIXTURE = ROOT / 'tests' / 'fixtures' / 'test_devfam_sdk_fixtures.json'
LAYOUTS = ROOT / 'localcamhub_app/cameras/hikvision/camera_native_devfam_layouts.py'
U64 = C.c_uint64
ACK = oracle.ACK
SLACK = 65536
SEEDS = (1, 2, 3)
MAX_REPLY = 60000
OTHER = frozenset((oracle.LOGIN, oracle.LOGOUT, 0x30000))
SENTINELS = (0xEE, 0x11)


# ------------------------------------------------------------------ argument specs
def uid():
    return ('uid',)


def num(name, base=1, alt=2, learn=True):
    """Integer argument: part of the virtual input (4 LE bytes) when ``learn``."""
    return ('int', name, base, alt, learn)


def const(value):
    return ('const', value)


def inp(name, size, keep=None, zero=(), fill=0):
    """Input structure pointer; ``keep`` {offset: bytes} fixed in every pattern, ``zero``
    (start, end) ranges kept zero (pointer fields); ``fill``: byte of the base input
    (a zeroed structure is refused by some functions)."""
    return ('in', name, size, keep or {}, tuple(zero), fill)


def out(name, size):
    return ('out', name, size)


def text(value):
    return ('str', value)


def null():
    return ('null',)


def size_word(size):
    return {0: struct.pack('<I', size)}


S = size_word

# family, kind, arguments. kind: get (output structure), set (ACK), control (ACK, no input
# structure), call (input and output structures).
SPECS = {
    # -- VCA / smart analytics ----------------------------------------------------------
    'NET_DVR_GetVCAVersion': ('vca_analytics', 'get', [uid(), num('channel'), out('version', 64)]),
    'NET_DVR_GetVcaDevWorkState': ('vca_analytics', 'get', [uid(), out('work_state', 4096)]),
    'NET_DVR_GetSceneMode': ('vca_analytics', 'get', [uid(), num('channel'), out('scene_mode', 64)]),
    'NET_DVR_SetSceneMode': ('vca_analytics', 'control', [uid(), num('channel'), num('scene_mode', 3, 4)]),
    'NET_DVR_GetBehaviorParamKey': ('vca_analytics', 'get', [uid(), num('channel'), num('parameter_key', 5, 6), out('value', 64)]),
    'NET_DVR_SetBehaviorParamKey': ('vca_analytics', 'control', [uid(), num('channel'), num('parameter_key', 5, 6), num('value', 7, 8)]),
    'NET_DVR_GetVCADrawMode': ('vca_analytics', 'get', [uid(), num('channel'), out('draw_mode', 256)]),
    'NET_DVR_SetVCADrawMode': ('vca_analytics', 'set', [uid(), num('channel'), inp('draw_mode', 256)]),
    'NET_DVR_GetPositionRule': ('vca_analytics', 'get', [uid(), num('channel'), num('position', 0, 1), out('rule', 8192)]),
    'NET_DVR_GetPositionRule_V41': ('vca_analytics', 'get', [uid(), num('channel'), num('position', 0, 1), out('rule', 8192)]),
    'NET_DVR_SetPositionRule': ('vca_analytics', 'set', [uid(), num('channel'), num('position', 0, 1), inp('rule', 4096)]),
    'NET_DVR_SetPositionRule_V41': ('vca_analytics', 'set', [uid(), num('channel'), num('position', 0, 1), inp('rule', 4096)]),
    'NET_DVR_GetPositionLimitAngle': ('vca_analytics', 'get', [uid(), num('channel'), num('position', 0, 1), out('limit_angle', 1024)]),
    'NET_DVR_SetPositionLimitAngle': ('vca_analytics', 'set', [uid(), num('channel'), num('position', 0, 1), inp('limit_angle', 1024)]),
    'NET_DVR_GetPatrolLimitAngle': ('vca_analytics', 'get', [uid(), num('channel'), num('patrol', 0, 1), out('limit_angle', 1024)]),
    'NET_DVR_SetPatrolLimitAngle': ('vca_analytics', 'set', [uid(), num('channel'), num('patrol', 0, 1), inp('limit_angle', 1024)]),
    'NET_DVR_GetPatrolTrack': ('vca_analytics', 'get', [uid(), num('channel'), num('patrol', 0, 1), out('track', 2048)]),
    'NET_DVR_SetPatrolTrack': ('vca_analytics', 'set', [uid(), num('channel'), num('patrol', 0, 1), inp('track', 2048)]),
    # -- other device: front panel, zero-channel, pictures, SMS, dial ---------------------
    'NET_DVR_ClickKey': ('other_device', 'control', [uid(), num('key', 5, 6)]),
    'NET_DVR_LockPanel': ('other_device', 'control', [uid()]),
    'NET_DVR_UnLockPanel': ('other_device', 'control', [uid()]),
    'NET_DVR_StartPanelKey': ('other_device', 'control', [uid()]),
    'NET_DVR_StopPanelKey': ('other_device', 'control', [uid()]),
    'NET_DVR_ZeroTurnOver': ('other_device', 'control', [uid(), num('channel'), num('next_preview', 1, 0)]),
    'NET_DVR_PicControl': ('other_device', 'control', [uid(), num('use_type', 1, 2), num('pic_index', 2, 3), num('command', 3, 4)]),
    'NET_DVR_GetSmsContent': ('other_device', 'get', [uid(), num('sms_index', 3, 4), out('content', 8192)]),
    'NET_DVR_GetDialParam': ('other_device', 'get', [uid(), inp('phone', 64), out('dial_param', 4096)]),
    'NET_DVR_SendSms': ('other_device', 'set', [uid(), inp('sms', 2048)]),
    # -- face / snapshot databases and block lists ---------------------------------------
    'NET_DVR_AddDataBase': ('face_db', 'set', [uid(), inp('database', 128, S(128))]),
    'NET_DVR_UpdateDataBase': ('face_db', 'set', [uid(), inp('database', 128, S(128))]),
    'NET_DVR_DeleteDataBase': ('face_db', 'set', [uid(), inp('delete', 76, S(76))]),
    'NET_DVR_FindDataBase': ('face_db', 'open', [uid(), inp('condition', 1024)], {'close': 'NET_DVR_FindDataBaseClose', 'next': 'NET_DVR_FindNextDataBase'}),
    'NET_DVR_InquireSnapDBRecord': ('face_db', 'open', [uid(), num('database', 7, 8), inp('condition', 1024)], {}),
    'NET_DVR_SearchSnapDB': ('face_db', 'open', [uid(), inp('condition', 2048)], {}),
    'NET_DVR_DeleteSnapDBRecord': ('face_db', 'set', [uid(), num('database', 7, 8), inp('delete', 1024)]),
    'NET_DVR_AddFaceDBRecord': ('face_db', 'set', [uid(), num('database', 7, 8), inp('record', 304, S(304))]),
    'NET_DVR_FastAddFaceDBRecord': ('face_db', 'set', [uid(), num('database', 7, 8), inp('record', 320, S(320))]),
    'NET_DVR_UpdateFaceDBRecord': ('face_db', 'set', [uid(), num('database', 7, 8), inp('record', 304, S(304))]),
    'NET_DVR_DeleteFaceDBRecord': ('face_db', 'set', [uid(), num('database', 7, 8), inp('delete', 1024)]),
    'NET_DVR_InquireFaceDBRecord': ('face_db', 'open', [uid(), inp('condition', 1024)], {}),
    'NET_DVR_SearchFaceDB': ('face_db', 'open', [uid(), inp('condition', 2048)], {}),
    # Entry length 3100 found by a separate scan (4..4096 bytes, BE32 size word): the only one FindNextSnapPic accepted.
    'NET_DVR_FindSnapPicture': ('face_db', 'open', [uid(), inp('condition', 1024)],
                                {'close': 'NET_DVR_FindSnapPicClose', 'next': 'NET_DVR_FindNextSnapPic', 'entry_sizes': (3100,)}),
    'NET_DVR_AdvanceFindSnapPicture': ('face_db', 'open', [uid(), inp('condition', 1024)],
                                       {'close': 'NET_DVR_FindSnapPicClose', 'next': 'NET_DVR_FindNextSnapPic', 'entry_sizes': (3100,)}),
    'NET_DVR_GetFaceMatchPic': ('face_db', 'call', [uid(), inp('condition', 36, S(36)), out('picture', 4096)]),
    'NET_DVR_FindMatchPicture': ('face_db', 'call', [uid(), inp('condition', 1024), out('result', 8192)]),
    'NET_DVR_DetectImage': ('face_db', 'call', [uid(), inp('image', 216, S(216)), out('result', 8192)]),
    'NET_DVR_DetectImage_V50': ('face_db', 'call', [uid(), inp('image', 216, S(216)), out('result', 8192)]),
    'NET_DVR_AddBlockList': ('face_db', 'set', [uid(), num('channel'), inp('block_list', 744, S(744))]),
    'NET_DVR_FastAddBlockList': ('face_db', 'set', [uid(), num('channel'), inp('block_list', 352, S(352))]),
    'NET_DVR_UpdateBlockList': ('face_db', 'set', [uid(), num('channel'), inp('block_list', 744, S(744))]),
    'NET_DVR_DelBlockList': ('face_db', 'control', [uid(), num('channel'), num('register_id', 7, 8)]),
    'NET_DVR_FindBlockList': ('face_db', 'open', [uid(), inp('condition', 1024)], {'close': 'NET_DVR_FindBlockListClose', 'next': 'NET_DVR_FindNextBlockList'}),
    'NET_DVR_GetBlockListPicture': ('face_db', 'call', [uid(), num('channel'), out('picture', 8192)]),
    'NET_DVR_GetPictureModel': ('vca_analytics', 'call', [uid(), inp('picture', 1024), out('model', 8192)]),
    # -- playback family: backups to the device's own media (keys "name:type" select the
    # dwBackupType of NET_DVR_Backup; the handle is closed with StopBackup) --------------
    'NET_DVR_BackupByName': ('playback', 'open', [uid(), inp('backup', 3832, S(3832))], {'close': 'NET_DVR_StopBackup', 'nul_free': True}),
    'NET_DVR_BackupByTime': ('playback', 'open', [uid(), inp('backup', 120)], {'close': 'NET_DVR_StopBackup'}),
    'NET_DVR_BackupPicture': ('playback', 'open', [uid(), inp('backup', 8276, S(8276))], {'close': 'NET_DVR_StopBackup'}),
    'NET_DVR_Backup:1': ('playback', 'open', [uid(), const(1), inp('backup', 3832, S(3832)), const(3832)], {'close': 'NET_DVR_StopBackup', 'nul_free': True}),
    'NET_DVR_Backup:2': ('playback', 'open', [uid(), const(2), inp('backup', 120, S(120)), const(120)], {'close': 'NET_DVR_StopBackup'}),
    'NET_DVR_Backup:3': ('playback', 'open', [uid(), const(3), inp('backup', 8276, S(8276)), const(8276)], {'close': 'NET_DVR_StopBackup'}),
    'NET_DVR_Backup:4': ('playback', 'open', [uid(), const(4), inp('backup', 364, S(364)), const(364)], {'close': 'NET_DVR_StopBackup'}),
    'NET_DVR_Backup:5': ('playback', 'open', [uid(), const(5), inp('backup', 196, S(196)), const(196)], {'close': 'NET_DVR_StopBackup'}),
    # A zeroed condition is refused locally (17); a condition filled with 0x01 bytes is
    # accepted (bench 2026-11-27), so random patterns are learnable. Results: 112-byte
    # NET_DVR_SearchNextInfo entries (six BE32 start + six BE32 end + 64 bytes, as for the
    # legacy SmartSearch), closed with StopSearch.
    # Union selected by the byte at 76 (bench): values 0..3 fill request bytes 54..833,
    # every other value leaves them zero. Value 0 = a 6144-byte grid at 96..6239 sent as
    # 768 bytes (OR of byte << bit) plus byte 77 at 822; bytes past 6239 are never read.
    # Bytes 1024..6239 are kept zero outside the grid case (they only matter there).
    'NET_DVR_SmartSearch_V40': ('playback', 'open', [uid(), inp('condition', 6240, zero=((1024, 6240),), fill=1)],
                                {'validated': True, 'union': {'selector': (76,), 'values': (0, 1, 2, 3), 'grid': {0: (96, 6144, 54)}},
                                 'close': 'NET_DVR_StopSearch', 'next': 'NET_DVR_SearchNextInfo', 'entry_sizes': (112,), 'entry_headers': ('none',)}),
    # Union selected by the WORD at 148 (bench): values 0..3 fill request bytes 56..313.
    'NET_DVR_SmartSearchPicture': ('vca_analytics', 'open', [uid(), inp('condition', 1024, fill=1)],
                                   {'validated': True, 'union': {'selector': (148, 149), 'values': (0, 1, 2, 3)},
                                    'close': 'NET_DVR_CloseSmartSearchPicture', 'next': 'NET_DVR_FindNextSmartPicture'}),
    # The first byte selects the playback form (1 -> 0x30101, 2 -> 0x30102 on the bench).
    'NET_DVR_PlaybackRequest:1': ('playback', 'open', [uid(), inp('request', 1024, {0: b'\x01'}, fill=1)], {'validated': True, 'close': 'NET_DVR_StopPlayBack'}),
    'NET_DVR_PlaybackRequest:2': ('playback', 'open', [uid(), inp('request', 1024, {0: b'\x02'}, fill=2)], {'validated': True, 'close': 'NET_DVR_StopPlayBack'}),
    'NET_DVR_PreviewRequest': ('preview', 'open', [uid(), num('value', 1, 2), inp('request', 1024)] + [out('out%d' % k, 4096) for k in range(5)],
                               {'settle': .5, 'keep_commands': (0x30000,)}),
}


# ------------------------------------------------------------------ bench helpers
def fields(packet):
    item = oracle.request_fields(packet)
    return {'command': item['command'], 'family': item['family'], 'size': item['size'],
            'channel_be16': item['channel_be16'], 'tail': item['tail'].hex()}


def virtual_layout(args):
    """[(arg index, offset, length)] of the learnable parts of the virtual input."""
    parts, offset = [], 0
    for index, arg in enumerate(args):
        if arg[0] == 'int' and arg[4]:
            parts.append((index, offset, 4)); offset += 4
        elif arg[0] == 'in':
            parts.append((index, offset, arg[2])); offset += arg[2]
    return parts, offset


def base_virtual(args, alt=None):
    parts, size = virtual_layout(args)
    data = bytearray(size)
    for index, offset, length in parts:
        arg = args[index]
        if arg[0] == 'int':
            struct.pack_into('<I', data, offset, (arg[3] if alt == index else arg[2]) & 0xFFFFFFFF)
        else:
            if len(arg) > 5 and arg[5]:
                data[offset:offset + length] = bytes([arg[5]]) * length
            for start, end in arg[4]:
                data[offset + start:offset + end] = bytes(end - start)
            for at, value in arg[3].items():
                data[offset + at:offset + at + len(value)] = value
    return bytes(data)


def fixed_map(args, ints_fixed=False):
    """{virtual offset: byte} kept in every pattern (structure 'keep', zero ranges, fixed ints)."""
    parts, _ = virtual_layout(args); fixed = {}
    for index, offset, length in parts:
        arg = args[index]
        if arg[0] == 'int':
            if ints_fixed:
                for k, b in enumerate(struct.pack('<I', arg[2] & 0xFFFFFFFF)):
                    fixed[offset + k] = b
            continue
        for at, value in arg[3].items():
            for k, b in enumerate(value):
                fixed[offset + at + k] = b
        for start, end in arg[4]:
            for k in range(start, end):
                fixed[offset + k] = 0
    return fixed


NUL_FREE = False  # set per function (spec option 'nul_free'): learn with patterns without zero bytes
SETTLE = 0  # spec option 'settle': seconds to wait for requests sent after the call returned
KEEP = frozenset()  # spec option 'keep_commands': wire commands of OTHER that this function itself sends


def patterns(size, seed_text, fixed):
    low = bytearray(k & 255 for k in range(size)); high = bytearray(((k >> 8) + 0x5a) & 255 for k in range(size))
    rand = bytearray(random.Random(seed_text).randbytes(size))
    if NUL_FREE:
        # NUL-terminated text fields stop copying at the first zero byte: patterns
        # without zeros keep every copied byte visible (still unique for size < 65025).
        low = bytearray(k % 255 + 1 for k in range(size)); high = bytearray(((k >> 8) + 0x5a) % 255 + 1 for k in range(size))
        rand = bytearray(b or 1 for b in rand)
    for item in (low, high, rand):
        for k, b in fixed.items():
            item[k] = b
    return [bytes(low), bytes(high), bytes(rand)]


def random_input(size, seed_text, fixed):
    data = bytearray(random.Random(seed_text).randbytes(size))
    for k, b in fixed.items():
        data[k] = b
    return bytes(data)


def ones_input(size, fixed):
    data = bytearray(b'\xff' * size)
    for k, b in fixed.items():
        data[k] = b
    return bytes(data)


def digest(data):
    return hashlib.sha256(bytes(data)).hexdigest()


class Bench:
    def __init__(self, sdk, device, uid_value):
        self.sdk, self.device, self.uid = sdk, device, uid_value
        self.violations = []; self.last = None; self.find_next = None; self.found = []
        self.close = {name: spec[3]['close'] for name, spec in SPECS.items() if len(spec) > 3 and 'close' in spec[3]}

    def call(self, name, args, virtual, reply, sentinel=0):
        """One SDK call. ``reply``: bytes for the fake device or None (positive ACK)."""
        self.device.handlers.clear()
        self.device.default = reply if reply is not None else ACK
        parts, _ = virtual_layout(args); where = {index: (offset, length) for index, offset, length in parts}
        keep, real, outputs = [], [], []
        for index, arg in enumerate(args):
            kind = arg[0]
            if kind == 'uid':
                real.append(self.uid)
            elif kind == 'int':
                value = struct.unpack_from('<I', virtual, where[index][0])[0] if index in where else arg[2]
                real.append(value)
            elif kind == 'const':
                real.append(arg[1] & 0xFFFFFFFFFFFFFFFF)
            elif kind == 'null':
                real.append(0)
            elif kind == 'str':
                buf = C.create_string_buffer(arg[1] + b'\0', len(arg[1]) + 1 + 64); keep.append(buf); real.append(C.cast(buf, C.c_void_p).value)
            elif kind == 'in':
                offset, length = where[index]
                buf = C.create_string_buffer(length + SLACK); C.memmove(buf, virtual[offset:offset + length], length)
                keep.append(buf); real.append(C.cast(buf, C.c_void_p).value)
            elif kind == 'out':
                buf = C.create_string_buffer(bytes([sentinel]) * (arg[2] + SLACK), arg[2] + SLACK); keep.append(buf); outputs.append((buf, arg[2]))
                real.append(C.cast(buf, C.c_void_p).value)
        function = getattr(self.sdk.lib, name.split(':')[0]); function.argtypes = [U64] * len(real); function.restype = C.c_int32
        try:
            result = function(*real)
        except OSError as failure:  # access violation inside the SDK (caught by ctypes)
            self.violations.append({'message': str(failure), 'virtual': bytes(virtual)})
            time.sleep(.03); self.device.take()
            return None, None, [], [b''] * len(outputs)
        error = self.sdk.last_error()
        self.last = (int(result), int(error))
        close = self.close.get(name)
        if self.find_next and result >= 0:
            self.found = self._drain(result)
        if SETTLE:
            time.sleep(SETTLE)  # the SDK sends some requests from another thread after returning
        if close and result >= 0:
            closer = getattr(self.sdk.lib, close); closer.argtypes = [U64]; closer.restype = C.c_int32; closer(result)
        time.sleep(.03)
        packets = [p for p in self.device.take() if struct.unpack_from('!I', p, 12)[0] not in OTHER - KEEP]
        return int(result), int(error), packets, [buf.raw[:cap] for buf, cap in outputs]

    def _drain(self, handle, limit=4):
        """FindNext-style loop on an open handle: [(state, output bytes)]."""
        name, cap, sentinel = self.find_next
        function = getattr(self.sdk.lib, name); function.argtypes = [U64, U64]; function.restype = C.c_int32
        results = []; deadline = time.monotonic() + 1.5
        while time.monotonic() < deadline and len(results) < limit:
            buf = C.create_string_buffer(bytes([sentinel]) * (cap + SLACK), cap + SLACK)
            try:
                state = function(handle, C.cast(buf, C.c_void_p).value)
            except OSError as failure:
                results.append(('violation', str(failure)[:80])); break
            if state == 1002:
                time.sleep(.01); continue
            results.append((int(state), buf.raw[:cap]))
            if state != 1000:
                break
        return results


def ok_result(result):
    return result > 0 or result == 1


# ------------------------------------------------------------------ learning
def infer(patterns_, outputs, size):
    import maintenance_sdk_capture as learner
    return learner.infer(patterns_, outputs, size)


def apply(segments, source, size, rules=(), strings=()):
    from localcamhub_app.cameras.hikvision import camera_native_maintenance_config as config
    out = bytearray(config.apply_segments(segments, source, size, rules))
    for start, length in strings:  # same post-processing as camera_native_devfam.apply_segments
        end = out.find(bytes(1), start, start + length)
        if end >= 0:
            out[end:start + length] = bytes(start + length - end)
    return bytes(out)


def nul_free_input(size, seed_text, fixed):
    data = bytearray(b or 1 for b in random.Random(seed_text).randbytes(size))
    for k, b in fixed.items():
        data[k] = b
    return bytes(data)


def find_strings(run, learned, size, fixed, seed_text):
    """Output ranges that behave as NUL-terminated text: a zero written at the source of
    their first byte makes the SDK write zeros up to the end of the range (and nothing
    else changes). Probed byte by byte from a NUL-free random input."""
    base = nul_free_input(size, 'str:' + seed_text, fixed)
    reference = run(base)
    if reference is None:
        return [], 'base_rejected'
    cells, _special = to_cells(learned['segments'], learned['out_size'])
    found = []; position = 0; odd = []
    while position < learned['out_size']:
        kind, source = cells[position]
        if kind != 'w' or source in fixed:
            position += 1; continue
        probe = bytearray(base); probe[source] = 0
        got = run(bytes(probe))
        if got is None:
            odd.append(position); position += 1; continue
        changed = [j for j in range(len(got)) if got[j] != reference[j]]
        if changed == [position]:
            position += 1; continue
        if changed and changed[0] == position and changed == list(range(position, changed[-1] + 1)) and not any(got[j] for j in changed):
            found.append([position, len(changed)]); position += len(changed); continue
        odd.append(position); position += 1
    return found, odd


def resolve_coincidences(run, pats, outputs, segments, out_size, fixed, seed_text):
    """Input offsets where the three patterns hold the same byte (the two index patterns
    meet once every 256 bytes and the random one may match too) look like constants to
    the learner. A fourth random pattern tells which "constant" output bytes copy them."""
    low, high, rand = pats
    same = {k: low[k] for k in range(len(low)) if low[k] == high[k] == rand[k] and k not in fixed}
    if not same:
        return segments
    extra = bytearray(random.Random('4th:' + seed_text).randbytes(len(low)))
    if NUL_FREE:
        extra = bytearray(b or 1 for b in extra)
    for k, b in fixed.items():
        extra[k] = b
    fourth = run(bytes(extra))
    if fourth is None or len(fourth) != out_size:
        return segments
    cells, special = to_cells([list(s) for s in segments], out_size)
    for i, (kind, value) in enumerate(cells):
        if kind != 'c' or fourth[i] == outputs[0][i]:
            continue
        candidates = [k for k, b in same.items() if b == outputs[0][i] and extra[k] == fourth[i]]
        if len(candidates) == 1:
            cells[i] = ('w', candidates[0])
    return [tuple(s) for s in from_cells(cells, special)]


def find_validated(run, base, fixed, start, size):
    """Bytes the SDK checks (error 17 when changed): from an accepted base input, each free
    byte is set to 0x00, 0xA5 and 0xFF in turn; a refusal marks it validated. Then every
    value 0..255 of each validated byte is tried (rest of the base unchanged). A refusal
    counts only when the same probe is refused again: the bench sometimes loses one call
    (a byte seen once as validated, with 255 of 256 values accepted, was a lost call)."""
    if run(base) is None:
        return {'bytes': [], 'accepted': {}, 'base_rejected': True}

    def refused(probe):
        return run(probe) is None and run(probe) is None and run(probe) is None
    marked = []
    for k in range(start, size):
        if k in fixed:
            continue
        for value in (0x00, 0xA5, 0xFF):
            if value == base[k]:
                continue
            probe = bytearray(base); probe[k] = value
            if refused(bytes(probe)):
                marked.append(k); break
    accepted = {}
    for k in marked:
        values = []
        for value in range(256):
            probe = bytearray(base); probe[k] = value
            if value == base[k] or run(bytes(probe)) is not None or run(bytes(probe)) is not None:
                values.append(value)
        accepted[k] = values
    return {'bytes': marked, 'accepted': accepted}


def place_validated(run, learned, base, validated):
    """Where a validated byte lands in the request: two other accepted values, the output
    byte that follows them exactly (a plain copy) is mapped; otherwise it stays fixed."""
    cells, special = to_cells(learned['segments'], learned['out_size']); placed = {}
    reference = run(base)
    for k, values in validated['accepted'].items():
        others = [v for v in values if v != base[k]]
        if len(others) < 2 or reference is None:
            continue
        outs = []
        for value in others[:1] + others[-1:]:
            probe = bytearray(base); probe[k] = value; outs.append((value, run(bytes(probe))))
        if any(o is None or len(o) != len(reference) for _, o in outs):
            continue
        changed = {j for _, o in outs for j in range(len(o)) if o[j] != reference[j]}
        if len(changed) == 1:
            j = changed.pop()
            if all(o[j] == v for v, o in outs) and reference[j] == base[k]:
                cells[j] = ('w', k); placed[k] = {'position': j, 'values': values}
    learned['segments'] = [tuple(x) for x in from_cells(cells, special)]
    return placed


def learn(run, size, fixed, seed_text):
    pats = patterns(size, seed_text, fixed)
    outputs = []; rejected = []
    for item in pats:
        outputs.append(run(item))
        if outputs[-1] is None:
            rejected.append(getattr(run, 'last', None))
    if any(item is None for item in outputs):
        return {'result': 'pattern_rejected', 'rejected_with': rejected}
    out_size = len(outputs[0])
    if any(len(item) != out_size for item in outputs):
        return {'result': 'output_size_varies', 'sizes': [len(item) for item in outputs]}
    segments, unmapped = infer(pats, outputs, out_size)
    segments = resolve_coincidences(run, pats, outputs, segments, out_size, fixed, seed_text)
    zero = bytearray(size)
    for k, b in fixed.items():
        zero[k] = b
    observed = run(bytes(zero)); rules = []
    if observed is not None and len(observed) == out_size:
        native = apply(segments, bytes(zero), out_size)
        differ = {i for i in range(out_size) if native[i] != observed[i]}
        for start, length, kind, origin, step in segments:
            covered = differ & set(range(start, start + length))
            if kind == 'w' and length <= 8 and covered:
                rules.append((start, length, origin, step, observed[start:start + length].hex())); differ -= covered
    return {'result': 'learned', 'segments': [list(s) for s in segments], 'rules': [list(r) for r in rules], 'unmapped': unmapped, 'out_size': out_size}


def violation_address(message):
    import re
    found = re.search(r'(reading|writing) 0x([0-9A-Fa-f]+)', message)
    return int(found.group(2), 16) if found else None


def learn_with_pointers(bench, run, size, fixed, seed_text, pointers, attempts=8, start=0):
    """learn(); when a pattern makes the SDK fault on an address made of pattern bytes,
    that 8-byte field is a pointer: keep it (and the 8 bytes before it, the usual length
    word) zero and learn again. The faulting address is read from the exception text."""
    for _ in range(attempts):
        bench.violations.clear()
        learned = learn(run, size, fixed, seed_text)
        if learned['result'] == 'learned':
            return learned
        if learned['result'] != 'pattern_rejected':
            return learned
        located = False
        for violation in bench.violations:
            address = violation_address(violation['message']); data = violation['virtual']
            if address is None or address < 0x10000:
                continue
            for k in range(start, len(data) - 7):
                if 0 <= address - struct.unpack_from('<Q', data, k)[0] < 0x10000:
                    start = max(0, k - 8)
                    pointers.append({'pointer_offset': k, 'zeroed': [start, k + 8], 'fault': violation['message'][:80]})
                    for j in range(start, k + 8):
                        fixed[j] = 0
                    located = True; break
            if located:
                break
        if not located:
            found = bisect_pointers(bench, run, size, fixed, seed_text, start)
            if not found:
                learned['violations'] = [v['message'][:80] for v in bench.violations[:3]]
                return learned
            for k, why in found:
                pointers.append({'pointer_offset': k, 'zeroed': [k, k + 8], 'fault': why})
                for j in range(k, min(size, k + 8)):
                    fixed[j] = 0
    return learned


def bisect_pointers(bench, run, size, fixed, seed_text, start=0):
    """8-byte fields whose random content makes the SDK fault (pointers, or lengths of a
    pointed-to buffer): found by randomizing halves of the free fields, rest zero."""
    # Structure bytes only (integer arguments are handled by place_ints), 4-aligned in the structure.
    free = [k for k in range(start, size - 7) if (k - start) % 4 == 0 and not all(j in fixed for j in range(k, k + 8))]
    rand = random.Random('ptr:' + seed_text).randbytes(size)

    def faults(group):
        data = bytearray(size)
        for k in group:
            data[k:k + 8] = rand[k:k + 8]
        for k, b in fixed.items():
            data[k] = b
        bench.violations.clear(); accepted = run(bytes(data)) is not None
        return 'access violation' if bench.violations else (None if accepted else 'rejected %s' % (getattr(run, 'last', None),))
    aligned = free
    whole = faults(aligned)
    if not whole:
        return []
    found = []

    def split(group, why):
        if len(found) > 24:
            return
        if len(group) == 1:
            found.append((group[0], why)); return
        half = len(group) // 2
        a, b = group[:half], group[half:]
        fa, fb = faults(a), faults(b)
        if fa:
            split(a, fa)
        if fb:
            split(b, fb)
        if not fa and not fb:
            found.extend((k, why + ' (combination)') for k in group[:2])
    split(aligned, whole)
    return sorted(set(found))


def to_cells(segments, size):
    cells = [('c', 0)] * size; special = []
    for start, length, kind, origin, step in segments:
        if kind in ('v4', 'v6'):
            special.append([start, length, kind, origin, step])
            for j in range(start, start + length):
                cells[j] = ('skip', 0)
            continue
        for j in range(length):
            cells[start + j] = ('c', origin) if kind == 'c' else (('x', 0) if kind == 'x' else ('w', origin + step * j))
    return cells, special


def from_cells(cells, special):
    segments = []
    for i, (kind, value) in enumerate(cells):
        if kind == 'skip':
            continue
        if segments:
            start, length, last_kind, origin, step = segments[-1]
            if start + length == i and kind == last_kind == 'c' and value == origin:
                segments[-1][1] += 1; continue
            if start + length == i and kind == last_kind == 'w':
                if length == 1 and value in (origin + 1, origin - 1):
                    segments[-1][1] = 2; segments[-1][4] = value - origin; continue
                if length > 1 and value == origin + step * length:
                    segments[-1][1] += 1; continue
        segments.append([i, 1, kind, value, 1])
    return sorted(segments + special)


INT_PROBES = tuple(range(0, 65)) + (255, 256, 0x7FFFFFFF, 0x80000000, 0xFFFFFFFF)


def place_ints(bench, name, args, learned, run_request):
    """Integers the SDK range-checks: accepted values and where three of them land."""
    parts, _ = virtual_layout(args); where = {index: offset for index, offset, _ in parts}
    cells, special = to_cells(learned['segments'], learned['out_size']); placed = {}
    for index, arg in enumerate(args):
        if arg[0] != 'int' or not arg[4]:
            continue
        offset = where[index]; accepted = []
        for value in INT_PROBES:
            virtual = bytearray(base_virtual(args)); struct.pack_into('<I', virtual, offset, value)
            if run_request(bytes(virtual)) is not None:
                accepted.append(value)
        values = [v for v in (arg[2], arg[3], accepted[-1] if accepted else None) if v is not None]
        outs = []
        for value in values:
            virtual = bytearray(base_virtual(args)); struct.pack_into('<I', virtual, offset, value)
            outs.append(run_request(bytes(virtual)))
        position = None
        if None not in outs and len({len(o) for o in outs}) == 1:
            for width, fmt in ((4, '!I'), (2, '!H'), (1, 'B')):
                for p in range(len(outs[0]) - width + 1):
                    if all(o[p:p + width] == struct.pack(fmt, v & ((1 << 8 * width) - 1)) for o, v in zip(outs, values)) and \
                            all(o[:p] == outs[0][:p] and o[p + width:] == outs[0][p + width:] for o in outs):
                        position = (p, width); break
                if position:
                    break
        if position is None:
            placed[arg[1]] = {'accepted': accepted, 'position': None}; continue
        p, width = position
        for k in range(width):
            cells[p + k] = ('w', offset + width - 1 - k)
        placed[arg[1]] = {'accepted': accepted, 'position': p, 'width': width}
    learned['segments'] = from_cells(cells, special)
    return placed


def apply_bits(out, source, bits):
    """Set the bits fed by single input bytes (rule 'eq1': the byte equals 1)."""
    if not bits or bits.get('result') != 'found':
        return out
    from localcamhub_app.cameras.hikvision import camera_native_devfam as native_devfam
    return native_devfam.apply_bits(out, source, bits['map'], bits['rule'])


def masked(data, volatile):
    """Request bytes with the volatile fields (client tick count) zeroed for comparison."""
    if data is None:
        return None
    out = bytearray(data)
    for start, length in volatile:
        out[start:start + length] = bytes(length)
    return bytes(out)


def volatile_fields(run, base, learned):
    """Request bytes that differ between two calls with the same input (the bench showed
    a big-endian client tick count in milliseconds): 4-byte tail-aligned groups, kept out
    of the comparison; the native side writes its own tick count there."""
    first, second = run(base), run(base)
    if first is None or second is None or len(first) != len(second):
        return
    groups = sorted({(i - 2) // 4 for i in range(len(first)) if first[i] != second[i] and i >= 2})
    if not groups:
        return
    volatile = [[2 + 4 * g, 4] for g in groups]
    cells, special = to_cells(learned['segments'], learned['out_size'])
    inside = set()
    for start, length in volatile:
        for j in range(start, start + length):
            inside.add(j); cells[j] = ('c', 0)
    unmapped = sum(1 for s in learned['segments'] if s[2] == 'x' for j in range(s[0], s[0] + s[1]) if j in inside)
    learned['segments'] = [tuple(x) for x in from_cells(cells, special)]
    learned['rules'] = [r for r in learned['rules'] if not inside & set(range(r[0], r[0] + r[1]))]
    learned['unmapped'] = max(0, learned['unmapped'] - unmapped)
    import ctypes
    learned['volatile'] = volatile
    learned['volatile_tick_check'] = {'sdk_word': int.from_bytes(second[volatile[0][0]:volatile[0][0] + 4], 'big'),
                                      'client_tick_after': ctypes.windll.kernel32.GetTickCount() if sys.platform == 'win32' else None}


BIT_PROBES = (0, 1, 2, 3, 0x80, 0x81, 0xFE, 0xFF)


def find_bits(run, learned, size, fixed, seed_text):
    """Input bytes packed into single request bits (a byte grid sent as a bit grid): from a
    random input whose free bytes are never 1, each free byte is set to 1 alone; when
    exactly one bit of a byte the learner saw as constant changes, that byte feeds that
    bit. The byte values that set it are then probed on one such byte."""
    reference = bytearray(random_input(size, 'bits:' + seed_text, fixed))
    for k in range(size):
        if k not in fixed and reference[k] == 1:
            reference[k] = 2
    before = run(bytes(reference))
    if before is None:
        return {'result': 'reference_rejected', 'map': []}
    cells, _special = to_cells(learned['segments'], learned['out_size'])
    found = []
    for k in range(size):
        if k in fixed:
            continue
        probe = bytearray(reference); probe[k] = 1
        after = run(bytes(probe))
        if after is None or len(after) != len(before):
            continue
        changed = [j for j in range(len(after)) if after[j] != before[j]]
        if len(changed) == 1 and cells[changed[0]][0] == 'c':
            flip = after[changed[0]] ^ before[changed[0]]
            if flip & (flip - 1) == 0 and after[changed[0]] & flip:
                found.append([changed[0], flip.bit_length() - 1, k])
    if not found:
        return {'result': 'none', 'map': []}
    position, bit, k = found[0]; setting = []
    for value in BIT_PROBES:
        probe = bytearray(reference); probe[k] = value
        after = run(bytes(probe))
        if after is not None and after[position] >> bit & 1:
            setting.append(value)
    rule = 'eq1' if setting == [1] else ('odd' if setting == [v for v in BIT_PROBES if v & 1] else
                                       ('nonzero' if setting == [v for v in BIT_PROBES if v] else 'unknown'))
    return {'result': 'found', 'map': found, 'rule': rule, 'set_by': setting}


def selector_value(union, data):
    return int.from_bytes(bytes(data[k] for k in union['selector']), 'little')


def set_selector(union, data, value):
    for index, k in enumerate(union['selector']):
        data[k] = (value >> 8 * index) & 255


def usable_case(union, value):
    case = (union.get('cases') or {}).get(str(value)) or {}
    return case if case.get('result') == 'learned' and not case.get('unmapped') else None


def learn_union(bench, run, learned, vsize, fixed, name, union, start, base, validated):
    """Union selected by input bytes (spec option 'union'): the default map holds for
    selector values outside ``values``; for each listed value the map is learned again with
    the selector fixed (a 'grid' case also keeps its grid bytes zero, the grid rule is then
    checked with the other request checks). Validated bytes are placed per case."""
    out = {'selector': list(union['selector']), 'values': list(union['values']), 'cases': {}}
    for value in union['values']:
        case_fixed = dict(fixed); grid = (union.get('grid') or {}).get(value)
        for index, k in enumerate(union['selector']):
            case_fixed[k] = (value >> 8 * index) & 255
        if grid:
            for k in range(grid[0], grid[0] + grid[1]):
                case_fixed[k] = 0
        case = learn_with_pointers(bench, run, vsize, case_fixed, 'union:%s:%d' % (name, value), [], start=start)
        entry = {key: case[key] for key in ('result', 'segments', 'rules', 'unmapped', 'out_size') if key in case}
        if case['result'] == 'learned' and validated:
            case_base = bytearray(base); set_selector(union, case_base, value)
            if grid:
                case_base[grid[0]:grid[0] + grid[1]] = bytes(grid[1])
            entry['byte_placement'] = place_validated(run, entry, bytes(case_base), validated)
        if grid:
            entry['grid'] = {'input': grid[0], 'length': grid[1], 'output': grid[2]}
        out['cases'][str(value)] = entry
    return out


def native_tail(learned, data):
    """What the native engine sends for a virtual input (None: refused, union case not learned)."""
    layout = learned; union = learned.get('union')
    if union:
        value = selector_value(union, data)
        if value in union['values']:
            layout = usable_case(union, value)
            if layout is None:
                return None
    out = apply(layout['segments'], data, learned['out_size'], layout['rules'], layout.get('strings', ()))
    if layout.get('grid'):
        from localcamhub_app.cameras.hikvision import camera_native_devfam as native_devfam
        out = native_devfam.apply_grid(out, data, layout['grid'])
    return apply_bits(out, data, learned.get('bits'))


def union_inputs(name, union, vsize, fixed):
    """Per learned case: three random inputs and an all-0xFF one with the selector set
    (grid bytes random, plus a 0/1 grid); listed values whose map was not learned get
    random inputs labelled 'refused' (the native side must refuse them)."""
    inputs = []
    for value in union['values']:
        case = usable_case(union, value); grid = (case or {}).get('grid') or (union.get('grid') or {}).get(value)
        if isinstance(grid, (list, tuple)):
            grid = {'input': grid[0], 'length': grid[1]}
        free = set(range(grid['input'], grid['input'] + grid['length'])) if grid else set()
        case_fixed = {k: b for k, b in fixed.items() if k not in free}
        for seed in SEEDS:
            data = bytearray(random_input(vsize, 'unioncheck:%s:%d:%d' % (name, value, seed), case_fixed)); set_selector(union, data, value)
            inputs.append(('%s%d_%d' % ('case' if case else 'refused', value, seed), bytes(data)))
        if case:
            data = bytearray(ones_input(vsize, case_fixed)); set_selector(union, data, value); inputs.append(('case%d_ones' % value, bytes(data)))
            if grid:
                data = bytearray(random_input(vsize, 'gridbin:%s' % name, case_fixed)); set_selector(union, data, value)
                for k in free:
                    data[k] &= 1
                inputs.append(('case%d_grid_binary' % value, bytes(data)))
    return inputs


def check_inputs(name, row, fixed=None):
    """The labelled request check inputs of a capture row (also rebuilt by the tests)."""
    args = SPECS[name][2]; _, vsize = virtual_layout(args); learned = row['request']
    fixed = fixed_for(name, row, for_checks=True) if fixed is None else fixed
    inputs = [('random%d' % seed, random_input(vsize, 'reqcheck:%s:%d' % (name, seed), fixed)) for seed in SEEDS] if vsize else []
    inputs.append(('ones', ones_input(vsize, fixed)))
    if learned.get('ints_fixed'):
        for index, arg in enumerate(args):
            if arg[0] == 'int' and arg[4]:
                inputs.append(('alt_%s' % arg[1], base_virtual(args, alt=index)))
    if row.get('validated') and learned.get('byte_placement'):
        base = base_virtual(args)
        for seed in SEEDS:  # placed validated bytes at other accepted values, the rest random
            data = bytearray(random_input(vsize, 'valcheck:%s:%d' % (name, seed), fixed))
            pick = random.Random('valpick:%d' % seed)
            for k, placed in sorted(learned['byte_placement'].items(), key=lambda kv: int(kv[0])):
                data[int(k)] = pick.choice(placed['values'])
            inputs.append(('validated%d' % seed, bytes(data)))
    union = learned.get('union')
    if learned.get('bits') is not None or union:
        for seed in SEEDS:  # free bytes 0 or 1: catches byte -> bit packing
            data = bytearray(random_input(vsize, 'bincheck:%s:%d' % (name, seed), fixed))
            for k in range(vsize):
                if k not in fixed:
                    data[k] &= 1
            inputs.append(('binary%d' % seed, bytes(data)))
    if union:
        # Default-map inputs whose selector fell on a listed value are moved outside the
        # union (0xA5 per selector byte); the listed values get their own inputs below.
        moved = []
        for label, data in inputs:
            data = bytearray(data)
            if selector_value(union, data) in union['values']:
                set_selector(union, data, int.from_bytes(b'\xa5' * len(union['selector']), 'little'))
            moved.append((label, bytes(data)))
        inputs = moved + union_inputs(name, union, vsize, fixed)
    return inputs


def checks(run, learned, inputs):
    rows = []; volatile = learned.get('volatile', ())
    for label, data in inputs:
        actual = masked(run(data), volatile)
        if label.startswith('refused'):
            # A listed union value whose map was not learned: the SDK sends something the
            # native side does not reproduce, so it refuses (NotMeasured) instead.
            rows.append({'input': label, 'SDK_accepted': actual is not None, 'native_refuses': native_tail(learned, data) is None,
                         'sdk_sha256': digest(actual) if actual is not None else None})
            continue
        tail = native_tail(learned, data)
        native = masked(tail, volatile) if tail is not None else None
        rows.append({'input': label, 'SDK_accepted': actual is not None, 'native_equal': actual == native,
                     'sdk_sha256': digest(actual) if actual is not None else None})
    return rows


def sample(run, data, limit=4096):
    actual = run(data)
    if actual is None:
        return None
    return actual.hex() if len(actual) <= limit else {'sha256': digest(actual), 'size': len(actual)}


# ------------------------------------------------------------------ survey
def survey(bench, name):
    global NUL_FREE, SETTLE, KEEP
    family, kind, args = SPECS[name][:3]
    NUL_FREE = bool((SPECS[name][3] if len(SPECS[name]) > 3 else {}).get('nul_free'))
    SETTLE = (SPECS[name][3] if len(SPECS[name]) > 3 else {}).get('settle', 0)
    KEEP = frozenset((SPECS[name][3] if len(SPECS[name]) > 3 else {}).get('keep_commands', ()))
    row = {'name': name, 'family': family, 'kind': kind, 'args': [list(a[:3]) if a[0] != 'in' else ['in', a[1], a[2]] for a in args]}
    _, vsize = virtual_layout(args)
    base = base_virtual(args)
    result, error, packets, _ = bench.call(name, args, base, None)
    if result is None:
        row['result'] = 'access_violation_on_zero_input'; row['violations'] = [v['message'] for v in bench.violations]; return row
    row['base'] = {'SDK_return': result, 'SDK_error': error, 'requests': [fields(p) for p in packets]}
    if len(packets) != 1:
        row['result'] = 'no_single_request' if packets else 'no_request'; return row
    first = fields(packets[0]); row['wire'], row['wire_family'] = first['command'], first['family']

    def run_request(virtual):
        result_, _e, sent, _o = bench.call(name, args, virtual, None)
        run_request.last = bench.last if result_ is not None else 'access_violation'
        if result_ is None or len(sent) != 1 or struct.unpack_from('!I', sent[0], 12)[0] != row['wire']:
            return None
        return sent[0][30:32] + sent[0][32:]
    fixed = fixed_map(args); ints_fixed = False; pointers = []
    struct_start = 4 * sum(1 for a in args if a[0] == 'int' and a[4])
    if not vsize:
        learned = {'result': 'learned', 'segments': [], 'rules': [], 'unmapped': 0, 'out_size': len(run_request(b'') or b'')}
    else:
        # Spec option 'seed': another random pattern when a random byte happened to equal
        # both index patterns (the learner then sees a constant).
        seed_name = (SPECS[name][3] if len(SPECS[name]) > 3 else {}).get('seed', name)
        if (SPECS[name][3] if len(SPECS[name]) > 3 else {}).get('validated'):
            row['validated'] = find_validated(run_request, base, fixed, struct_start, vsize)
            for k in row['validated']['bytes']:
                fixed[k] = base[k]
        learned = learn_with_pointers(bench, run_request, vsize, fixed, 'req:' + seed_name, pointers, start=struct_start)
        if learned['result'] != 'learned' and any(a[0] == 'int' and a[4] for a in args):
            ints_fixed = True; fixed.update(fixed_map(args, ints_fixed=True))
            learned = learn_with_pointers(bench, run_request, vsize, fixed, 'req:' + seed_name, pointers, start=struct_start)
    row['pointer_fields'] = pointers
    if learned['result'] == 'learned' and ints_fixed:
        learned['int_placement'] = place_ints(bench, name, args, learned, run_request)
    if learned['result'] == 'learned' and NUL_FREE:
        learned['strings'], learned['string_probe_odd'] = find_strings(run_request, learned, vsize, fixed, name)
    if learned['result'] == 'learned' and row.get('validated'):
        learned['byte_placement'] = place_validated(run_request, learned, base, row['validated'])
    if learned['result'] == 'learned' and (SPECS[name][3] if len(SPECS[name]) > 3 else {}).get('union'):
        learned['union'] = learn_union(bench, run_request, learned, vsize, fixed, name, SPECS[name][3]['union'], struct_start, base,
                                       row.get('validated'))
    if learned['result'] == 'learned':
        volatile_fields(run_request, base, learned)
    if learned['result'] == 'learned' and (SPECS[name][3] if len(SPECS[name]) > 3 else {}).get('bits'):
        learned['bits'] = find_bits(run_request, learned, vsize, fixed, name)
    row['request'] = dict(learned, ints_fixed=ints_fixed)
    if learned['result'] == 'learned':
        inputs = check_inputs(name, row, fixed)
        row['request']['checks'] = checks(run_request, learned, inputs)
        volatile = learned.get('volatile', ())  # samples are stored with the volatile fields zeroed
        row['request']['samples'] = [{'input': label, 'virtual_hex': data.hex(), 'sdk_hex': sample(lambda d: masked(run_request(d), volatile), data)}
                                     for label, data in inputs[:2]]
        row['request']['verified'] = learned['unmapped'] == 0 and all(c.get('native_equal', c.get('native_refuses')) for c in row['request']['checks'])
    # replies
    row['replies'] = {}
    for label, reply in (('ack', ACK), ('status13', oracle.frame(1, 13)), ('status0', oracle.frame(1, 0)), ('closed', None)):
        if label == 'closed':
            continue
        r, e, _sent, _o = bench.call(name, args, base, reply)
        row['replies'][label] = {'SDK_return': r, 'SDK_error': e if r is not None and r <= 0 else 0}
    if kind in ('get', 'call'):
        row['reply'] = survey_reply(bench, name, args, base)
    opts = SPECS[name][3] if len(SPECS[name]) > 3 else {}
    if kind == 'open' and opts.get('next'):
        row['find'] = survey_find(bench, name, args, base, opts['next'], sizes=opts.get('entry_sizes'), headers=opts.get('entry_headers', ('u32', 'none')))
    row['result'] = classify(row)
    return row


def survey_reply(bench, name, args, base):
    def probe(body):
        r, e, _sent, outs = bench.call(name, args, base, oracle.frame(1, 1, body))
        return (-9, -1, outs) if r is None else (r, e, outs)

    def body(size, seed=0):
        return random.Random('body:%s:%d:%d' % (name, size, seed)).randbytes(size)
    r, e, _ = probe(body(MAX_REPLY))
    info = {'error_at_max': e if r <= 0 else 0}
    if r > 0 or e != 43:
        info['result'] = 'no_size_boundary'; return info
    # Largest length the SDK does not call too long (error 43): the structure size.
    low, high = 0, MAX_REPLY
    while low < high:
        middle = (low + high) // 2
        r, e, _ = probe(body(middle))
        if r <= 0 and e == 43:
            high = middle
        else:
            low = middle + 1
    low -= 1
    if low < 0:
        info['result'] = 'always_too_long'; return info
    for header in ('none', 'u32', 'u16'):
        data = bytearray(body(low))
        if header == 'u32':
            data[:4] = struct.pack('!I', low)
        elif header == 'u16':
            data[:4] = struct.pack('!H', low) + b'\0\0'
        r, e, _ = probe(bytes(data))
        if r > 0:
            break
    else:
        info.update(result='boundary_not_accepted', wire_size=low, error_at_boundary=e); return info
    keep = {0: struct.pack('!I', low)} if header == 'u32' else ({0: struct.pack('!H', low) + b'\0\0'} if header == 'u16' else {})
    fixed = {k + i: b for k, v in keep.items() for i, b in enumerate(v)}
    info.update(wire_size=low, header=header)
    # output size: bytes written with two different sentinels
    written = set()
    for sentinel in SENTINELS:
        _r, _e, _s, outs = bench.call(name, args, base, oracle.frame(1, 1, random_input(low, 'sent:' + name, fixed)), sentinel=sentinel)
        written |= {i for i, b in enumerate(outs[0]) if b != sentinel}
    if not written:
        info.update(result='nothing_written'); return info
    out_size = max(written) + 1
    info['out_size'] = out_size
    info['untouched'] = [i for i in range(out_size) if i not in written]

    def run_view(data):
        r, _e, _s, outs = bench.call(name, args, base, oracle.frame(1, 1, data))
        return outs[0][:out_size] if r is not None and r > 0 else None
    learned = learn(run_view, low, fixed, 'view:' + name)
    info['view'] = learned
    if learned['result'] == 'learned':
        inputs = [('random%d' % seed, random_input(low, 'viewcheck:%s:%d' % (name, seed), fixed)) for seed in SEEDS]
        inputs.append(('ones', ones_input(low, fixed)))
        learned['checks'] = checks(run_view, learned, inputs)
        learned['samples'] = [{'input': label, 'body_hex': data.hex(), 'sdk_hex': sample(run_view, data)} for label, data in inputs[:2]]
        learned['verified'] = learned['unmapped'] == 0 and all(c['native_equal'] for c in learned['checks'])
        r, e, _ = probe(b'')
        info['empty_body'] = {'SDK_return': r, 'SDK_error': e if r <= 0 else 0}
        if r > 0:
            # What the SDK leaves in the output structure for an empty positive reply.
            written = []
            for sentinel in SENTINELS:
                _r, _e, _s, outs = bench.call(name, args, base, oracle.frame(1, 1, b''), sentinel=sentinel)
                written.append(outs[0][:out_size])
            info['empty_body']['output_untouched'] = all(w == bytes([s]) * out_size for w, s in zip(written, SENTINELS))
            info['empty_body']['output_hex'] = written[0].hex() if not info['empty_body']['output_untouched'] else None
        if low > 1:
            r, e, _ = probe(random_input(low - 1, 'under:' + name, fixed))
            info['one_byte_less'] = {'SDK_return': r, 'SDK_error': e if r <= 0 else 0}
        r, e, _ = probe(random_input(low + 1, 'over:' + name, fixed))
        info['one_byte_more'] = {'SDK_return': r, 'SDK_error': e if r <= 0 else 0}
    info['result'] = 'learned' if learned['result'] == 'learned' else learned['result']
    return info


def find_chunks(entries, count=None):
    payload = struct.pack('!I', len(entries) if count is None else count) + b''.join(entries)
    return [ACK, oracle.block(25), oracle.block(27, payload), oracle.block(26)]


def entry_bytes(size, seed, header):
    data = bytearray(random.Random('entry:%d:%d' % (size, seed)).randbytes(size))
    if header == 'u32' and size >= 4:
        data[:4] = struct.pack('!I', size)
    return bytes(data)


def survey_find(bench, name, args, base, next_name, cap=8192, sizes=None, headers=('u32', 'none')):
    """Result entries of an open search: blocks 25 / 27 (BE32 count + entries) / 26."""
    info = {'next': next_name}

    def run_find(chunks, sentinel=0):
        bench.find_next = (next_name, cap, sentinel); bench.found = []
        try:
            r, e, _s, _o = bench.call(name, args, base, chunks)
        finally:
            bench.find_next = None
        return r, e, list(bench.found)
    for label, chunks in (('ack_only', [ACK]), ('no_entries', [ACK, oracle.block(25), oracle.block(26)]),
                          ('zero_count', find_chunks([]))):
        r, e, found = run_find(chunks)
        info[label] = {'open': r, 'states': [s for s, _ in found]}
    size = header = None
    for header_kind in headers:
        for candidate in (sizes or range(4, 4097, 4)):
            r, e, found = run_find(find_chunks([entry_bytes(candidate, 1, header_kind), entry_bytes(candidate, 2, header_kind)]))
            if [s for s, _ in found][:1] == [1000]:
                size, header = candidate, header_kind; info['states_two_entries'] = [s for s, _ in found]; break
        if size:
            break
    if not size:
        info['result'] = 'entry_size_not_found'; return info
    info.update(entry_size=size, header=header)
    fixed = {k: b for k, b in enumerate(struct.pack('!I', size))} if header == 'u32' else {}
    written = set()
    for sentinel in SENTINELS:
        _r, _e, found = run_find(find_chunks([random_input(size, 'sent:' + name, fixed)]), sentinel)
        if found and found[0][0] == 1000:
            written |= {i for i, b in enumerate(found[0][1]) if b != sentinel}
    if not written:
        info['result'] = 'nothing_written'; return info
    out_size = max(written) + 1
    info.update(out_size=out_size, untouched=[i for i in range(out_size) if i not in written])

    def run_entry(data):
        _r, _e, found = run_find(find_chunks([data]))
        return found[0][1][:out_size] if found and found[0][0] == 1000 else None
    learned = learn(run_entry, size, fixed, 'entry:' + name)
    info['view'] = learned
    if learned['result'] == 'learned':
        inputs = [('random%d' % seed, random_input(size, 'entrycheck:%s:%d' % (name, seed), fixed)) for seed in SEEDS]
        inputs.append(('ones', ones_input(size, fixed)))
        learned['checks'] = checks(run_entry, learned, inputs)
        learned['samples'] = [{'input': label, 'body_hex': data.hex(), 'sdk_hex': sample(run_entry, data)} for label, data in inputs[:2]]
        learned['verified'] = learned['unmapped'] == 0 and all(c['native_equal'] for c in learned['checks'])
    info['result'] = 'learned' if learned['result'] == 'learned' else learned['result']
    return info


def classify(row):
    request = row.get('request') or {}
    if not request.get('verified'):
        return 'request_not_verified'
    if row['kind'] == 'open':
        # The open request (and its handle on a positive ACK) is what the function itself
        # does; result entries are generated only when their map is verified as well.
        return 'verified'
    if row['kind'] in ('get', 'call'):
        view = (row.get('reply') or {}).get('view') or {}
        return 'verified' if view.get('verified') else 'reply_not_verified'
    return 'verified'


# ------------------------------------------------------------------ driver
def one(args):
    try:
        with oracle.bench(args) as (sdk, device, uid_value):
            sdk.fn('NET_DVR_SetRecvTimeOut', [oracle.U32], oracle.I32)(800)
            device.take()
            result = {'row': survey(Bench(sdk, device, uid_value), args.item), 'DLL_sha256': sdk.dll_sha256}
    except oracle.LoginUnavailable as error:
        result = {'login_unavailable': str(error)}
    sys.stdout.write('\nRESULT ' + json.dumps(result) + '\n')
    return 0


def _child(args, item):
    command = [sys.executable, str(Path(__file__).resolve()), 'one', '--sdk-dir', args.sdk_dir, '--item', item]
    try:
        done = subprocess.run(command, capture_output=True, text=True, timeout=1800)
    except subprocess.TimeoutExpired:
        return {'row': {'result': 'sdk_timeout'}}
    marker = [line for line in done.stdout.splitlines() if line.startswith('RESULT ')]
    if marker:
        # A complete result counts even when the SDK process fails while cleaning up
        # (handles of searches without a known close function stay open).
        result = json.loads(marker[-1][7:])
        if done.returncode != 0 and 'row' in result:
            result['row']['exit_code_after_result'] = done.returncode
        return result
    if done.returncode != 0 or not marker:
        return {'row': {'result': 'sdk_crashed', 'exit_code': done.returncode, 'stderr_tail': done.stderr.strip().splitlines()[-1:] }}
    return json.loads(marker[-1][7:])


def write_text_atomic(path, text):
    """Replace ``path`` only with complete content (temporary file + rename, LF line ends)."""
    import os
    path = Path(path); temporary = path.with_name(path.name + '.partial')
    with open(temporary, 'w', encoding='utf-8', newline='\n') as handle:
        handle.write(text)
    os.replace(temporary, path)


def capture(args):
    rows, dll = {}, None
    only = set(args.only.split(',')) if args.only else None
    path = Path(args.out)
    if only and path.is_file():
        previous = json.loads(path.read_text(encoding='utf-8'))
        rows, dll = previous['functions'], previous['DLL_sha256']
    from concurrent.futures import ThreadPoolExecutor
    names = [name for name in sorted(SPECS) if not only or name in only]
    # Independent child processes, each with its own SDK instance and loopback port.
    with ThreadPoolExecutor(max_workers=args.workers) as pool:
        for name, result in zip(names, pool.map(lambda item: _child(args, item), names)):
            if 'login_unavailable' in result:
                print('NOT CAPTURED:', result['login_unavailable']); return 2
            dll = result.get('DLL_sha256', dll)
            rows[name] = dict(result['row'], name=name, family=SPECS[name][0], kind=SPECS[name][1])
            print('%-36s %s' % (name, rows[name]['result']), flush=True)
    data = {'loopback_peer_only': True, 'synthetic_only': True, 'no_camera_contacted': True, 'DLL_sha256': dll,
            'captured': time.strftime('%Y-%m-%d'),
            'compared_fields': 'tail, size, command word, family word, header bytes 30:32 (not bytes 24:30 nor the auth word)',
            'functions': {name: rows[name] for name in sorted(rows) if name in SPECS}}
    write_text_atomic(path, json.dumps(data, indent=1) + '\n')
    print('Written', path.name)
    return 0


COVERAGE = ROOT / 'docs' / 'coverage' / 'devfam_functions.json'
MODULES = {'vca_analytics': 'camera_native_devfam_vca', 'face_db': 'camera_native_devfam_face', 'other_device': 'camera_native_devfam_misc'}
# Functions of other families captured with the same engine (listed in the coverage file too).
EXTRA_MODULES = {'playback': 'camera_native_devfam (layouts) + camera_native_playback_rest', 'preview': 'camera_native_devfam (layouts)'}
EXTRA_NAMES = ('NET_DVR_Backup', 'NET_DVR_BackupByName', 'NET_DVR_BackupByTime', 'NET_DVR_BackupPicture', 'NET_DVR_GetBackupProgress',
               'NET_DVR_StopBackup', 'NET_DVR_SmartSearch_V40', 'NET_DVR_PlaybackRequest', 'NET_DVR_PreviewRequest')
NO_DEVICE = 'No device of this family exists to verify it physically.'
REST = ' (tools/rest_functions_sdk_capture.py section resolve_server, test_rest_functions_sdk_fixtures.json, loopback bench, synthetic data, 2026-11-27)'
# Functions covered through the capture of the search that opens their handle.
HELPERS = {
    'NET_DVR_FindNextDataBase': ('NET_DVR_FindDataBase', 'next'), 'NET_DVR_FindDataBaseClose': ('NET_DVR_FindDataBase', 'close'),
    'NET_DVR_FindNextSnapPic': ('NET_DVR_FindSnapPicture', 'next'), 'NET_DVR_FindSnapPicClose': ('NET_DVR_FindSnapPicture', 'close'),
    'NET_DVR_FindNextBlockList': ('NET_DVR_FindBlockList', 'next'), 'NET_DVR_FindBlockListClose': ('NET_DVR_FindBlockList', 'close'),
    'NET_DVR_SearchNextInfo': ('NET_DVR_SmartSearch_V40', 'next'),
    'NET_DVR_FindNextSmartPicture': ('NET_DVR_SmartSearchPicture', 'next'), 'NET_DVR_CloseSmartSearchPicture': ('NET_DVR_SmartSearchPicture', 'close'),
}
# Names whose capture rows are keyed "name:variant" (one per dwBackupType / request form).
VARIANTS = {'NET_DVR_Backup': ['NET_DVR_Backup:%d' % k for k in range(1, 6)], 'NET_DVR_PlaybackRequest': ['NET_DVR_PlaybackRequest:1', 'NET_DVR_PlaybackRequest:2']}
# Exact blockers of the functions that were not (or not fully) captured, from the bench runs.
ISAPI = ' ISAPI login mode (tools/isapi_login_bench.py of the maintenance branch, loopback HTTP fake, 2026-11-30): '
# Functions closed through OTHER_COVERED (resolve server, T1, picture upload, round 5) are not
# listed here: their remaining limits are in OTHER_BLOCKERS.
BLOCKERS = {
    'NET_DVR_SearchNextInfo': 'On handles of InquireFaceDBRecord, SearchFaceDB, InquireSnapDBRecord and SearchSnapDB it returned error 12; its results belong to the smart searches (SmartSearch_V40 entries, see there).',
    'NET_DVR_AlgoDebugStart': 'The SDK sends 0x30602 + BE32 channel (also with a callback and a user pointer as third and fourth arguments); a positive ACK gives error 41 (resource allocation) and any reply body (4..128 bytes) 43, after which it resets the connection: the reply that opens the algorithm-debug stream was not found (bench 2026-11-28). Round 11 (2026-11-30): reply status words map like other commands (0 -> 9, 2 -> 2, 3 -> 1, 5 -> 13, 13 -> 23, 23 -> 49, 47 -> 63, 1000 / 1001 passed through); after a positive ACK the 41 stays for every header word, a returned word of 1..1024, blocks 1001 / 1000 or raw bytes after the ACK, a structure (zero, 0x01, callback or buffer pointers) in place of the callback, and with each bit of the second login reply set alone (byte 73 = 0x80 changed the error to 0 once, not reproduced); bodies with their own BE32 size at the head (4..1024 bytes) give 43. Round 12 (2026-11-30): 600 random replies after the request (bodies with or without a size word, header words, a second frame, raw bytes or blocks) and 2800 random multi-byte login patches gave only 41 / 43 (a few error-0 rows were not reproducible). Round 14 (2026-12-01): under the login variants of tools/fn_getset_capture.py (synthetic, PatternLogin mul / complement, complement with byte 78 = 0x31, mul with byte 78 or 86 = 0x80, zero body) and every single bit flipped over the mul and complement bodies (bytes 4..251) it stayed at 41 after the ACK. The error 0 seen with byte 73 bit 7 appears only right after a refused login (byte 73 bit 6 -> 154) in the same process: a state artifact (with that bit alone it is 41). Round 17 (2026-12-01): the 41 does not depend on the channel (0..69, 96, 128, 255, 256, 512, 0xFFFF, 0x10000, 0x7FFFFFFF, -1: the request carries it as BE32 verbatim) nor on the login channel count / first channel (login reply bytes 53 / 54, which land in byChanNum / byStartChan), nor on the device type: byDVRType 0..255 (reply byte 52) and wDevType 0..65535 (reply bytes 66 / 67, mapped black-box onto NET_DVR_DEVICEINFO_V40 bytes 51 / 62..63), one fresh login each, all 41 after the ACK. In one session repeated calls alternate 41 and a -1 with error 0 (no reply -> 10, status 0 -> 9 every time): the error 0 is the SDK leaving the error unset, not a success. Exhausted on the bench.',
    'NET_DVR_AlgoDebugSend': 'Needs a handle from AlgoDebugStart (not opened on the bench).',
    'NET_DVR_AlgoDebugStop': 'Needs a handle from AlgoDebugStart (not opened on the bench).',
    'NET_DVR_CloseSmartSearchPicture': 'Closes a SmartSearchPicture handle; covered only when that search is verified.',
    'NET_DVR_CreateEzvizUser': 'With the server address 127.0.0.1 at offset 0 of the login structure and the port at 130 or 132 the SDK returned -1 '
                               'with error 5002 / 7 without connecting: the accepted NET_DVR_EZVIZ_USER_LOGIN_INFO layout was not found (bench 2026-11-27). Round 14 (2026-12-01, tools/loopback_netguard.py with names answered as 127.0.0.1): the port is the WORD at 130 (scan of every even offset 16..598); the SDK connects there and returns -1 / 5002 at once without sending anything, with a TLS or a plain listener, with the server speaking first (an ACK frame, an HTTP 200) and with 300 random fillings of the text fields after 132: the field check behind 5002 was not found.',
    'NET_DVR_CreateOpenEzvizUser': 'Bench 2026-11-27: the SDK connects with TLS to the server at offset 0 / port at 132 (a self-signed loopback '
                                   'certificate is accepted) and POSTs to the URL at offset 136 a form with cmd=18691 and transferXml whose '
                                   'Content is the base64 of a 36-byte port-8000 request (command 0x610000, client IPv4 and MAC): the login is '
                                   'tunnelled. The tunnel reply format was not found (no reply -> error 73, an HTTP 200 JSON body -> error 11).' + ' Round 9 (2026-11-30), HTTP 200 replies to that POST: an XML <Response><ProtocolType>HCNetSDK</ProtocolType><Content>base64 ACK</Content></Response>, JSON with code / result.code / meta.code 200 and the XML in data.transferXml, status 200, or a lone top-level resultCode ("200", 200, "0", "401") -> error 11; a top-level resultCode together with any other key (resultDes, transferXml as XML text, base64 or object, content) made the SDK crash (access violation): it reads resultCode but the accepted reply shape was not found. Round 12 (2026-11-30): 800 random JSON replies (resultCode "200" / "0" / 200 / 0 / "10000" with 1..3 keys of a 32-name vocabulary, string / number / object / list values, each in its own process with the network guard) gave only error 11 or a crash (0xC0000409, stack buffer overrun) depending on the other keys: no accepted reply was found.',
    'NET_DVR_DeleteEzvizUser': 'Releases an EZVIZ cloud login (see CreateEzvizUser).',
    'NET_DVR_DeleteOpenEzvizUser': 'Releases an EZVIZ open-platform login (see CreateOpenEzvizUser).',
    'NET_DVR_GetBMPByTime': 'The SDK refused locally with error 23 (nothing sent) on the bench login; the byte 0xFF placed at each of the 252 bytes of the second login reply body, one at a time, left it at 23 (byte 73 made the login itself fail with 154): no login capability enabling it was found (bench 2026-11-28). Round 11 (2026-11-30): every bit of login reply bytes 4..251 set alone (byte = 1 << bit, as tools/server_login_gates_capture.py does) left it at 23. Round 12 (2026-11-30): 800000 random argument shapes (2..7 arguments: valid NET_DVR_TIME values, small integers, file names, buffers) all returned -1 / 23 with nothing sent, and 2800 random multi-byte login reply patches left it at 23: no input or login value enabling it was found. Round 14 (2026-12-01): 23 under the login variants of tools/fn_getset_capture.py (synthetic, PatternLogin mul / complement, complement with byte 78 = 0x31, mul with byte 78 or 86 = 0x80, zero body) and every single bit flipped over the mul and complement bodies (bytes 4..251); and with a structure whose DWORD at 0 is 4..4096 (step 4, zero or followed by a valid start / end time) in 8 argument shapes, some with a 76-byte condition and its length: always -1 / 23 with nothing sent. Round 17 (2026-12-01): no other route serves it: -1 / 23 with nothing sent while a PlayBackByTime_V40 handle is open, after its PLAYSTART, with that handle as first argument, during a RealPlaySpecial session on the loopback RTSP fake (with the PsMux data stream flowing) and with that handle as first argument; and under every device type: byDVRType 0..255 (login reply byte 52) and wDevType 0..65535 (reply bytes 66 / 67), one fresh login each (the playback-related capability bits were already covered by the single-bit rounds 11 and 14 over bytes 4..251). Exhausted on the bench: a local refusal not tied to any login value, argument or open stream found.',
    'NET_DVR_GetPicture_V30': 'Request measured (0x111149 + the device file name, no NUL); a positive ACK gives error 43, the picture reply shape is not mapped.',
    'NET_DVR_SetRegisterCallBack': ('Round 13 (2026-11-30): called once per accepted StartServer registration with the registration ID, two structure pointers and the user pointer (compared: when it is called, the ID, the user pointer). The first structure copies message bytes 199..230 and 247..298 (compared) but bytes 32..47 are message bytes 231..246 transformed as one 16-byte block - every input byte changes all 16, an all-zero block gives 88f2db1c...; neither MD5 / SHA nor AES with an obvious key - so the structure is not reproduced and the function stays not done.'),
}


def _hexes(value):
    return '%#x' % value


def coverage_module(name):
    family = SPECS[name][0]
    return MODULES.get(family) or EXTRA_MODULES[family]


def coverage_row(name, row):
    family = SPECS[name][0]; module = coverage_module(name)
    entry = {'name': name, 'kind': 'function'}
    if row['result'] == 'verified':
        request = row['request']; parts = ['request (wire %s, %d-byte tail) compared byte for byte on %d synthetic inputs'
                                           % (_hexes(row['wire']), request['out_size'] - 2, len(request['checks']))]
        if row.get('reply'):
            reply = row['reply']
            parts.append('reply (%d-byte body -> %d-byte structure, error 6 shorter / 43 longer) decoded like the SDK'
                         % (reply['wire_size'], reply['out_size']))
        find = row.get('find') or {}
        if (find.get('view') or {}).get('verified'):
            parts.append('result entries (blocks 25/27/26, %d-byte entries -> %d-byte structure) decoded like %s'
                         % (find['entry_size'], find['out_size'], find['next']))
        elif row['kind'] == 'open' and (SPECS[name][3] if len(SPECS[name]) > 3 else {}).get('next'):
            parts.append('handle returned on a positive ACK; result entries not mapped (see the next-result function)')
        elif row['kind'] == 'open':
            parts.append('handle returned on a positive ACK (the SDK keeps the connection open)')
        if row.get('pointer_fields'):
            parts.append('%d pointer/length fields must stay zero (picture payloads not serialized)' % len(row['pointer_fields']))
        union = request.get('union')
        if union:
            learned_cases = [v for v in union['values'] if usable_case(union, v)]
            refused = [v for v in union['values'] if not usable_case(union, v)]
            grid = [v for v in learned_cases if usable_case(union, v).get('grid')]
            parts.append('union selected by input byte(s) %s: values %s learned and compared%s%s; other values leave the union zero'
                         % (', '.join(map(str, union['selector'])), ', '.join(map(str, learned_cases)) or 'none',
                            ' (value %s: %d-byte byte grid sent as %d bytes, OR of byte << bit, compared on random and 0/1 grids)'
                            % (grid[0], usable_case(union, grid[0])['grid']['length'], usable_case(union, grid[0])['grid']['length'] // 8)
                            if grid else '',
                            '; values %s refused natively (NotMeasured): %s request bytes not explained by byte copies'
                            % (', '.join(map(str, refused)), '/'.join(str(union['cases'][str(v)].get('unmapped')) for v in refused))
                            if refused else ''))
        entry.update(status='sdk_compared', module=module,
                     evidence='; '.join(parts) + ' (test_devfam_sdk_fixtures.json, 2026-11-27, loopback bench, synthetic data). '
                     + (NO_DEVICE if family in MODULES else 'No device verified it physically.'))
        union = request.get('union')
        refused = [v for v in (union or {}).get('values', ()) if not usable_case(union, v)]
        if refused:
            entry['blocker'] = ('Union values %s are refused natively before any send: their request bytes are byte copies on a '
                                'zeroed union, but some depend on other fields (not explained by byte copies on random inputs).'
                                % ', '.join(map(str, refused)))
        return entry
    reason = {
        'request_not_verified': 'request map not verified',
        'reply_not_verified': 'request compared, reply not mapped',
        'results_not_verified': 'open request compared, result entries not mapped',
        'sdk_crashed': 'the SDK process ended during the capture',
    }.get(row['result'], row['result'])
    detail = ''
    request = row.get('request') or {}
    if request.get('result') == 'learned' and request.get('unmapped'):
        detail = '%d request bytes are not a byte copy of the input (field conversions)' % request['unmapped']
    elif request.get('result') == 'pattern_rejected':
        detail = 'synthetic inputs refused (%s)' % (request.get('rejected_with') or request.get('violations'))
    reply = row.get('reply') or {}
    if reply.get('result') == 'no_size_boundary':
        detail = 'reply has no single accepted length (error %s at 60000 bytes): variable payload' % reply.get('error_at_max')
    elif reply.get('view', {}).get('unmapped'):
        detail = '%d output bytes are not a byte copy of the reply (field conversions)' % reply['view']['unmapped']
    find = row.get('find') or {}
    if find.get('result') and find.get('result') != 'learned':
        detail = 'result entries: %s' % find['result']
    entry.update(status='not_done', module=module, evidence='Bench capture: %s.' % reason,
                 blocker=BLOCKERS.get(name) or ('%s%s.' % (reason[0].upper() + reason[1:], (': ' + detail) if detail else '')))
    return entry


OTHER_COVERED = {
    'NET_DVR_GetDVRIPByResolveSvr': ('camera_native_resolve.get_dvr_ip_by_resolve_server',
                                     'Request (LE32 size, 8 zero bytes, command 1, LE32 name length + name cut to 32 bytes, LE32 serial length + '
                                     'serial, 4 zero bytes) compared byte for byte for 7 name/serial shapes; the same request as the _EX form; the '
                                     'binary reply decoded like the SDK: status byte 12 = 1 (every other of 0..255 -> error 9), IPv4 at 17..20 as '
                                     'dotted text, missing bytes as zero; size word big endian or too large -> 9.' + REST),
    'NET_DVR_GetDVRIPByResolveSvr_EX': ('camera_native_resolve.get_dvr_ip_by_resolve_server',
                                        'As GetDVRIPByResolveSvr plus the LE16 port at reply offset 21..22 written to *dwPort (reply lengths 0..40 '
                                        'compared).' + REST),
    'NET_DVR_GetDVRNAMEByResolveSvr': ('camera_native_resolve.get_dvr_name_by_resolve_server',
                                       'Request (command 2, LE32 4 + IPv4; 0.0.0.0 for text that is not an address) compared for 5 addresses; '
                                       'reply: status 3 (every other -> error 29), name from offset 17 to its NUL or the end, at most 32 bytes '
                                       '(lengths 0..40, 48, 64 compared).' + REST),
}
T1_SRC = ' (tools/rest_functions_sdk_capture.py section t1_test, test_rest_functions_sdk_fixtures.json, loopback bench, synthetic data, 2026-11-27)'
OTHER_COVERED.update({
    'NET_DVR_StartT1Test': ('camera_native_t1.T1Test',
                            'Request 0x118000 with no tail compared; status 1 (empty or with a body) opens the session and the connection stays '
                            'open; status 0 / 2 / 13 / closed -> 9 / 2 / 23 / 9; unknown user 47. Native T1Test behind _allow_control.' + T1_SRC),
    'NET_DVR_GetT1TestStatus': ('camera_native_t1.T1Test.status',
                                '2 while running; 3 after a BE32 size word below 5 (0..4) or a closed connection; frames with a size word of 5 or '
                                'more (16-byte headers, blocks, 8-byte size/value pairs) are consumed and leave it at 2; error 12 after stop or on '
                                'an unknown handle (17 scenarios compared on a socket pair).' + T1_SRC),
    'NET_DVR_SendT1TestData': ('camera_native_t1.T1Test.send',
                               'TRUE for a 16-byte buffer and NOTHING sent on any connection; length 0 -> 17; error 12 after stop; the native '
                               'send returns the same and sends nothing.' + T1_SRC),
    'NET_DVR_StopTT1Test': ('camera_native_t1.T1Test.stop',
                            'Sends nothing, closes the T1 connection, TRUE once then error 12 (also on an unknown handle).' + T1_SRC),
})
OTHER_BLOCKERS = {
    'NET_DVR_StartT1Test': 'What the device does during a T1 factory test and any status other than 2 / 3 are not measured; no physical check.',
    'NET_DVR_SendT1TestData': 'The SDK sent nothing on the bench, so where test data would go (if anywhere) is not measured.',
    'NET_DVR_GetDVRIPByResolveSvr': 'After a failed binary exchange the SDK POSTs /deviceService/queryDeviceInfoBySerial.do (XML with the serial) on a '
                                    'second connection; that HTTP reply format is not measured, the native side stops with error 9 instead.',
    'NET_DVR_GetDVRIPByResolveSvr_EX': 'HTTP fallback not reproduced (see GetDVRIPByResolveSvr).',
    'NET_DVR_GetDVRNAMEByResolveSvr': 'For a 32-byte name the SDK output was not NUL-terminated (adjacent memory followed); the native side returns the 32 bytes.',
}

UP_SRC = ' (tools/rest_functions_sdk_capture.py section pic_upload, test_rest_functions_sdk_fixtures.json, loopback bench, synthetic JPEG-shaped file, 2026-11-27)'
OTHER_COVERED.update({
    'NET_DVR_PicUpload': ('camera_native_upload.PicUpload',
                          'Parameter size word scan: only LE32 80 accepted (others 17; missing file 35). Request 0x11131a with an 80-byte tail '
                          'compared byte for byte on 4 parameter patterns (copies, two swapped WORDs, a reversed DWORD, the file size BE32 at 16); '
                          'after a status-1 reply the SDK sends BE32 (size + 4) + the file, compared; status 0 / 2 / 13 / closed -> 9 / 2 / 23 / 9. '
                          'Native PicUpload behind _allow_write.' + UP_SRC),
    'NET_DVR_GetPicUploadState': ('camera_native_upload.PicUpload.state',
                                  '2 while waiting for the device; 1 after a status-1 or status-0 frame answering the data; 4 after the device '
                                  'closes the connection (12 scenarios compared on a socket pair).' + UP_SRC),
    'NET_DVR_GetPicUploadProgress': ('camera_native_upload.PicUpload.progress',
                                     '0 while waiting, 100 after the answering frame, 0 after a closed connection.' + UP_SRC),
})
OTHER_BLOCKERS.update({
    'NET_DVR_PicUpload': 'NET_DVR_UploadClose answered error 12 for these handles, so the SDK close is not measured (close() only drops the connection); '
                         'answers other than status 0/1 after the data were not measured (state stays 2); one file size measured.',
    'NET_DVR_GetPicUploadState': 'On an unknown handle the SDK returned 2 with error 0 (no handle check); the native state exists only on an upload object.',
})
R5 = ' (tools/rest_functions_sdk_capture.py section %s, test_rest_functions_sdk_fixtures.json, compared in test_native_devfam_replies.py, loopback bench, synthetic data, 2026-11-28)'
DB_TEXT = ('After the positive ACK of the open request the connection stays open; the progress (the DWORD the call writes, TRUE) is 0 after '
           'the open, the first BE32 word of each kind-2 block (unclamped: 150 and 0xFFFFFFFF reported as such; a kind-2 block without '
           'a word ignored), 100 after a kind-1 block and fixed from then on, 400 when the device closes the connection before kind 1; '
           'kinds 0 / 3 / 4 / 5 ignored; no packet is sent by the call; unknown handle -> 17 (7 scenarios per open function, 4 open '
           'functions, compared on a socket pair).')
OTHER_COVERED.update({
    'NET_DVR_GetPicture': ('camera_native_devfam_misc.get_picture_to_file',
                           'Same 0x111149 request as GetPicture_V30 (the device file name, no NUL), compared; on a positive reply the SDK '
                           'creates or truncates the local file and writes the body verbatim (1, 1024 and 70000 bytes; an empty ACK -> empty '
                           'file; a set returned word ignored); status 13 / 0 / 2 / closed -> 23 / 9 / 2 / 9 with an existing file left '
                           'untouched; a missing local folder -> 34 after sending; no local name -> 17 with nothing sent. 20 scenarios '
                           'compared file for file.' + R5 % 'picture_file'),
    'NET_DVR_GetPictureModel': ('camera_native_devfam_vca.picture_model',
                                'Request 0x11501c (the DWORDs at structure offsets 0 and 4 as BE32 + 28 zero bytes) compared; reply body = '
                                'BE32 first length, BE32 second length, 20 bytes not copied, then the two data blocks: the SDK writes the two '
                                'lengths (LE) at output 0 and 4 for any body (shorter than 8 bytes -> zero lengths) and copies the blocks to '
                                'the caller buffers whose pointers sit at output 32 and 40; output 8..31 untouched; status 13 / 0 -> 23 / 9 '
                                'with the output untouched (14 replies compared through caller buffers).' + R5 % 'picture_model'),
    'NET_DVR_GetInquireFaceDBProgress': ('camera_native_devfam_face.DbSearch.progress', 'Through InquireFaceDBRecord: ' + DB_TEXT + R5 % 'db_progress'),
    'NET_DVR_GetSearchFaceDBProgress': ('camera_native_devfam_face.DbSearch.progress', 'Through SearchFaceDB: ' + DB_TEXT + R5 % 'db_progress'),
    'NET_DVR_GetInquireSnapDBProgress': ('camera_native_devfam_face.DbSearch.progress', 'Through InquireSnapDBRecord: ' + DB_TEXT + R5 % 'db_progress'),
    'NET_DVR_GetSearchSnapDBProgress': ('camera_native_devfam_face.DbSearch.progress', 'Through SearchSnapDB: ' + DB_TEXT + R5 % 'db_progress'),
    'NET_DVR_StopSearchDB': ('camera_native_devfam_face.DbSearch.stop',
                             'On a handle of InquireFaceDBRecord, SearchFaceDB, InquireSnapDBRecord or SearchSnapDB whose connection is still '
                             'held: sends nothing, resets the connection, TRUE (before, during and after the progress blocks, also after the '
                             'device closed), then error 12 on the same handle; the progress call afterwards returns FALSE (the earlier '
                             'blocker came from handles whose connection the fake device had already dropped).' + R5 % 'db_progress'),
    'NET_DVR_VcalibUpgrade': ('camera_native_devfam_vca.VcalibUpgrade',
                              'VcalibUpgrade(user, channel, local file): 0x111163 with no tail (its reply ignored: status 13 / 0 / closed all '
                              'go on), then 0x30b02 + BE32 channel (0, 1, 0x12345678) compared; status 13 / 0 / 2 / closed -> 23 / 9 / 2 / 9; '
                              'after the ACK BE32 (size + 4) + the file, compared; device block kind 1 -> GetUpgradeState 1 / progress 100, '
                              'kinds 0 / 2 / 3 -> 3 / 0, closed -> 4 / 0, none -> 2 / 0; CloseUpgradeHandle TRUE, then the state call -> 12; '
                              'missing file 35, empty file 39 with nothing sent. Native VcalibUpgrade behind _allow_destructive (18 scenarios).'
                              + R5 % 'vcalib_upgrade'),
})
OTHER_BLOCKERS.update({
    'NET_DVR_GetPicture': 'An empty device file name was sent and answered by the SDK; the native side keeps the 1..200-byte names measured for GetPicture_V30.',
    'NET_DVR_GetPictureModel': 'A body shorter than its two lengths is completed with zero bytes by the SDK (from its own receive buffer) and huge '
                               'lengths crashed it: the native side refuses such bodies. The meaning of the 20 skipped bytes is not known.',
    'NET_DVR_StopSearchDB': 'The progress call on a stopped handle returned FALSE with error 0, 12 or 17 depending on the other handles in the SDK table; '
                            'the native object raises without an SDK error code.',
    'NET_DVR_GetInquireFaceDBProgress': 'Result records carried by other block kinds are not decoded (not measured); a block size word below 8 or above 64 KiB stops the native reader.',
    'NET_DVR_GetSearchFaceDBProgress': 'As GetInquireFaceDBProgress.',
    'NET_DVR_GetInquireSnapDBProgress': 'As GetInquireFaceDBProgress.',
    'NET_DVR_GetSearchSnapDBProgress': 'As GetInquireFaceDBProgress.',
    'NET_DVR_VcalibUpgrade': 'What the device does with the calibration file is not measured (no physical check); result blocks longer than 64 bytes are not read.',
})
OTHER_COVERED['NET_DVR_GetLinkAddr'] = (
    'camera_native_preview_ext.link_address',
    'GetLinkAddr(handle, kind, output) with the fake device on 127.0.0.2 and the SDK on 127.0.0.1: kind 1 on a preview handle '
    '(two handles) and kind 2 on a playback handle write the LOCAL IPv4 address of the link as text + NUL (the rest of the '
    'output untouched) and return TRUE; the other kind, an unknown or stopped handle -> 12; kinds 0 / 4 or a NULL output -> 17. '
    'Native: the address of the transport socket, compared on a loopback connection to 127.0.0.2.' + R5 % 'link_addr')
OTHER_BLOCKERS['NET_DVR_GetLinkAddr'] = 'Kind 3 corrupted the SDK heap on the bench and is not reproduced; IPv6 links not measured.'
OTHER_COVERED['NET_DVR_GetPositionRule'] = (
    'camera_native_devfam_vca.get_position_rule / position_rule_view',
    'Request 0x100067 (tail BE32 channel + BE32 position, from the devfam capture). Reply body = the SetPositionRule wire from its '
    'size word on (1908 bytes, BE32 1908 first); the SDK writes the 3236-byte structure: copies inverse of the Set ones, each '
    'coordinate WORD as the nearest float32 of WORD / 1000, each grid bit as a 0 / 1 byte, 28 byte runs left untouched (the '
    'native view leaves them zero and lists them in POSITION_RULE_UNTOUCHED). 17 bodies (the 14 captured Set wires and 3 random '
    'bodies) compared byte for byte, untouched runs included; empty ACK / shorter -> 6, longer -> 43, status 13 / 0 -> 23 / 9.'
    + R5 % 'position_rule_get')
OTHER_BLOCKERS['NET_DVR_GetPositionRule'] = 'The untouched bytes keep the caller buffer in the SDK; the native view returns them as zero.'
OTHER_COVERED['NET_DVR_SetPositionRule_V41'] = (
    'camera_native_devfam_vca.position_rule_wire / set_position_rule (form v41)',
    'The SetPositionRule wire from the V41 structure (5172 bytes): rules 620 bytes apart, the 56 copied bytes from seven 8-byte '
    'pieces 32 bytes apart, the BE32 at +388, the grid at +392..+551, the last byte at +612, the third head byte not copied; '
    'field-by-field scans from a zero structure, then 14 V41-shaped structures compared byte for byte, coordinates included '
    '(the thousandths rule of SetPositionRule).' + R5 % 'position_rule')
OTHER_COVERED['NET_DVR_GetPositionRule_V41'] = (
    'camera_native_devfam_vca.get_position_rule / position_rule_view (form v41)',
    'Same request and reply body as GetPositionRule; the SDK writes every byte of the 5172-byte V41 structure (V41 layout, no '
    'head constants, the third head byte and the last byte of rule 8 zero): 17 bodies compared byte for byte; errors as '
    'GetPositionRule (6 / 43 / 23 / 9).' + R5 % 'position_rule_get')
OTHER_COVERED['NET_DVR_FindNextSmartPicture'] = (
    'camera_native_devfam_vca.smart_search_picture / smart_picture_view',
    'After the SmartSearchPicture open (compared), block 27 = BE32 count + 368-byte records (the earlier "184-byte entries" were '
    'half records; the "nothing written" came from a handle closed before FindNext): every complete record of every block 27 is one '
    'result (1000), a partial one is ignored, then 1003 - or 1001 when no block 27 had a nonzero count. Each result writes 368 '
    'bytes: copies, swapped WORDs, a BE32 made little endian and a union selected by the BE WORD at 76 (0: the full form with a '
    'legacy byte folded into a WORD and four BE16 thousandths as floats; 1-2: BE32 + four coordinates; 3-20: four coordinates, '
    '19 with one more WORD; 21-24: nothing). 12 scenarios (every union value 0..24, random fields) compared byte for byte, '
    'states included.' + R5 % 'smart_picture')
OTHER_COVERED['NET_DVR_FindNextSnapPic'] = (
    'camera_native_devfam_face.snap_picture_search / snap_picture_view',
    'After the FindSnapPicture or AdvanceFindSnapPicture open (compared), block 27 = BE32 count + 6196-byte records (the earlier '
    '"3100-byte entries" were half records; the "nothing written" came from a probe that closed the handle before FindNext): every '
    'complete record of every block 27 is one result (1000), a partial one is ignored, then 1003 - or 1001 when no block 27 had a '
    'nonzero count. Each result writes the nine BE32 words at 0..35 as little-endian DWORDs and copies min(length, 6144) bytes of '
    'the picture buffer at 52 (length = the word at 4, written unclamped); bytes 36..51 and the rest of the buffer stay as the '
    'caller left them; no other header word changes the copy (each set to 0, 1 and 0xFFFFFFFF). 8 scenarios (lengths 0, 1, 100, '
    '6143..6145, 0x10000, 0xFFFFFFFF, random, partial, two blocks, count zero, short block, Advance opener) compared byte for '
    'byte with a 0xEE-filled caller structure, states included.' + R5 % 'snap_picture')
# Entries implemented and compared on the bench but with a measured residual difference (none left:
# the SetPositionRule near-tie residual was the SDK's thousandths rule, identified on DetectImage).
OTHER_STATUS = {}
OTHER_COVERED['NET_DVR_SetPositionRule'] = (
    'camera_native_devfam_vca.position_rule_wire / set_position_rule',
    'Request 0x100066 (header bytes 30..31 zero, 1916-byte tail) rebuilt from a 3236-byte structure: 108-byte head and 8 rules '
    '(392 bytes in, 216 on the wire) - name, BE32 and WORD copies, two rectangles of four floats as BE16 thousandths by the '
    "SDK's rule (w = WORD(int(f32(x * 1000))); when w <= 6553 the digit WORD(int(f32(x * 10000))) - 10 w rounds it up when >= 5; "
    'found on DetectImage, 288 values), the first rectangle whose w or h is negative or above 65.535 sent as zeros with every '
    'rectangle after it, 56 copied bytes, a BE32, the 160-byte area grid as 20 bytes (OR of byte i << i, as SmartSearch_V40) and '
    'one byte; the last byte of rule 8 lies past the structure and is zero. Field-by-field scans from a zero structure, then 14 '
    'structures (zero, 12 with chosen and random floats - the 0.0045 / 0.0235 near ties included -, one raw random) compared '
    'byte for byte; write behind _allow_write; status 13 / 0 -> 23 / 9 (devfam replies).' + R5 % 'position_rule')
DETECT_EVIDENCE = (
    'Request 0x115003 rebuilt from the 216-byte structure and the picture (field-by-field scans, then 16 structures compared '
    'byte for byte for each name, the V50 wire being identical): header bytes 30..31 zero, 144-byte tail (BE32 144, WORDs at 4 '
    'and 28 copied, two rectangles at 32 as BE16 thousandths with the PositionRule check, the DWORD at 64, twenty floats at 68 '
    'as thousandths without a check - 0.0025, 0.0045, NaN, infinities, the 6.5536 edge, overflows -, the DWORDs at 152 / 156 / '
    '160 as BE32), then the picture (pointer at 184, length at 160; the earlier "pointer at 160" was this length; 1 B to 60 kB '
    'compared, up to 32 MiB sent on the bench). dwSize other than 216 -> 17, nothing sent. Reply: body with BE32 1112 first '
    '(another size word or an empty ACK -> 6; status 0 / 2 / 13 / 23 -> 9 / 2 / 23 / 49), 30 records of 36 bytes, then the '
    'pictures back to back (extra bytes ignored). %s Compared byte for byte with a 0xEE-filled result and 64 KiB picture '
    'buffers (6 replies: zero, random, pictures in some / all records, extra bytes), pictures and errors included. A body '
    'shorter than 1112 bytes or than its pictures is accepted by the SDK, which reads past it; the native side refuses it.')
OTHER_COVERED['NET_DVR_GetSmsListInfo'] = (
    'camera_native_devfam_misc.get_sms_list / sms_list_tail / sms_list_result',
    'The earlier 17 / 189 came from the argument shape: on the private login the call is (user, start time, end time, list '
    'structure) and it is sent once the structure holds a buffer pointer at +16 (NULL -> 17, nothing sent). Request 0x111307, '
    'header bytes 30..31 zero, 16-byte tail: the first 8 bytes of each time (WORD swapped to big endian, 6 bytes copied). '
    'Reply: BE32 count at 4 (bytes 0..3 and 8..15 ignored), records of 20 bytes; the SDK writes 32 and the count at 0 / 4 of '
    'the structure, returns FALSE with error 0 when the buffer size at +24 is not larger than 20 x count, else copies each '
    'record (BE32 -> DWORD, 8 bytes, swapped WORD, 6 bytes) and returns TRUE; empty body -> count 0; status 0 / 2 / 13 / '
    '23 / 47 -> 9 / 2 / 23 / 49 / 63. 17 cases (times, counts 0..50, extra bytes, buffer sizes on both sides of the '
    'limit, statuses, NULL buffer) compared byte for byte, the untouched bytes of the structure included. Records fewer '
    'than the count (the SDK reads past them) or a 1..7-byte body are refused natively.' + R5 % 'sms_list')
OTHER_BLOCKERS['NET_DVR_GetSmsListInfo'] = ('No 3G / dial-up device exists to verify it physically; the ISAPI-login path '
                                            '(189 without a request) was not needed.')
PICTURES_EVIDENCE = (
    'Request: the form learned and compared earlier (test_devfam_sdk_fixtures.json). Reply found with the 1 MiB output and '
    'random-content lever: an ACK body of a fixed size whose first BE32 is that size, then the pictures back to back; the SDK '
    'writes the result and copies each picture into the caller buffer pointed from the result. %s Status 0 / 2 / 13 / 23 -> '
    '9 / 2 / 23 / 49. 12 replies (zero, random, pictures in some / all fields, extra bytes, wrong size words, empty ACK, '
    'statuses) compared byte for byte with a 0xEE-filled result and 64 KiB buffers, pictures included; a body shorter than '
    'its size or its pictures (the SDK reads past it) is refused natively.')
OTHER_COVERED['NET_DVR_FindMatchPicture'] = (
    'camera_native_devfam_face.picture_read / picture_request / picture_result',
    PICTURES_EVIDENCE % ('Body 84 bytes: the BE32 at 4, 8, 12 and the picture length at 16 become DWORDs of the 96-byte result, '
                         'picture pointer at 88; another size word or an empty ACK -> error 6.') + R5 % 'face_pictures')
OTHER_COVERED['NET_DVR_GetFaceMatchPic'] = (
    'camera_native_devfam_face.picture_read / picture_request / picture_result',
    PICTURES_EVIDENCE % ('Body 32 bytes: 48 and the two picture lengths (body 4 / 8) written at 0 / 4 / 8 of the 48-byte result, '
                         'pointers at 32 / 40; another size word or an empty ACK -> TRUE with both lengths 0.') + R5 % 'face_pictures')
OTHER_COVERED['NET_DVR_GetBlockListPicture'] = (
    'camera_native_devfam_face.picture_read / picture_request / picture_result',
    PICTURES_EVIDENCE % ('Body 308 bytes: 512 and the BE32 at 4 written at 0 / 4 of the 512-byte result, then 10 records of 48 '
                         '(body records of 28 at 28 + 28 k): two picture lengths at +0 / +4, pointers at +32 / +40; another size '
                         'word or an empty ACK -> TRUE with every length 0.') + R5 % 'face_pictures')
for _name in ('NET_DVR_FindMatchPicture', 'NET_DVR_GetFaceMatchPic', 'NET_DVR_GetBlockListPicture'):
    OTHER_BLOCKERS[_name] = ('Native replies are limited to 1 MiB (camera_native frame limit). No face-capable device exists '
                             'to verify it physically.')
OTHER_COVERED['NET_DVR_SetDialParam'] = (
    'camera_native_devfam_misc.set_dial_param / dial_param_wire',
    'The earlier 17 was the size check: (user, dial request, NET_DVR_DIALPARAM) with dwSize 532, the size GetDialParam '
    'writes (anything else -> 17, nothing sent; a login-byte 0xFF scan changed nothing). Request 0x111303: the GetDialParam '
    'request form then a 292-byte body that is the GetDialParam reply rebuilt from the structure (01 24 01 00, copies, '
    'swapped WORDs, IPv4 text as %d.%d.%d.%d with 0..255, IPv6 text as inet_pton, invalid text -> zeros, zero bytes at 168 '
    'and 192); empty ACK -> TRUE, ACK with a body -> 43, status 0 / 2 / 13 / 23 -> 9 / 2 / 23 / 49. 27 cases (structures '
    'produced by GetDialParam from random replies, random copies, address texts, sizes, replies) compared byte for byte; '
    'write behind _allow_write. Address texts that are not empty or well formed (which the SDK parses leniently) are '
    'refused natively.' + R5 % 'dial_param_set')
OTHER_BLOCKERS['NET_DVR_SetDialParam'] = 'No 3G / dial-up device exists to verify it physically.'
OTHER_COVERED['NET_DVR_GetPicture_V50'] = (
    'camera_native_devfam_misc.get_picture_v50 / picture_v50_tail / picture_v50_from_reply',
    'NET_DVR_PIC_PARAM is a pointer structure: file name pointer at 0, picture buffer at 8, its size at 16, optional length '
    'pointer at 24 (NULL name or buffer, or size 0 -> 17 with nothing sent: the earlier 17; the faults of 0x01 fills were '
    'those pointers). Request: GetPicture_V30\'s 0x111149 with the name as typed (empty and 201-byte names sent). Reply: '
    '1..size bytes copied and the length written -> TRUE; empty body -> 43 (length 0); a body over the buffer -> 43 (length '
    'written, nothing copied); status 0 / 2 / 13 / 23 -> 9 / 2 / 23 / 49. 19 cases compared (wire, result, picture '
    'SHA-256, length). Natively the reserved bytes 32..63 are zero (0xFF in byte 32 with bytes 48..55 gave 17).'
    + R5 % 'picture_v50')
OTHER_COVERED['NET_DVR_GetAddrInfoByServer'] = (
    'camera_native_devfam_misc.get_addr_info_by_server / addr_query_request / addr_query_reply / addr_query_output',
    'The earlier 17 were the lengths: the input must be 512 bytes and the output exactly 1152 (type 0), 512 (types 1, 2, 3, 6, 7) '
    'or 1024 (types 4, 5), with a server address (and for types 0..5 a client-version suffix) set. Measured with every socket '
    'and name lookup of the SDK process held to 127.0.0.1 by tools/loopback_netguard.py (with zero inputs types 6 and 7 tried '
    '0.0.0.0; nothing left the machine). Types 0..5 POST XML to port 80 (queryRegisterServer, queryServerInfo, '
    'queryDeviceInfoByNickName / BySerial, checkDeviceInfo), types 6, 7 send the resolve-server binary request to the port at '
    'input 64. Input layouts, host check, HTTP framing (2048-byte buffer, Content-Length exact), the text search of the reply '
    '(first <tag> to first </tag>, raw), the ret rules (types 0..3 the character after <ret>: 1 -> 164 / 96, 2 -> 97 for types '
    '0, 1; types 4, 5 atoi of the text as status, 1... -> 96), atoi numbers and the output layouts are documented in the '
    'module. 342 cases compared (connection target, lookup, request bytes, result, every output byte on a 0xEE canvas). '
    'Natively refused although the SDK goes ahead: lenient server forms (127.1, empty for types 6/7 -> 0.0.0.0), values with '
    'quotes or angle brackets (sent unescaped), fields that run into the next one; replies with a text longer than its field, '
    'running past 2048 bytes (SDK: TRUE with error 11 on a cut body) or with </tag> before <tag> (the SDK crashed).'
    + R5 % 'addr_info')
OTHER_BLOCKERS['NET_DVR_GetAddrInfoByServer'] = ('No reply of a real DDNS / IP server was observed (no network contact is allowed); the XML '
                                                 'element names come from the SDK\'s own parsing, and no element filling the command port '
                                                 'of types 2..5 was found among about 4000 names tried.')
OTHER_COVERED['NET_DVR_FindBackgroundPic'] = (
    'camera_native_devfam_vca.find_background_pic / background_pic_tail / background_pic_from_reply',
    'Prototype (user, channel, picture buffer, pointer to a DWORD length): the earlier heap corruption was the SDK copying the '
    'picture into a buffer whose size it is never given. Request 0x115009 + BE32 channel (any 32-bit value sent). Reply: BE32 '
    'picture length S then the picture; S bytes from body offset 4 are copied and S written as the length (an empty body -> '
    'TRUE, length 0; trailing bytes ignored); status 0 / 2 / 13 / 23 -> 9 / 2 / 23 / 49. 24 cases compared (wire, result, '
    'picture SHA-256, length, the byte after the picture untouched). S beyond the body makes the SDK read past it and 1..3 '
    'byte bodies crashed it: both refused natively.' + R5 % 'background_pic')
OTHER_BLOCKERS['NET_DVR_FindBackgroundPic'] = 'No VCA device exists to verify it physically.'
FACE_MATCH_EVIDENCE = 'Shape found by random sampling of the structure and minimisation (round 11): (user, structure) with a start NET_DVR_TIME at 4 and an end one at 28; both validated (year <= 65535, month 1..12, day valid for the month with Gregorian leap years, hour <= 24, minute / second <= 59) and the end not before the start (field by field), any other -> 17 with nothing sent: the earlier 17 were the zero months and days. Request 0x11500c: 0000, the DWORD at 0 and the twelve time DWORDs as BE32, 12 zero bytes; status 0 / 2 / 13 / 23 -> 9 / 2 / 23 / 49. Results: ACK, blocks 27 (BE32 count + 328-byte records whose first BE32 is 328; an L-byte body gives max(1, L // 328) records), block 26 (block 25 and other kinds skipped); each record -> 488 bytes (dwSize 488, a WORD / 1000 as float, BE DWORDs and WORDs reversed, IPv4 text with the bytes reversed, IPv6 text in BSD inet_ntop form, raw text fields, a pair of flag bytes with a default of 1); a size word other than 328 -> 1004 / error 6; final 1003, or 1001 when no block had a nonzero count. 44 request and 73 result cases compared (wire, results, every result byte, final state). Natively refused: an ACK with a body (the SDK then waits forever) and bodies shorter than one record (the SDK reads past the block).'
OTHER_COVERED['NET_DVR_FindFaceMatchAlarm'] = ('camera_native_devfam_face.face_match_alarm_search / face_match_tail', FACE_MATCH_EVIDENCE + R5 % 'face_match_alarm')
OTHER_COVERED['NET_DVR_FindNextFaceMatchAlarm'] = ('camera_native_devfam_face.face_match_alarm_search / face_match_records / face_match_view',
                                                   FACE_MATCH_EVIDENCE + R5 % 'face_match_alarm')
OTHER_COVERED['NET_DVR_FindFaceMatchAlarmClose'] = ('camera_native_devfam_face.face_match_alarm_search (closes its connection)',
                                                    'TRUE with error 0 on every handle FindFaceMatchAlarm returned. ' + FACE_MATCH_EVIDENCE + R5 % 'face_match_alarm')
for _name in ('NET_DVR_FindFaceMatchAlarm', 'NET_DVR_FindNextFaceMatchAlarm', 'NET_DVR_FindFaceMatchAlarmClose'):
    OTHER_BLOCKERS[_name] = 'No face-capable device exists to verify it physically; the meaning of the record fields is not known (only their conversion).'
OTHER_COVERED['NET_DVR_VerifyCalibration'] = ('camera_native_devfam_vca.verify_calibration / verify_calibration_tail / verify_calibration_result',
                                              "Prototype (user, command, channel, input, input size, output, output size): the earlier 'pointer bits on the wire' were the channel and the arbitrary write came from the missing output arguments. Input / output size 0 and commands other than 1..3 -> 17. Command 1: 0x100084 + BE32 channel + the floats at input 0 and 4 as WORD thousandths; commands 2 / 3: 0x100085 + BE32 channel + input byte 0 + three zero bytes + the floats at 4..16 as WORD thousandths + the float at 20 as a BE32 thousandths rounded half up. Replies: exactly 8 bytes (command 1, four BE16 thousandths -> four floats) or 4 (commands 2 / 3, a BE32 thousandths made a float first -> one float); shorter -> 6, longer -> 43; status 0 / 2 / 13 / 23 -> 9 / 2 / 23 / 49. 122 cases compared (wire, result, output bytes). The output size is not checked by the SDK (16 bytes go into a 3-byte output); the native side returns the floats." + R5 % 'verify_calibration')
OTHER_BLOCKERS['NET_DVR_VerifyCalibration'] = 'No calibration-capable device exists to verify it physically.'
NAKED_EVIDENCE = "Round 12, measured with tools/loopback_netguard.py: the SDK binds its listener to the PC's LAN address (the earlier blocker); the guard moves every bind to 127.0.0.1 and blocks outbound traffic. Any type opens one TCP listener (UDP is ignored); each connection carries one message (LE32 size word, then the rest) and is ended after it: size 0..3 or above 0x2000000 -> ended at once, 4 -> waits then ends without delivery, otherwise the first <size> bytes (size word included) go to the callback (first argument 1, sender IPv4 text, data, length, 0) for type 1 only; extra bytes are dropped; a size above the bytes sent keeps the connection open. Stop / SetNakedDataRecvCallBack on an unknown handle -> FALSE / 17. 28 connection cases compared (callbacks: sender, length, SHA-256; connection ended or open) against the native listener on 127.0.0.1."
for _name in ('NET_DVR_StartRecvNakedDataListen', 'NET_DVR_SetNakedDataRecvCallBack', 'NET_DVR_StopRecvNakedDataListen'):
    OTHER_COVERED[_name] = ('camera_native_devfam_misc.NakedDataListener / naked_frame', NAKED_EVIDENCE + R5 % 'naked_data')
    OTHER_BLOCKERS[_name] = ('The parameter field that would choose the listen address was not found (the SDK uses the LAN address; '
                             'natively the caller names it, 127.0.0.1 by default); no device sending raw data exists to verify it.')
REGISTER_EVIDENCE = "Round 13, fake device connecting to StartServer(127.0.0.1, port, 0) under tools/loopback_netguard.py: one message per connection (LE32 size word, then the rest), at most 1 s (nothing, partial or size 4 -> reset after 1 s); accepted when the size is 32..1 MiB, byte 4 >= 3, byte 5 >= 32, bytes 8..11 = 00 01 00 00 and, from 191 bytes on, the BE32 at 187 fits the bytes after 191; anything else is reset at once. Accepted: the register callback is called and a 60-byte answer sent (size word echoed, 03 20 03, byte 7 | 0x80, 00 01 00 00, bytes 12..15, 00 00 00 03, bytes 20..27, a constant, the BE32 registration ID, a constant), then the connection is reset (the reset can discard the answer on the client: the earlier unexplained resets). The alternating 0 / 1 was the registration ID the SDK assigns. 69 connection cases compared (answer bytes with the SDK's ID, callback or not, connection end) against camera_native_devfam_misc.RegisterServer on 127.0.0.1. StopServer: TRUE; on an unknown handle TRUE with error 12. UDP mode never answered (not reproduced)."
OTHER_COVERED['NET_DVR_StartServer'] = ('camera_native_devfam_misc.RegisterServer / register_frame / register_reply', REGISTER_EVIDENCE + R5 % 'register_server')
OTHER_COVERED['NET_DVR_StopServer'] = ('camera_native_devfam_misc.RegisterServer.stop', REGISTER_EVIDENCE + R5 % 'register_server')
OTHER_BLOCKERS['NET_DVR_StartServer'] = OTHER_BLOCKERS['NET_DVR_StopServer'] = (
    'TCP mode only (the UDP mode never answered); the meaning of the message fields and of the answer constants is not known; '
    'no device using active registration exists to verify it.')
OTHER_COVERED['NET_DVR_DetectImage'] = (
    'camera_native_devfam_face.detect_image / detect_image_wire / detect_image_result',
    DETECT_EVIDENCE % ('Result 1712 bytes: the BE32 at 4 and 28 as DWORDs, 30 records of 56 (length and a DWORD as DWORDs, four '
                       'thousandths as floats, the picture copied to the buffer pointed at +48; record bytes 24..55 not written).')
    + R5 % 'detect_image')
OTHER_COVERED['NET_DVR_DetectImage_V50'] = (
    'camera_native_devfam_face.detect_image / detect_image_wire / detect_image_result (V50 layout)',
    DETECT_EVIDENCE % ('Result 2672 bytes: as DetectImage, records of 88 (length and a DWORD, eight thousandths as floats, 4 bytes '
                       'copied from record +24, four more floats, the picture copied to the buffer pointed at +80; bytes 60..87 not written).')
    + R5 % 'detect_image')
OTHER_BLOCKERS['NET_DVR_DetectImage'] = OTHER_BLOCKERS['NET_DVR_DetectImage_V50'] = (
    'Native replies are limited to 1 MiB (camera_native frame limit): larger picture sets fail as uncertain. A body shorter than '
    'its pictures is refused natively (the SDK reads past it). No face-capable device exists to verify it physically.')
REST_SECTIONS = {'NET_DVR_StartServer': 'register_server', 'NET_DVR_StopServer': 'register_server', 'NET_DVR_StartRecvNakedDataListen': 'naked_data', 'NET_DVR_SetNakedDataRecvCallBack': 'naked_data', 'NET_DVR_StopRecvNakedDataListen': 'naked_data', 'NET_DVR_VerifyCalibration': 'verify_calibration', 'NET_DVR_FindFaceMatchAlarm': 'face_match_alarm', 'NET_DVR_FindNextFaceMatchAlarm': 'face_match_alarm', 'NET_DVR_FindFaceMatchAlarmClose': 'face_match_alarm', 'NET_DVR_FindBackgroundPic': 'background_pic', 'NET_DVR_GetAddrInfoByServer': 'addr_info', 'NET_DVR_GetPicture_V50': 'picture_v50', 'NET_DVR_SetDialParam': 'dial_param_set', 'NET_DVR_FindMatchPicture': 'face_pictures', 'NET_DVR_GetFaceMatchPic': 'face_pictures', 'NET_DVR_GetBlockListPicture': 'face_pictures', 'NET_DVR_GetSmsListInfo': 'sms_list', 'NET_DVR_DetectImage': 'detect_image', 'NET_DVR_DetectImage_V50': 'detect_image', 'NET_DVR_FindNextSnapPic': 'snap_picture', 'NET_DVR_FindNextSmartPicture': 'smart_picture', 'NET_DVR_SetPositionRule_V41': 'position_rule', 'NET_DVR_GetPositionRule_V41': 'position_rule_get', 'NET_DVR_SetPositionRule': 'position_rule', 'NET_DVR_GetPositionRule': 'position_rule_get', 'NET_DVR_GetLinkAddr': 'link_addr', 'NET_DVR_GetPicture': 'picture_file', 'NET_DVR_GetPictureModel': 'picture_model', 'NET_DVR_VcalibUpgrade': 'vcalib_upgrade',
                 'NET_DVR_StopSearchDB': 'db_progress'}
OTHER_SECTIONS = {name: (REST_SECTIONS.get(name) or ('db_progress' if 'DBProgress' in name else 't1_test' if 'T1' in name
                                                    else 'pic_upload' if 'PicUpload' in name else 'resolve_server')) for name in OTHER_COVERED}


def coverage(args):
    data = json.loads(Path(args.fixtures).read_text(encoding='utf-8'))
    rows = data['functions']
    inventory = json.loads((ROOT / 'docs' / 'sdk-api-inventory.json').read_text(encoding='utf-8'))
    # Names this tool covers stay listed after the inventory records them as done (the
    # coverage merge rebuilds the inventory from these files).
    scope = sorted({item['name'] for item in inventory['functions'] if item['family'] in MODULES
                    and (item['coverage'] == 'not_done' or item['name'] in SPECS or item['name'] in HELPERS or item['name'] in BLOCKERS
                        or item['name'] in OTHER_COVERED)}
                   | set(EXTRA_NAMES))
    out = []
    rest = ROOT / 'tests' / 'fixtures' / 'test_rest_functions_sdk_fixtures.json'
    progress = json.loads(rest.read_text(encoding='utf-8'))['sections'].get('backup_progress') if rest.is_file() else None
    for name in scope:
        if name in VARIANTS:
            keys = VARIANTS[name]
            if all((rows.get(k) or {}).get('result') == 'verified' for k in keys):
                parts = ['%s: wire %s, %d-byte tail' % (k.split(':')[1], _hexes(rows[k]['wire']), rows[k]['request']['out_size'] - 2) for k in keys]
                volatile = [k for k in keys if rows[k]['request'].get('volatile')]
                out.append({'name': name, 'kind': 'function', 'status': 'sdk_compared', 'module': coverage_module(keys[0]), 'compared_via': keys[0],
                            'evidence': 'Request per variant compared byte for byte on synthetic inputs (%s)%s (test_devfam_sdk_fixtures.json, '
                                        '2026-11-27, loopback bench, synthetic data). No device verified it physically.'
                                        % ('; '.join(parts), '; the 4-byte client tick count (GetTickCount, ms, BE32) of %s is written natively '
                                           'and excluded from the comparison' % ', '.join(volatile) if volatile else '')})
            else:
                out.append({'name': name, 'kind': 'function', 'status': 'not_done', 'module': coverage_module(keys[0]),
                            'evidence': 'Bench capture of the variants %s.' % ', '.join(keys),
                            'blocker': 'Not every variant verified: %s.' % ', '.join('%s %s' % (k, (rows.get(k) or {}).get('result')) for k in keys)})
            continue
        if name in ('NET_DVR_GetBackupProgress', 'NET_DVR_StopBackup'):
            if progress and (rows.get('NET_DVR_BackupByTime') or {}).get('result') == 'verified':
                text = ('GetBackupProgress = the BE32 value of each 8-byte-headed frame pushed on the backup connection (0, 1, 2, 50, 99, '
                        '100 seen; after 100 later frames ignored), 400 on a broken frame or a closed connection'
                        if name == 'NET_DVR_GetBackupProgress' else 'StopBackup sends nothing, closes the backup connection, TRUE once then error 12')
                out.append({'name': name, 'kind': 'function', 'status': 'sdk_compared', 'module': 'camera_native_playback_rest.BackupJob',
                            'compared_via': 'NET_DVR_BackupByTime',
                            'evidence': text + ' (%d scenarios, test_rest_functions_sdk_fixtures.json; native BackupJob compared in '
                                               'test_native_rest_functions.py, 2026-11-27, loopback bench).' % len(progress)})
            else:
                out.append({'name': name, 'kind': 'function', 'status': 'not_done', 'module': 'camera_native_playback_rest',
                            'evidence': 'Needs a backup handle.', 'blocker': 'Backup progress capture missing.'})
            continue
        if name in OTHER_COVERED:
            module, evidence = OTHER_COVERED[name]
            out.append({'name': name, 'kind': 'function', 'status': OTHER_STATUS.get(name, 'sdk_compared'), 'module': module, 'evidence': evidence,
                        'blocker': OTHER_BLOCKERS.get(name, '')})
            continue
        if name in rows and name in SPECS:
            out.append(coverage_row(name, rows[name])); continue
        if name in HELPERS:
            parent, role = HELPERS[name]; row = rows.get(parent) or {}
            if row.get('result') == 'verified' and (role == 'close' or ((row.get('find') or {}).get('view') or {}).get('verified')):
                if role == 'next':
                    find = row['find']
                    evidence = ('Through %s: result entries (blocks 25/27/26, %d-byte entries) decoded into the %d-byte structure this '
                                'call writes, compared on synthetic entries; states 1000 per entry then 1003, 1001 without entries'
                                % (parent, find['entry_size'], find['out_size']))
                else:
                    evidence = 'Through %s: the SDK sends no packet on close (connection closed), as the native search does' % parent
                out.append({'name': name, 'kind': 'function', 'status': 'sdk_compared', 'module': coverage_module(parent), 'compared_via': parent,
                            'evidence': evidence + ' (test_devfam_sdk_fixtures.json, 2026-11-27, loopback bench). ' + NO_DEVICE})
                continue
            out.append({'name': name, 'kind': 'function', 'status': 'not_done', 'module': coverage_module(parent),
                        'evidence': 'Open request of %s compared with the SDK; results probed on the bench.' % parent,
                        'blocker': BLOCKERS.get(name, '%s results not verified on the bench.' % parent)})
            continue
        family = next(item['family'] for item in inventory['functions'] if item['name'] == name)
        out.append({'name': name, 'kind': 'function', 'status': 'not_done', 'module': MODULES[family],
                    'evidence': 'Probed on the loopback bench, 2026-11-27 (tools/devfam_functions_sdk_capture.py notes).',
                    'blocker': BLOCKERS.get(name, 'Not captured.')})
    picture = ROOT / 'tests' / 'fixtures' / 'test_devfam_picture_sdk_fixtures.json'
    if picture.is_file():
        cases = json.loads(picture.read_text(encoding='utf-8'))['cases']
        for item in out:
            if item['name'] == 'NET_DVR_GetPicture_V30':
                item.pop('blocker', None)
                item.update(status='sdk_compared', module='camera_native_devfam_misc.get_picture_v30',
                            evidence='Request 0x111149 + the device file name (17 and 200 bytes, no NUL) and %d synthetic replies '
                                     '(body copied verbatim with its length; longer than the buffer or empty -> 43; status 13 -> 23; '
                                     'status 0 -> 9) compared with the SDK (test_devfam_picture_sdk_fixtures.json, 2026-11-27, '
                                     'loopback bench). ' % len(cases) + NO_DEVICE)
    write_text_atomic(COVERAGE, json.dumps(out, indent=1) + '\n')
    counts = {}
    for item in out:
        counts[item['status']] = counts.get(item['status'], 0) + 1
    print('Written', COVERAGE.name, counts)
    return 0


def main():
    parser = argparse.ArgumentParser(description=__doc__.split('\n')[0])
    sub = parser.add_subparsers(dest='mode', required=True)
    run = sub.add_parser('capture'); run.add_argument('--sdk-dir', required=True); run.add_argument('--out', default=str(FIXTURE))
    run.add_argument('--only', help='comma-separated function names to re-run into the existing fixture')
    run.add_argument('--workers', type=int, default=4, help='child processes run in parallel')
    run = sub.add_parser('one'); run.add_argument('--sdk-dir', required=True); run.add_argument('--item', required=True)
    for mode in ('compare', 'generate', 'coverage'):
        check = sub.add_parser(mode); check.add_argument('--fixtures', default=str(FIXTURE))
    args = parser.parse_args()
    return {'capture': capture, 'one': one, 'compare': compare, 'generate': generate, 'coverage': coverage}[args.mode](args)


DESTRUCTIVE = ('NET_DVR_Delete', 'NET_DVR_DelBlockList', 'NET_DVR_ClickKey', 'NET_DVR_SendSms')
WRITE = ('NET_DVR_Backup', 'NET_DVR_Set', 'NET_DVR_Add', 'NET_DVR_Update', 'NET_DVR_FastAdd', 'NET_DVR_LockPanel', 'NET_DVR_UnLockPanel',
         'NET_DVR_StartPanelKey', 'NET_DVR_StopPanelKey', 'NET_DVR_ZeroTurnOver', 'NET_DVR_PicControl')


def access(name):
    """Local policy: data-changing functions need _allow_write, irreversible ones _allow_destructive."""
    if name.startswith(DESTRUCTIVE):
        return 'destructive'
    if name.startswith(WRITE):
        return 'write'
    return 'read'


def fixed_for(name, row, for_checks=False):
    """The virtual-input bytes the capture kept fixed (size words, zeroed pointer fields,
    range-checked integers at their base value), rebuilt from the spec and the row."""
    args = SPECS[name][2]
    fixed = fixed_map(args, ints_fixed=bool((row.get('request') or {}).get('ints_fixed')))
    for item in row.get('pointer_fields') or []:
        for k in range(*item['zeroed']):
            fixed[k] = 0
    if row.get('validated'):
        base = base_virtual(args)
        placed = {int(k) for k in (row.get('request') or {}).get('byte_placement') or {}}
        for k in row['validated']['bytes']:
            if for_checks or int(k) not in placed:
                fixed[int(k)] = base[int(k)]
    return fixed


def int_limits(row):
    limits = {}
    for name, placed in ((row.get('request') or {}).get('int_placement') or {}).items():
        accepted = sorted(placed['accepted'])
        if not accepted:
            limits[name] = (1, 0); continue
        low = top = accepted[0]
        for value in accepted[1:]:
            # probes are 0..64 then 255, 256, 2**31-1, 2**31, 2**32-1: past 64 the gaps are assumed accepted
            if value == top + 1 or (top >= 64 and value > top):
                top = value
            else:
                break
        if placed.get('width') == 1:
            top = min(top, 255)  # the SDK sends only the low byte: 256 would alias 0
        limits[name] = (low, top)
    return limits


def generated_union(union):
    cases = {}
    for value in union['values']:
        case = usable_case(union, value)
        if case:
            cases[value] = {'segments': [tuple(s) for s in case['segments']], 'rules': [tuple(r) for r in case['rules']],
                            **({'grid': dict(case['grid'])} if case.get('grid') else {})}
    return {'selector': tuple(union['selector']), 'values': tuple(union['values']), 'cases': cases}


def generated_entry(name, row):
    family, kind, args = SPECS[name][:3]
    request = row['request']
    placed = request.get('int_placement') or {}
    fixed = fixed_for(name, row)
    parts, _ = virtual_layout(args)
    for index, offset, length in parts:  # placed integers are inputs, not fixed bytes
        if args[index][0] == 'int' and placed.get(args[index][1], {}).get('position') is not None:
            for k in range(offset, offset + 4):
                fixed.pop(k, None)
    entry = {'family': family, 'kind': kind, 'access': access(name), 'wire': row['wire'], 'wire_family': row['wire_family'],
             'args': [{'kind': a[0], 'name': a[1], **({'size': a[2]} if a[0] == 'in' else {})} for a in args if a[0] in ('int', 'in')],
             'request': {'segments': [tuple(s) for s in request['segments']], 'rules': [tuple(r) for r in request['rules']],
                         'out_size': request['out_size'], **({'strings': [tuple(x) for x in request['strings']]} if request.get('strings') else {}),
                         **({'volatile': [tuple(x) for x in request['volatile']]} if request.get('volatile') else {}),
                         **({'bits': {'map': [tuple(x) for x in request['bits']['map']], 'rule': request['bits']['rule']}}
                            if (request.get('bits') or {}).get('result') == 'found' else {}),
                         **({'union': generated_union(request['union'])} if request.get('union') else {})},
             'fixed': dict(sorted(fixed.items())), 'int_limits': int_limits(row),
             **({'byte_limits': {int(k): v['values'] for k, v in request['byte_placement'].items()}} if request.get('byte_placement') else {}),
             'replies': {label: value['SDK_error'] for label, value in row.get('replies', {}).items()}}
    reply = (row.get('reply') or {})
    if reply.get('view', {}).get('verified'):
        entry['reply'] = {'wire_size': reply['wire_size'], 'header': reply['header'], 'out_size': reply['out_size'],
                          'view': [tuple(s) for s in reply['view']['segments']], 'rules': [tuple(r) for r in reply['view']['rules']],
                          'untouched': reply['untouched'],
                          'empty_accepted': bool(reply.get('empty_body', {}).get('SDK_return', 0) > 0),
                          'shorter_accepted': bool((reply.get('one_byte_less') or {}).get('SDK_return', 0) > 0)}
    find = row.get('find') or {}
    if find.get('view', {}).get('verified'):
        entry['find'] = {'next': find['next'], 'entry_size': find['entry_size'], 'header': find['header'], 'out_size': find['out_size'],
                         'view': [tuple(s) for s in find['view']['segments']], 'rules': [tuple(r) for r in find['view']['rules']],
                         'untouched': find['untouched']}
    return entry


def generate(args):
    """Write camera_native_devfam_layouts.py from the verified rows only."""
    data = json.loads(Path(args.fixtures).read_text(encoding='utf-8'))
    table = {name: generated_entry(name, row) for name, row in data['functions'].items() if row['result'] == 'verified' and name in SPECS}
    lines = ['# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception',
             '"""GENERATED by tools/devfam_functions_sdk_capture.py generate. Do not edit by hand.',
             '', 'Wire forms measured from the original HCNetSDK V6.1.9.4 on a loopback fake peer with synthetic',
             'data only (see camera_native_devfam). Segments: (start, length, kind, origin, step); kind "w"',
             'copies virtual-input / reply bytes (step +1 or -1), kind "c" writes the constant ``origin``.',
             '``fixed``: virtual-input offsets whose byte must keep the measured value (size words, zeroed',
             'pointer or buffer-length fields).', '"""', '', 'FUNCTIONS = {']
    for name in sorted(table):
        lines.append('    %r: %r,' % (name, table[name]))
    lines.extend(['}', ''])
    write_text_atomic(LAYOUTS, '\n'.join(lines))
    print('Written', LAYOUTS.name, '- %d functions' % len(table))
    return 0


def compare(args):
    """Native serializers / parsers against every sample of the fixture."""
    from localcamhub_app.cameras.hikvision import camera_native_devfam as native_devfam
    data = json.loads(Path(args.fixtures).read_text(encoding='utf-8')); bad = 0; total = 0
    for name, row in data['functions'].items():
        if row['result'] != 'verified':
            continue
        item = native_devfam.FUNCTIONS[name]
        for sample_row in row['request'].get('samples', []):
            if not isinstance(sample_row['sdk_hex'], str):
                continue
            total += 1
            got = native_devfam.build(item['request'], bytes.fromhex(sample_row['virtual_hex']))
            if got.hex() != sample_row['sdk_hex']:
                bad += 1; print('MISMATCH request', name, sample_row['input'])
    print('%d request samples, %d mismatches' % (total, bad))
    return 1 if bad else 0


if __name__ == '__main__':
    raise SystemExit(main())
