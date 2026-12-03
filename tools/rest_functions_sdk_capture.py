# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Capture the remaining serial, audio and backup-progress functions from the original SDK.

NOT part of the runtime package and never imported by it. Loopback bench only, by
construction (no relay option): the SDK talks to fake devices of tools/sdk_oracle.py on
127.0.0.1 with the synthetic login (section link_addr: on 127.0.0.2, still loopback, to
tell the local address from the remote one); every input and reply is synthetic; no
camera or other host is contacted.

    python tools/rest_functions_sdk_capture.py capture --sdk-dir <folder with HCNetSDK.dll> [--sdk-log-dir DIR] [--only a,b]

Writes test_rest_functions_sdk_fixtures.json (compared by test_native_rest_functions.py).
Each section runs in its own child process (an access violation or heap corruption in
the SDK costs that section only). Exit code 2 when the bench login fails; the fixture
is replaced only after every requested section completed (temporary file + rename).

Prototypes were found black-box (2026-11-27): every argument slot given a pointer to a
zeroed 64 KiB buffer, then slots replaced by small integers, sizes or NULL; the first
accepted shape is the one recorded here. Black-box only: no DLL code or data is read.
Recorded per request: command word, family word, header bytes 30:32, size and tail;
never the auth word, bytes 24:30 (client MAC) or login material.
"""
from __future__ import annotations
import argparse
import ctypes as C
import hashlib
import ipaddress
import json
import os
from pathlib import Path
import random
import socket
import struct
import subprocess
import sys
import threading
import time

ROOT = Path(__file__).resolve().parents[1]
for _path in (ROOT, ROOT / 'tools'):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))
import sdk_oracle as oracle  # noqa: E402

FIXTURE = ROOT / 'tests' / 'fixtures' / 'test_rest_functions_sdk_fixtures.json'
U64 = C.c_uint64
ACK = oracle.ACK
STATUS = {'s0': struct.pack('!4I', 16, 1, 0, 0), 's2': struct.pack('!4I', 16, 1, 2, 0), 's13': struct.pack('!4I', 16, 1, 13, 0)}


class Ctx:
    def __init__(self, sdk):
        self.sdk = sdk; self.keep = []

    def buf(self, size=65536, fill=0, data=b''):
        b = C.create_string_buffer(bytes([fill]) * size, size)
        if data:
            C.memmove(b, data, len(data))
        self.keep.append(b); return b

    @staticmethod
    def addr(b):
        return C.cast(b, C.c_void_p).value

    def call(self, name, args):
        function = getattr(self.sdk.lib, name); function.argtypes = [U64] * len(args); function.restype = C.c_int32
        try:
            result = function(*[a & 0xFFFFFFFFFFFFFFFF for a in args])
        except OSError as failure:  # access violation inside the SDK (caught by ctypes)
            return {'violation': str(failure)[:80]}
        return {'ret': int(result), 'err': self.sdk.last_error()}


def packets(device, commands=None):
    out = []
    for p in device.take():
        command = struct.unpack_from('!I', p, 12)[0]
        if command in (oracle.LOGIN, oracle.LOGOUT) or (commands and command not in commands):
            continue
        out.append({'command': command, 'family': struct.unpack_from('!I', p, 4)[0], 'size': len(p), 'bytes30_32': p[30:32].hex(), 'tail_hex': p[32:].hex()})
    return out


def frame_reply(name):
    if name == 'ack':
        return ACK
    if name in STATUS:
        return STATUS[name]
    if name.startswith('body'):
        size = int(name[4:]); return oracle.frame(1, 1, random.Random(size).randbytes(size))
    raise ValueError(name)


# ------------------------------------------------------------------ sections
def section_prototypes(ctx):
    """Accepted argument shapes (and the refused ones) for the five functions that faulted
    in the earlier capture."""
    shapes = {'all_pointers': ['uid'] + ['buf'] * 7, 'int_then_pointers': ['uid', 1] + ['buf'] * 6,
              'buf_size_buf_size': ['uid', 'buf', 4096, 'buf', 4096, 'buf', 'buf', 'buf'], 'all_null': ['uid'] + ['null'] * 7}
    out = {}
    for name in ('NET_DVR_GetTransparentParam', 'NET_DVR_SetTransparentParam', 'NET_DVR_VoiceRequest', 'NET_DVR_SetVoiceResponseCallBack',
                 'NET_DVR_SetTransparentDataCallBack'):
        rows = {}
        for label, shape in shapes.items():
            if label == 'int_then_pointers' and name in ('NET_DVR_GetTransparentParam', 'NET_DVR_VoiceRequest'):
                rows[label] = 'faults (the second argument is dereferenced): not called again'; continue
            if label == 'all_pointers' and name == 'NET_DVR_GetTransparentParam':
                rows[label] = 'faults (a pointer value used as the input size): not called again'; continue
            if label in ('all_pointers', 'int_then_pointers') and name == 'NET_DVR_SetTransparentParam':
                rows[label] = 'faults or error 41 (a pointer value used as the input size): not called again'; continue
            with oracle.FakeDevice() as device, ctx.sdk.login(device) as uid:
                device.take()
                args = [uid if a == 'uid' else (0 if a == 'null' else (ctx.addr(ctx.buf()) if a == 'buf' else a)) for a in shape]
                result = ctx.call(name, args); time.sleep(.3)
                result['requests'] = [dict(r, tail_hex=r['tail_hex'][:128]) for r in packets(device)]
            rows[label] = result
        out[name] = rows
    return out


def section_transparent(ctx):
    out = {'get': {}, 'set': {}}
    with oracle.FakeDevice() as device, ctx.sdk.login(device) as uid:
        for key, name, command in (('get', 'NET_DVR_GetTransparentParam', 0xff1111), ('set', 'NET_DVR_SetTransparentParam', 0xff2222)):
            rows = []
            for size in (0, 1, 16, 100, 4096, 70000):
                data = bytes((k * 7 + 3) & 255 for k in range(size)); ib = ctx.buf(max(size, 16) + 16, data=data)
                device.take(); device.default = ACK
                args = [uid, ctx.addr(ib), size] + ([ctx.addr(ctx.buf(4096)), 4096] if key == 'get' else [])
                result = ctx.call(name, args); time.sleep(.15)
                sent = packets(device, {command})
                rows.append({'in_size': size, 'result': result, 'requests': [dict(r, tail_equals_input=bytes.fromhex(r['tail_hex']) == data,
                                                                                  tail_hex=r['tail_hex'][:64]) for r in sent]})
            out[key]['input_sizes'] = rows
            replies = {}
            for label in ('ack', 'body8', 'body100', 'body4096', 'body5000', 's0', 's2', 's13', 'close'):
                device.handlers.clear(); device.default = ACK
                if label == 'close':
                    device.handlers[command] = lambda packet, d: None
                else:
                    device.default = frame_reply(label)
                ob = ctx.buf(8192, fill=0xEE)
                args = [uid, ctx.addr(ctx.buf(64)), 8] + ([ctx.addr(ob), 4096] if key == 'get' else [])
                result = ctx.call(name, args)
                if key == 'get':
                    body = random.Random(int(label[4:])).randbytes(int(label[4:])) if label.startswith('body') else b''
                    result['out_equals_body'] = ob.raw[:len(body)] == body
                    result['bytes_after_body_untouched'] = ob.raw[len(body):len(body) + 8] == b'\xee' * 8
                replies[label] = result
            device.handlers.clear(); device.default = ACK
            out[key]['replies'] = replies
            out[key]['bad_user'] = ctx.call(name, [uid + 5, ctx.addr(ctx.buf(64)), 8] + ([ctx.addr(ctx.buf(64)), 64] if key == 'get' else []))
        out['get']['out_size_vs_body'] = {}
        for out_size, n in ((16, 16), (16, 17), (100, 50), (8192, 8192), (16, 0)):
            ob = ctx.buf(16384, fill=0xEE); body = random.Random(n).randbytes(n)
            device.default = oracle.frame(1, 1, body) if n else ACK
            result = ctx.call('NET_DVR_GetTransparentParam', [uid, ctx.addr(ctx.buf(64)), 8, ctx.addr(ob), out_size])
            result['out_equals_body'] = ob.raw[:n] == body
            out['get']['out_size_vs_body']['%d/%d' % (out_size, n)] = result
        device.default = ACK
        out['get']['out_size_0'] = ctx.call('NET_DVR_GetTransparentParam', [uid, ctx.addr(ctx.buf(64)), 8, ctx.addr(ctx.buf(64)), 0])
        out['get']['null_out'] = ctx.call('NET_DVR_GetTransparentParam', [uid, ctx.addr(ctx.buf(64)), 8, 0, 64])
        out['set']['null_in'] = ctx.call('NET_DVR_SetTransparentParam', [uid, 0, 8])
    return out


def section_voice(ctx):
    out = {}
    with oracle.FakeDevice() as device, ctx.sdk.login(device) as uid:
        patterns = {'low': bytes(k & 255 for k in range(2048)), 'high': bytes(((k >> 8) + 0x5a) & 255 for k in range(2048)),
                    'random': random.Random(9).randbytes(2048), 'ones': b'\xff' * 2048}
        rows = {}
        for label, data in patterns.items():
            device.take(); result = ctx.call('NET_DVR_VoiceRequest', [uid, ctx.addr(ctx.buf(4096, data=data))]); time.sleep(.1)
            rows[label] = {'input_hex': data[:160].hex(), 'result': result, 'requests': packets(device, {0x111030})}
        out['patterns'] = rows
        sweep = {}
        for first in range(0, 256, 17):
            data = bytearray(random.Random(first).randbytes(1024)); data[0] = first
            device.take(); result = ctx.call('NET_DVR_VoiceRequest', [uid, ctx.addr(ctx.buf(4096, data=bytes(data)))]); time.sleep(.05)
            sweep[first] = {'input_hex': bytes(data[:160]).hex(), 'result': result, 'requests': packets(device, {0x111030})}
        out['first_byte_sweep'] = sweep
        replies = {}
        for label in ('ack', 'body8', 'body32', 's0', 's2', 's13', 'close'):
            device.handlers.clear(); device.default = ACK
            if label == 'close':
                device.handlers[0x111030] = lambda packet, d: None
            else:
                device.default = frame_reply(label)
            replies[label] = ctx.call('NET_DVR_VoiceRequest', [uid, ctx.addr(ctx.buf(4096))])
        device.handlers.clear(); device.default = ACK
        out['replies'] = replies
        out['null'] = ctx.call('NET_DVR_VoiceRequest', [uid, 0])
        connections = device.connections
        out['two_calls'] = [ctx.call('NET_DVR_VoiceRequest', [uid, ctx.addr(ctx.buf(4096))]) for _ in range(2)]
        out['connections_per_call'] = (device.connections - connections) / 2
    calls = []
    CB = C.WINFUNCTYPE(C.c_int32, *([U64] * 6)); callback = CB(lambda *a: calls.append(1) or 0)
    with oracle.FakeDevice() as device, ctx.sdk.login(device) as uid:
        out['SetVoiceResponseCallBack'] = {
            'set': ctx.call('NET_DVR_SetVoiceResponseCallBack', [uid, ctx.addr(callback), 0x77]),
            'set_null': ctx.call('NET_DVR_SetVoiceResponseCallBack', [uid, 0, 0]),
            'set_bad_user': ctx.call('NET_DVR_SetVoiceResponseCallBack', [uid + 9, ctx.addr(callback), 0])}
        ctx.call('NET_DVR_SetVoiceResponseCallBack', [uid, ctx.addr(callback), 0x77])
        ctx.call('NET_DVR_VoiceRequest', [uid, ctx.addr(ctx.buf(4096))]); time.sleep(1.0)
        out['SetVoiceResponseCallBack']['callbacks_after_request'] = len(calls)
        out['SetVoiceResponseCallBack']['requests'] = packets(device)
    return out


def section_transparent_callback(ctx):
    """SetTransparentDataCallBack refused with error 12 whatever handle was given."""
    CB = C.WINFUNCTYPE(C.c_int32, *([U64] * 6)); callback = CB(lambda *a: 0)
    V1 = C.WINFUNCTYPE(None, C.c_int32, C.c_void_p, C.c_uint32, C.c_uint32); v1 = V1(lambda *a: None)
    out = {}

    def keep(packet, device):
        return [ACK, 30.0]
    with oracle.FakeDevice({0x30600: keep}) as device, ctx.sdk.login(device) as uid:
        handles = {'login': uid, 'serial_rs485': ctx.call('NET_DVR_SerialStart', [uid, 2, ctx.addr(v1), 0]).get('ret'),
                   'voice_request_result': ctx.call('NET_DVR_VoiceRequest', [uid, ctx.addr(ctx.buf(4096))]).get('ret')}
        for label, handle in handles.items():
            out[label] = {'handle': handle,
                          '(handle, cb, user)': ctx.call('NET_DVR_SetTransparentDataCallBack', [handle, ctx.addr(callback), 0x55]),
                          '(login, handle, cb, user)': ctx.call('NET_DVR_SetTransparentDataCallBack', [uid, handle, ctx.addr(callback), 0x55]),
                          '(handle, 1, cb, user)': ctx.call('NET_DVR_SetTransparentDataCallBack', [handle, 1, ctx.addr(callback), 0x55])}
        out['no_arguments'] = ctx.call('NET_DVR_SetTransparentDataCallBack', [])
    return out


BACKUP_FRAMES = {
    'sequence': [struct.pack('!2I', 8, v) for v in (1, 2, 50, 99, 100, 101, 200, 400)],
    'extra_words': [struct.pack('!3I', 12, 50, 7), struct.pack('!4I', 16, 60, 7, 9)],
    'little_endian': [struct.pack('<2I', 8, 50)],
    'payload_5000': [struct.pack('!2I', 8 + 5000, 60) + bytes(5000)],
    'silent': [],
    'closed': [],
}


def section_backup_progress(ctx):
    import fn_preview_alarm_sdk_capture as raw  # fake device whose handlers own the connection
    out = {}
    for label, frames in BACKUP_FRAMES.items():
        def on_open(conn, packet, device, frames=frames, label=label):
            conn.sendall(ACK)
            for item in frames:
                time.sleep(.35); conn.sendall(item)
            if label == 'closed':
                time.sleep(.5); return False  # the device closes the connection
            device.keep_reading(conn); return False
        with raw.Device({0x1110e1: on_open}) as device, ctx.sdk.login(device) as uid:
            opened = ctx.call('NET_DVR_BackupByTime', [uid, ctx.addr(ctx.buf(4096))]); handle = opened.get('ret', -1)
            states = []
            for _ in range(max(2, len(frames)) * 2 + 3):
                state = ctx.buf(16, fill=0xEE); result = ctx.call('NET_DVR_GetBackupProgress', [handle, ctx.addr(state)])
                states.append([result.get('ret'), result.get('err'), struct.unpack_from('<I', state.raw)[0], state.raw[4:8] == b'\xee' * 4])
                time.sleep(.175)
            device.take()
            stop = ctx.call('NET_DVR_StopBackup', [handle]); again = ctx.call('NET_DVR_StopBackup', [handle]); time.sleep(.2)
            out[label] = {'frames_hex': [f.hex() if len(f) <= 64 else f[:16].hex() + '...len%d' % len(f) for f in frames], 'open': opened,
                          'states': states, 'stop': stop, 'stop_again': again, 'requests_after_open': packets(device),
                          'progress_unknown_handle': ctx.call('NET_DVR_GetBackupProgress', [handle + 9, ctx.addr(ctx.buf(16))])}
    return out


LOC_NAMES = {'empty': b'', 'short': b'ch01_00000001', 'typical': b'ch01_02010000000000100', 'n99': b'a' * 99, 'n100': b'b' * 100,
             'n127': b'c' * 127, 'n128': b'd' * 128, 'n200': b'e' * 200, 'n255': b'f' * 255, 'n256': b'g' * 256, 'n1000': b'h' * 1000,
             'high_bytes': bytes(range(0x80, 0x100)) + b'x'}
LOC_REPLIES = ('ack', 'body8', 's0', 's2', 's13', 'close')


def section_locdisplay(ctx):
    """Device local-output playback: PlayBackByNameLocDisplay(user, name), StopLocDisplayPlay(user);
    PlayBackByTimeLocDisplay / PlayControlLocDisplay with the shapes tried."""
    out = {'by_name': {}, 'stop': {}}
    commands = {0x30301, 0x3030b}
    with oracle.FakeDevice() as device, ctx.sdk.login(device) as uid:
        names = {}
        for label, name in LOC_NAMES.items():
            device.take(); device.default = ACK
            result = ctx.call('NET_DVR_PlayBackByNameLocDisplay', [uid, ctx.addr(ctx.buf(4096, data=name + b'\0'))]); time.sleep(.1)
            sent = packets(device)
            names[label] = {'name_hex': name.hex() if len(name) <= 64 else 'len%d' % len(name), 'result': result,
                            'requests': [dict(r, tail_equals_name=bytes.fromhex(r['tail_hex']) == name,
                                              tail_hex=r['tail_hex'][:96], tail_len=len(r['tail_hex']) // 2) for r in sent]}
        out['by_name']['names'] = names
        # no NUL inside 4096 bytes: how far the SDK reads
        device.take(); unterminated = ctx.buf(8192, fill=0x41)
        result = ctx.call('NET_DVR_PlayBackByNameLocDisplay', [uid, ctx.addr(unterminated)]); time.sleep(.1)
        sent = packets(device)
        out['by_name']['unterminated'] = {'result': result, 'tail_lens': [len(r['tail_hex']) // 2 for r in sent],
                                          'commands': [r['command'] for r in sent]}
        for key, function, args_of in (('by_name', 'NET_DVR_PlayBackByNameLocDisplay', lambda u: [u, ctx.addr(ctx.buf(64, data=b'ch01\0'))]),
                                       ('stop', 'NET_DVR_StopLocDisplayPlay', lambda u: [u])):
            replies = {}
            for label in LOC_REPLIES:
                device.handlers.clear(); device.default = ACK; device.take()
                if label == 'close':
                    for command in commands:
                        device.handlers[command] = lambda packet, d: None
                else:
                    device.default = frame_reply(label)
                result = ctx.call(function, args_of(uid)); time.sleep(.1)
                result['requests'] = packets(device)
                replies[label] = result
            device.handlers.clear(); device.default = ACK
            out[key]['replies'] = replies
            out[key]['bad_user'] = ctx.call(function, args_of(uid + 7))
            connections = device.connections
            out[key]['two_calls'] = [ctx.call(function, args_of(uid)) for _ in range(2)]
            out[key]['connections_per_call'] = (device.connections - connections) / 2
            device.take()
        out['by_name']['null_name'] = ctx.call('NET_DVR_PlayBackByNameLocDisplay', [uid, 0])
        out['stop']['extra_arguments'] = ctx.call('NET_DVR_StopLocDisplayPlay', [uid, 1, 2, 3]); time.sleep(.1)
        out['stop']['extra_arguments']['requests'] = packets(device)
        # The two functions that never sent anything: every shape tried, results only.
        time_struct = struct.pack('<6I', 2026, 11, 27, 10, 0, 0); later = struct.pack('<6I', 2026, 11, 27, 11, 0, 0)
        shapes = {
            'NET_DVR_PlayBackByTimeLocDisplay': {
                '(user, channel, start, stop)': lambda u: [u, 1, ctx.addr(ctx.buf(64, data=time_struct)), ctx.addr(ctx.buf(64, data=later))],
                '(user, channel 33, start, stop)': lambda u: [u, 33, ctx.addr(ctx.buf(64, data=time_struct)), ctx.addr(ctx.buf(64, data=later))],
                '(user, struct zero)': lambda u: [u, ctx.addr(ctx.buf(4096))],
                '(user, struct 0x01 fill)': lambda u: [u, ctx.addr(ctx.buf(4096, fill=1))],
                '(user, struct cond)': lambda u: [u, ctx.addr(ctx.buf(4096, data=struct.pack('<I', 1) + time_struct + later))],
                '(user, null)': lambda u: [u, 0]},
            'NET_DVR_PlayControlLocDisplay': {
                '(user, code %d)' % code: (lambda u, code=code: [u, code]) for code in (0, 1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 13, 14, 15, 16, 32, 100)}}
        shapes['NET_DVR_PlayControlLocDisplay'].update({
            '(user, code 1, in, out)': lambda u: [u, 1, ctx.addr(ctx.buf(64)), ctx.addr(ctx.buf(64))],
            '(user, struct)': lambda u: [u, ctx.addr(ctx.buf(4096, fill=1))]})
        for function, table in shapes.items():
            rows = {}
            for label, args_of in table.items():
                device.take(); result = ctx.call(function, args_of(uid)); time.sleep(.05)
                result['requests'] = packets(device); rows[label] = result
            out[function] = rows
        for code in range(0, 21):
            device.take(); result = ctx.call('NET_DVR_PlayControlLocDisplay', [uid, code, 1, 0, 0]); time.sleep(.05)
            result['requests'] = packets(device); out['NET_DVR_PlayControlLocDisplay']['(user, code %d, value 1)' % code] = result
        scan = {}
        for code in list(range(0, 256)) + [0x100, 0x105, 0x10005, 0x7fffffff, 0x80000005, 0xffffffff]:
            device.take(); result = ctx.call('NET_DVR_PlayControlLocDisplay', [uid, code]); time.sleep(.03)
            scan[str(code)] = [result['ret'], result['err'], [[r['command'], r['tail_hex']] for r in packets(device)]]
        out['NET_DVR_PlayControlLocDisplay']['code_scan'] = scan

        def times(*words):
            return ctx.addr(ctx.buf(64, data=struct.pack('<6I', *words)))
        validity = {
            'channel 0': lambda u: [u, 0, times(2026, 11, 27, 10, 0, 0), times(2026, 11, 27, 11, 0, 0)],
            'channel 0x10000': lambda u: [u, 0x10000, times(2026, 11, 27, 10, 0, 0), times(2026, 11, 27, 11, 0, 0)],
            'start after stop': lambda u: [u, 1, times(2026, 11, 27, 12, 0, 0), times(2026, 11, 27, 11, 0, 0)],
            'start equals stop': lambda u: [u, 1, times(2026, 11, 27, 11, 0, 0), times(2026, 11, 27, 11, 0, 0)],
            'month 13': lambda u: [u, 1, times(2026, 13, 27, 10, 0, 0), times(2026, 13, 27, 11, 0, 0)],
            'day 32': lambda u: [u, 1, times(2026, 11, 32, 10, 0, 0), times(2026, 11, 32, 11, 0, 0)],
            'hour 24': lambda u: [u, 1, times(2026, 11, 27, 24, 0, 0), times(2026, 11, 28, 1, 0, 0)],
            'year 1999': lambda u: [u, 1, times(1999, 1, 1, 0, 0, 0), times(1999, 1, 1, 1, 0, 0)],
            'year 2100': lambda u: [u, 1, times(2100, 1, 1, 0, 0, 0), times(2100, 1, 1, 1, 0, 0)],
            'all words random': lambda u: [u, 0x01020304, times(0x11121314, 0x21222324, 0x31323334, 0x41424344, 0x51525354, 0x61626364),
                                           times(0x71727374, 0x81828384, 0x91929394, 0xa1a2a3a4, 0xb1b2b3b4, 0xc1c2c3c4)],
            'february 30': lambda u: [u, 1, times(2026, 2, 30, 10, 0, 0), times(2026, 2, 30, 11, 0, 0)],
            'april 31': lambda u: [u, 1, times(2026, 4, 31, 10, 0, 0), times(2026, 4, 31, 11, 0, 0)],
            'day 31': lambda u: [u, 1, times(2026, 11, 31, 10, 0, 0), times(2026, 11, 31, 11, 0, 0)],
            'day 0': lambda u: [u, 1, times(2026, 11, 0, 10, 0, 0), times(2026, 11, 1, 11, 0, 0)],
            'month 0': lambda u: [u, 1, times(2026, 0, 1, 10, 0, 0), times(2026, 1, 1, 11, 0, 0)],
            'hour 25': lambda u: [u, 1, times(2026, 11, 27, 25, 0, 0), times(2026, 11, 28, 1, 0, 0)],
            'hour 255': lambda u: [u, 1, times(2026, 11, 27, 255, 0, 0), times(2026, 11, 28, 1, 0, 0)],
            'minute 60': lambda u: [u, 1, times(2026, 11, 27, 10, 60, 0), times(2026, 11, 27, 11, 0, 0)],
            'second 60': lambda u: [u, 1, times(2026, 11, 27, 10, 0, 60), times(2026, 11, 27, 11, 0, 0)],
            'minute 99 second 99': lambda u: [u, 1, times(2026, 11, 27, 10, 99, 99), times(2026, 11, 27, 11, 0, 0)],
            'year 0': lambda u: [u, 1, times(0, 1, 1, 0, 0, 0), times(0, 1, 1, 1, 0, 0)],
            'year 1969': lambda u: [u, 1, times(1969, 1, 1, 0, 0, 0), times(1969, 1, 1, 1, 0, 0)],
            'year 1970': lambda u: [u, 1, times(1970, 1, 1, 0, 0, 0), times(1970, 1, 1, 1, 0, 0)],
            'year 2037': lambda u: [u, 1, times(2037, 1, 1, 0, 0, 0), times(2037, 1, 1, 1, 0, 0)],
            'year 2038': lambda u: [u, 1, times(2038, 1, 1, 0, 0, 0), times(2038, 1, 1, 1, 0, 0)],
            'year 9999': lambda u: [u, 1, times(9999, 1, 1, 0, 0, 0), times(9999, 1, 1, 1, 0, 0)],
            'year 10000': lambda u: [u, 1, times(10000, 1, 1, 0, 0, 0), times(10000, 1, 1, 1, 0, 0)],
            'year 65536': lambda u: [u, 1, times(65536, 1, 1, 0, 0, 0), times(65536, 1, 1, 1, 0, 0)],
            'order: start one second earlier': lambda u: [u, 1, times(2026, 11, 27, 10, 59, 59), times(2026, 11, 27, 11, 0, 0)],
            'order: start one second later': lambda u: [u, 1, times(2026, 11, 27, 11, 0, 1), times(2026, 11, 27, 11, 0, 0)],
            'order: previous day later hour': lambda u: [u, 1, times(2026, 11, 26, 23, 0, 0), times(2026, 11, 27, 0, 0, 0)],
            'order: previous year later month': lambda u: [u, 1, times(2025, 12, 31, 0, 0, 0), times(2026, 1, 1, 0, 0, 0)],
            'order: hour 24 then next day 00': lambda u: [u, 1, times(2026, 11, 27, 24, 0, 0), times(2026, 11, 28, 0, 0, 0)],
            'order: minute 99 then next hour': lambda u: [u, 1, times(2026, 11, 27, 10, 99, 0), times(2026, 11, 27, 11, 0, 0)],
            'order: spans a year boundary': lambda u: [u, 1, times(2026, 12, 31, 23, 0, 0), times(2027, 1, 1, 1, 0, 0)],
            'order: 24:30 then next day 00:10': lambda u: [u, 1, times(2026, 11, 27, 24, 30, 0), times(2026, 11, 28, 0, 10, 0)],
            'february 29 2024': lambda u: [u, 1, times(2024, 2, 29, 10, 0, 0), times(2024, 2, 29, 11, 0, 0)],
            'february 29 2026': lambda u: [u, 1, times(2026, 2, 29, 10, 0, 0), times(2026, 2, 29, 11, 0, 0)],
            'february 29 2000': lambda u: [u, 1, times(2000, 2, 29, 10, 0, 0), times(2000, 2, 29, 11, 0, 0)],
            'february 29 2100': lambda u: [u, 1, times(2100, 2, 29, 10, 0, 0), times(2100, 2, 29, 11, 0, 0)],
            'null start': lambda u: [u, 1, 0, times(2026, 11, 27, 11, 0, 0)],
            'null stop': lambda u: [u, 1, times(2026, 11, 27, 10, 0, 0), 0]}
        rows = {}
        for label, args_of in validity.items():
            device.take(); result = ctx.call('NET_DVR_PlayBackByTimeLocDisplay', args_of(uid)); time.sleep(.05)
            result['requests'] = packets(device); rows[label] = result
        out['by_time'] = {'validity': rows}
        for key, function, args_of in (('by_time', 'NET_DVR_PlayBackByTimeLocDisplay',
                                        lambda u: [u, 2, times(2026, 11, 27, 10, 0, 0), times(2026, 11, 27, 11, 0, 0)]),
                                       ('control', 'NET_DVR_PlayControlLocDisplay', lambda u: [u, 5])):
            replies = {}
            for label in LOC_REPLIES:
                device.handlers.clear(); device.default = ACK; device.take()
                if label == 'close':
                    for command in (0x30301, 0x30303, 0x30304, 0x30305, 0x30306):
                        device.handlers[command] = lambda packet, d: None
                else:
                    device.default = frame_reply(label)
                result = ctx.call(function, args_of(uid)); time.sleep(.1)
                result['requests'] = packets(device)
                replies[label] = result
            device.handlers.clear(); device.default = ACK
            out.setdefault(key, {})['replies'] = replies
            out[key]['bad_user'] = ctx.call(function, args_of(uid + 7))
        device.take()
        out['NET_DVR_PlayControlLocDisplay']['(user, code 1) after a by-name start'] = (
            ctx.call('NET_DVR_PlayBackByNameLocDisplay', [uid, ctx.addr(ctx.buf(64, data=b'ch01\0'))]),
            ctx.call('NET_DVR_PlayControlLocDisplay', [uid, 1]))
        time.sleep(.1); out['NET_DVR_PlayControlLocDisplay']['requests_after_start'] = [r['command'] for r in packets(device)]
    return out


def section_response_callbacks(ctx):
    """SetPreviewResponseCallBack / SetPlaybackResponseCallBack: return values for any
    arguments, then whether the callback is ever called after an accepted PreviewRequest /
    PlaybackRequest (same accepted inputs as tools/devfam_functions_sdk_capture.py)."""
    out = {}
    calls = []
    CB = C.WINFUNCTYPE(C.c_int32, *([U64] * 6)); callback = CB(lambda *a: calls.append(1) or 0)
    playback = bytearray(b'\x01' * 1024); playback[0] = 1

    def keep_open(packet, device):
        return [ACK, 3.0]
    requests = {'NET_DVR_SetPreviewResponseCallBack': ('NET_DVR_PreviewRequest', 0x30000,
                                                       lambda u: [u, 1, ctx.addr(ctx.buf(1024))] + [ctx.addr(ctx.buf(4096)) for _ in range(5)]),
                'NET_DVR_SetPlaybackResponseCallBack': ('NET_DVR_PlaybackRequest', 0x30101, lambda u: [u, ctx.addr(ctx.buf(1024, data=bytes(playback)))])}
    for setter, (request, command, args_of) in requests.items():
        with oracle.FakeDevice({command: keep_open}) as device, ctx.sdk.login(device) as uid:
            rows = {'(user, cb, user data)': ctx.call(setter, [uid, ctx.addr(callback), 0x77]),
                    '(user, null, 0)': ctx.call(setter, [uid, 0, 0]),
                    '(unknown user, cb, 0)': ctx.call(setter, [uid + 9, ctx.addr(callback), 0]),
                    '(-1, cb, 0)': ctx.call(setter, [0xFFFFFFFF, ctx.addr(callback), 0]),
                    'no arguments': ctx.call(setter, [])}
            ctx.call(setter, [uid, ctx.addr(callback), 0x77]); device.take(); del calls[:]
            opened = ctx.call(request, args_of(uid)); time.sleep(1.5)
            rows['request_after_set'] = opened
            rows['request_commands'] = [r['command'] for r in packets(device)]
            rows['callbacks_after_request'] = len(calls)
            handle = opened.get('ret', -1)
            if handle >= 0:
                rows['set_on_request_handle'] = ctx.call(setter, [handle, ctx.addr(callback), 0x77]); time.sleep(1.0)
                rows['callbacks_after_handle_set'] = len(calls)
                for closer in ('NET_DVR_StopRealPlay', 'NET_DVR_StopPlayBack'):
                    rows['close_%s' % closer] = ctx.call(closer, [handle])
            rows['sent_by_setters'] = [r['command'] for r in packets(device)]
            out[setter] = rows
    return out


PASSIVE = {  # name, wire command, request builder, offset of the client tick in the request packet
    'NET_DVR_PreviewRequest': (0x30000, 30 + 46),
    'NET_DVR_PlaybackRequest:1': (0x30101, 30 + 130),
    'NET_DVR_PlaybackRequest:2': (0x30102, 30 + 82),
}


def _listening(kind):
    text = subprocess.run(['netstat', '-ano', '-p', kind], capture_output=True, text=True).stdout
    pid = str(os.getpid())
    return sorted({line.split()[1] for line in text.splitlines() if line.split() and line.split()[-1] == pid
                   and (kind == 'UDP' or 'LISTEN' in line)})


def section_passive_requests(ctx):
    """PreviewRequest / PlaybackRequest after the positive ACK: connection lifetime, sockets
    the SDK opens, where the client tick (the request token) is written, reply outcomes.
    Same accepted inputs as tools/devfam_functions_sdk_capture.py. NULL output pointers make
    PreviewRequest fault: not called."""
    import fn_preview_alarm_sdk_capture as raw
    out = {}
    for name, (command, tick_at) in PASSIVE.items():
        form = int(name.split(':')[1]) if ':' in name else 0
        row = {}
        events = []

        def after_ack(conn, packet, device, events=events):
            conn.sendall(ACK); t0 = time.monotonic(); conn.settimeout(6)
            try:
                while True:
                    data = conn.recv(4096)
                    if not data:
                        events.append(['sdk_closed', round(time.monotonic() - t0, 2)]); return False
                    events.append(['sdk_sent', len(data)])
            except socket_timeout():
                events.append(['still_open_after_6s']); return False
            except OSError:
                events.append(['sdk_reset', round(time.monotonic() - t0, 2)]); return False

        def args_of(uid, outputs, request):
            if form:
                return [uid, ctx.addr(request)]
            return [uid, 1, ctx.addr(request)] + [ctx.addr(o) for o in outputs]
        with raw.Device({command: after_ack}) as device, ctx.sdk.login(device) as uid:
            tcp, udp = _listening('TCP'), _listening('UDP')
            device.take()
            outputs = [ctx.buf(4096, fill=0xEE) for _ in range(5)]
            request = ctx.buf(1024, fill=form) if form else ctx.buf(1024)
            if form:
                C.memset(request, form, 1)
            before = request.raw
            result = ctx.call(name.split(':')[0], args_of(uid, outputs, request)); time.sleep(1.0)
            sent = [p for p in device.take() if struct.unpack_from('!I', p, 12)[0] == command]
            row['result'] = result
            row['after_ack'] = list(events)
            row['new_tcp_listen'] = sorted(set(_listening('TCP')) - set(tcp)); row['new_udp'] = sorted(set(_listening('UDP')) - set(udp))
            tick = sent[0][tick_at:tick_at + 4] if sent else b''
            row['request_tick_be_hex'] = tick.hex()
            if form:
                changed = [k for k in range(1024) if request.raw[k] != before[k]]
                row['request_bytes_changed'] = changed
                row['request_252_le_equals_tick'] = request.raw[252:256] == tick[::-1]
            else:
                written = [[index, k] for index, o in enumerate(outputs) for k in range(4096) if o.raw[k] != 0xEE]
                row['output_bytes_written'] = written
                row['output0_148_le_equals_tick'] = outputs[0].raw[148:152] == tick[::-1]
        replies = {}
        for label in ('ack', 'body8', 's0', 's2', 's13', 'close'):
            def handler(conn, packet, device, label=label):
                if label != 'close':
                    conn.sendall(frame_reply(label))
                return False
            with raw.Device({command: handler}) as device, ctx.sdk.login(device) as uid:
                outputs = [ctx.buf(4096, fill=0xEE) for _ in range(5)]
                request = ctx.buf(1024, fill=form) if form else ctx.buf(1024)
                result = ctx.call(name.split(':')[0], args_of(uid, outputs, request)); time.sleep(.1)
                result['requests'] = len([p for p in device.take() if struct.unpack_from('!I', p, 12)[0] == command])
                result['token_written'] = (request.raw[252:256] != bytes([form]) * 4) if form else (outputs[0].raw[148:152] != b'\xee' * 4)
                replies[label] = result
        row['replies'] = replies
        out[name] = row
    return out


def socket_timeout():
    import socket
    return socket.timeout


RTSP_SSRCS = (0x11223344, 0x55667788)


def section_rtsp_data_plane(ctx):
    """dwLinkMode 4 (RTP over RTSP) data plane: which SETUP transport the SDK follows, what it
    writes on the data connection, and whether any framing of synthetic RTP (MPEG-PS packs or
    H.264 NAL units) reaches the data, standard or late callbacks. Loopback only; UDP only
    to 127.0.0.1."""
    import base64
    import socket
    import fn_preview_alarm_sdk_capture as raw
    import preview_sdk_capture as pc
    preview = pc.Bench(ctx.sdk)
    crlf = '\r\n'
    sps, pps = bytes.fromhex('6742c00ada79'), bytes.fromhex('68ce3880')  # synthetic 16x16 baseline parameter sets
    idr = bytes.fromhex('6588840021') + bytes(range(1, 40))
    imkh = b'IMKH' + bytes.fromhex('0101000002000100000000') + bytes(25)  # version 0x101, PS, H.264 (synthetic)

    def sdp(payload):
        lines = ['v=0', 'o=- 1 0 IN IP4 0.0.0.0', 's=Synthetic Media Server', 'e=NONE', 'c=IN IP4 0.0.0.0', 't=0 0', 'a=control:*',
                 'a=range:npt=now-', 'm=video 0 RTP/AVP 96', 'a=rtpmap:96 H264/90000']
        if payload == 'h264':
            lines.append('a=fmtp:96 packetization-mode=1;sprop-parameter-sets=%s,%s' % (base64.b64encode(sps).decode(), base64.b64encode(pps).decode()))
        lines += ['a=control:trackID=1', 'a=Media_header:MEDIAINFO=%s;' % (imkh if payload == 'h264' else pc.IMKH).hex().upper(), 'a=appversion:1.0']
        return crlf.join(lines) + crlf

    def packets(payload, ssrc):
        if payload == 'ps':
            return [struct.pack('!BBHII', 0x80, 0xE0, seq, seq * 3600, ssrc) + pc.PS_PACK for seq in range(1, 9)]
        out = []; seq = 1
        for frame in range(12):
            nals = [sps, pps, idr] if frame % 4 == 0 else [bytes.fromhex('4188') + bytes(range(1, 30))]
            for k, nal in enumerate(nals):
                out.append(struct.pack('!BBHII', 0x80, (0x80 if k == len(nals) - 1 else 0) | 96, seq, frame * 3600, ssrc) + nal); seq += 1
        return out

    def framed(payload, framing, ssrc):
        items = packets(payload, ssrc)
        return {'dollar': [b'$\x00' + struct.pack('!H', len(p)) + p for p in items], 'len16': [struct.pack('!H', len(p)) + p for p in items],
                'len32': [struct.pack('!I', len(p)) + p for p in items], 'raw': items,
                'imkh_ps': [pc.IMKH] + [pc.PS_PACK] * 8}[framing]

    class Server:
        def __init__(self, serve):
            self.sock = socket.socket(); self.sock.bind((oracle.LOOPBACK, 0)); self.sock.listen(4); self.port = self.sock.getsockname()[1]
            self.serve = serve; threading.Thread(target=self.accept, daemon=True).start()

        def accept(self):
            while True:
                try:
                    conn, address = self.sock.accept()
                except OSError:
                    return
                if address[0] == oracle.LOOPBACK:
                    threading.Thread(target=self.serve, args=(conn,), daemon=True).start()

        def close(self):
            self.sock.close()

    def run(transport, payload, framing, ssrc, where):
        methods, data_log, state = [], [], {}

        def data_serve(conn):
            conn.settimeout(6)
            try:
                data_log.append('connect'); state['data_first_hex'] = conn.recv(64).hex()
                if where == 'data_ack':
                    conn.sendall(ACK)
                if where == 'data_late':
                    time.sleep(1.2)
                if where.startswith('data'):
                    for item in framed(payload, framing, ssrc):
                        conn.sendall(item); time.sleep(.08)
                while conn.recv(64):
                    pass
                data_log.append('closed')
            except OSError:
                data_log.append('error')
        data = Server(data_serve)

        def serve(conn):
            conn.settimeout(6); buffer = b''
            try:
                while True:
                    chunk = conn.recv(65536)
                    if not chunk:
                        return
                    buffer += chunk
                    while b'\r\n\r\n' in buffer:
                        head, buffer = buffer.split(b'\r\n\r\n', 1); text = head.decode('latin1'); method = text.split(' ', 1)[0]
                        methods.append(method); url = text.split(' ')[1].rstrip('/') + '/'
                        lines = text.split(crlf)
                        cseq = next((l.split(':', 1)[1].strip() for l in lines if l.lower().startswith('cseq')), '0')
                        if method == 'DESCRIBE':
                            body = sdp(payload)
                            reply = 'RTSP/1.0 200 OK\r\nCSeq: %s\r\nContent-Type: application/sdp\r\nContent-Base: %s\r\nContent-Length: %d\r\n\r\n%s' % (cseq, url, len(body), body)
                        elif method == 'SETUP':
                            transport_line = next((l for l in lines if l.lower().startswith('transport')), '')
                            import re
                            state['client_transport'] = re.sub(r'client_port=\d+-\d+', 'client_port=N-N+1', transport_line.split(':', 1)[-1])
                            if 'client_port=' in transport_line:
                                state['client_port'] = int(transport_line.split('client_port=')[1].split('-')[0])
                            reply = 'RTSP/1.0 200 OK\r\nCSeq: %s\r\nSession: 12345678;timeout=60\r\nTransport: %s\r\n\r\n' % (cseq, transport % {'port': data.port})
                        elif method == 'PLAY':
                            reply = 'RTSP/1.0 200 OK\r\nCSeq: %s\r\nSession: 12345678\r\nRTP-Info: url=%strackID=1;seq=1;rtptime=0\r\n\r\n' % (cseq, url)
                        else:
                            reply = 'RTSP/1.0 200 OK\r\nCSeq: %s\r\nSession: 12345678\r\n\r\n' % cseq
                        conn.sendall(reply.encode())
                        if method == 'PLAY' and where == 'udp':
                            state['sdk_udp_bound'] = len(_listening('UDP'))
                            sender = socket.socket(socket.AF_INET, socket.SOCK_DGRAM); sender.bind((oracle.LOOPBACK, data.port))
                            for item in packets(payload, ssrc):
                                time.sleep(.08); sender.sendto(item, (oracle.LOOPBACK, state['client_port']))
                            sender.close()
                        if method == 'PLAY' and where == 'control':
                            for item in framed(payload, framing, ssrc):
                                time.sleep(.08); conn.sendall(item)
            except OSError:
                pass
        server = Server(serve)
        seen = []

        @pc.REALDATA
        def on_data(handle, kind, buffer, size, user):
            seen.append(('data', kind))

        @pc.REALDATA
        def on_standard(handle, kind, buffer, size, user):
            seen.append(('standard', kind))

        def port_reply(conn, packet, device):
            conn.sendall(oracle.frame(1, 1, struct.pack('!IH', 60, server.port) + bytes(54)))
        with raw.Device({0x20c04: port_reply}) as device, ctx.sdk.login(device) as uid:
            handle = preview.real_play(uid, C.byref(pc.preview_info(link=4)), on_data, None)
            error = ctx.sdk.last_error() if handle < 0 else 0
            if handle >= 0:
                standard = ctx.sdk.fn('NET_DVR_SetStandardDataCallBack', [C.c_int32, pc.REALDATA, C.c_uint32], C.c_int32)
                late = ctx.sdk.fn('NET_DVR_SetRealDataCallBack', [C.c_int32, pc.REALDATA, C.c_uint32], C.c_int32)
                state['standard_set'] = [standard(handle, on_standard, 0), ctx.sdk.last_error()]
                state['late_set'] = [late(handle, on_data, 0), ctx.sdk.last_error()]
                time.sleep(3.0); preview.stop(handle); time.sleep(.4)
        server.close(); data.close()
        state.pop('client_port', None)
        return {'handle_ok': handle >= 0, 'sdk_error': error, 'rtsp_methods': methods, 'data_connection': data_log,
                'callbacks': len(seen), **state}

    sp = 'RTP/AVP/TCP;unicast;server_port=%(port)d-%(port)d;ssrc='
    cases = {}
    for payload in ('ps', 'h264'):
        for framing in ('dollar', 'len16', 'len32', 'raw', 'imkh_ps'):
            for ssrc in RTSP_SSRCS:
                cases['data/%s/%s/%x' % (payload, framing, ssrc)] = (sp + '%x' % ssrc, payload, framing, ssrc, 'data')
            cases['data_ack/%s/%s' % (payload, framing)] = (sp + '11223344', payload, framing, 0x11223344, 'data_ack')
            cases['data_late/%s/%s' % (payload, framing)] = (sp + '11223344', payload, framing, 0x11223344, 'data_late')
        cases['udp/%s' % payload] = ('RTP/AVP;unicast;server_port=%(port)d-%(port)d;ssrc=11223344', payload, 'raw', 0x11223344, 'udp')
        cases['control_interleaved/%s' % payload] = ('RTP/AVP/TCP;unicast;interleaved=0-1;ssrc=11223344', payload, 'dollar', 0x11223344, 'control')
    return {label: run(*case) for label, case in cases.items()}


RENDER_CALLS = (  # (label, function, argument builder(handle, ctx) -> list); outputs are 0xEE-filled buffers
    ('GetRealPlayerIndex', 'NET_DVR_GetRealPlayerIndex', lambda h, x: [h]),
    ('GetPlayBackPlayerIndex', 'NET_DVR_GetPlayBackPlayerIndex', lambda h, x: [h]),
    ('GetRealPlayOsdTime', 'NET_DVR_GetRealPlayOsdTime', lambda h, x: [h, x.out('osd')]),
    ('GetPlayBackOsdTime', 'NET_DVR_GetPlayBackOsdTime', lambda h, x: [h, x.out('osd')]),
    ('RefreshPlay', 'NET_DVR_RefreshPlay', lambda h, x: [h]),
    ('RealPlaySurfaceChanged(h, 0)', 'NET_DVR_RealPlaySurfaceChanged', lambda h, x: [h, 0]),
    ('RealPlaySurfaceChanged(h, wnd)', 'NET_DVR_RealPlaySurfaceChanged', lambda h, x: [h, x.window]),
    ('PlayBackSurfaceChanged(h, 0)', 'NET_DVR_PlayBackSurfaceChanged', lambda h, x: [h, 0]),
    ('PlayBackSurfaceChanged(h, wnd)', 'NET_DVR_PlayBackSurfaceChanged', lambda h, x: [h, x.window]),
    ('RenderPrivateData(h, 1, 1)', 'NET_DVR_RenderPrivateData', lambda h, x: [h, 1, 1]),
    ('RenderPrivateData(h, 2, 0)', 'NET_DVR_RenderPrivateData', lambda h, x: [h, 2, 0]),
    ('RenderPrivateData(h, 0x10, 1)', 'NET_DVR_RenderPrivateData', lambda h, x: [h, 0x10, 1]),
    ('RenderPrivateDataEx(h, 1, 1, 1)', 'NET_DVR_RenderPrivateDataEx', lambda h, x: [h, 1, 1, 1]),
    ('RenderPrivateDataEx(h, 2, 0, 0)', 'NET_DVR_RenderPrivateDataEx', lambda h, x: [h, 2, 0, 0]),
)


def _hidden_window():
    """A hidden local STATIC window (never shown) for the windowed comparison."""
    user32 = C.windll.user32
    user32.CreateWindowExW.restype = C.c_void_p
    user32.CreateWindowExW.argtypes = [C.c_uint32, C.c_wchar_p, C.c_wchar_p, C.c_uint32, C.c_int, C.c_int, C.c_int, C.c_int,
                                       C.c_void_p, C.c_void_p, C.c_void_p, C.c_void_p]
    return user32.CreateWindowExW(0, 'STATIC', 'bench', 0, 0, 0, 64, 64, None, None, None, None) or 0


def section_client_render_windowless(ctx):
    """The nine client-render calls on a TCP preview handle and on a playback handle, both
    without a play window (the native situation) and with a hidden local window; plus an
    unknown handle. The synthetic stream is the IMKH header and MPEG-PS packs of
    tools/preview_sdk_capture.py (playback: header block 19 and media blocks 20)."""
    import preview_sdk_capture as pc
    import playback_sdk_capture as ps
    from localcamhub_app.cameras.hikvision import camera_native_playback as wire
    preview = pc.Bench(ctx.sdk)
    window = _hidden_window()

    class Outputs:
        def __init__(self):
            self.buffers = {}; self.window = window

        def out(self, name):
            self.buffers[name] = ctx.buf(64, fill=0xEE); return ctx.addr(self.buffers[name])

    def run_calls(handle):
        rows = {}
        for label, name, args_of in RENDER_CALLS:
            outputs = Outputs()
            result = ctx.call(name, args_of(handle, outputs))
            for key, b in outputs.buffers.items():
                result['%s_written' % key] = [k for k in range(64) if b.raw[k] != 0xEE]
                if result['%s_written' % key]:
                    result['%s_le32' % key] = list(struct.unpack('<6I', b.raw[:24]))
            rows[label] = result
        return rows
    out = {'window_created': bool(window)}
    stream = [.2, pc.IMKH] + [x for _ in range(20) for x in (.1, pc.PS_PACK)]
    ack = struct.pack('!4I', 16, 1, 1, 0)
    for label, hwnd in (('preview_no_window', 0), ('preview_hidden_window', window)):
        with pc.StreamingDevice(open_reply=ack, stream=stream) as device, ctx.sdk.login(device) as uid:
            info = pc.preview_info(); info.hPlayWnd = hwnd or None
            handle = preview.real_play(uid, C.byref(info), pc.REALDATA(0), None)
            row = {'handle_ok': handle >= 0, 'open_error': ctx.sdk.last_error() if handle < 0 else 0}
            if handle >= 0:
                time.sleep(1.5); row['calls'] = run_calls(handle); device.take()
                time.sleep(.3); row['requests_during_calls'] = [struct.unpack_from('!I', p, 12)[0] for p in device.take()
                                                                if struct.unpack_from('!I', p, 12)[0] != pc.HEARTBEAT]
                preview.stop(handle)
            out[label] = row
    media = [oracle.block(19, struct.pack('!4I', 0, 0, 0, len(ps.SYSTEM)) + ps.SYSTEM)] + \
            [oracle.block(20, pc.PS_PACK * 20) for _ in range(6)]
    for label, hwnd in (('playback_no_window', 0), ('playback_hidden_window', window)):
        with oracle.FakeDevice() as device, ctx.sdk.login(device) as uid:
            device.handlers.update({wire.OPEN_BY_TIME: ps.open_ok, wire.START: lambda p, d: media, wire.KEEPALIVE: lambda p, d: b''})
            start, end = ps.t(ps.START), ps.t(ps.END)
            by_time = ctx.sdk.fn('NET_DVR_PlayBackByTime', [C.c_int32, C.c_int32, C.c_void_p, C.c_void_p, C.c_void_p], C.c_int32)
            handle = by_time(uid, 1, C.byref(start), C.byref(end), hwnd or None)
            row = {'handle_ok': handle >= 0, 'open_error': ctx.sdk.last_error() if handle < 0 else 0}
            if handle >= 0:
                control = ctx.sdk.fn('NET_DVR_PlayBackControl_V40', [C.c_int32, C.c_uint32, C.c_void_p, C.c_uint32, C.c_void_p, C.c_void_p], C.c_int32)
                length = C.c_uint32(0); row['play_start'] = bool(control(handle, 1, None, 0, ctx.buf(64), C.byref(length)))
                time.sleep(1.5); device.take(); row['calls'] = run_calls(handle)
                time.sleep(.3); row['requests_during_calls'] = [struct.unpack_from('!I', p, 12)[0] for p in device.take()
                                                                if struct.unpack_from('!I', p, 12)[0] != wire.KEEPALIVE]
                ctx.call('NET_DVR_StopPlayBack', [handle])
            out[label] = row
    with oracle.FakeDevice() as device, ctx.sdk.login(device):
        out['unknown_handle'] = run_calls(77)
    return out


KEY16, KEY32 = b'0123456789abcdef', b'0123456789abcdef0123456789abcdef'


def handle_call_cases(ctx, callbacks):
    """(label, function, argument builder(handle)) of the handle-level calls measured."""
    key = lambda data: ctx.addr(ctx.buf(64, data=data))  # noqa: E731
    cases = []
    for name in ('NET_DVR_SetRealPlaySecretKey', 'NET_DVR_SetPlayBackSecretKey'):
        short = name[8:]
        for kind in (0, 1, 2, 3):
            cases.append(('%s(h, %d, key16, 16)' % (short, kind), name, lambda h, k=kind: [h, k, key(KEY16), 16]))
        cases += [('%s(h, 1, key32, 32)' % short, name, lambda h: [h, 1, key(KEY32), 32]),
                  ('%s(h, 1, key16, 0)' % short, name, lambda h: [h, 1, key(KEY16), 0]),
                  ('%s(h, 1, NULL, 16)' % short, name, lambda h: [h, 1, 0, 16])]
    for name in ('NET_DVR_PlaybackGetNPQStat', 'NET_DVR_PlaybackSetNPQNotifyParam', 'NET_DVR_GetNPQStat', 'NET_DVR_SetNPQNotifyParam'):
        cases += [('%s(h, buf)' % name[8:], name, lambda h: [h, ctx.addr(ctx.buf(4096))]), ('%s(h, NULL)' % name[8:], name, lambda h: [h, 0])]
    cases += [('SetStandardDataCallBack(h, cb, 1)', 'NET_DVR_SetStandardDataCallBack', lambda h: [h, callbacks['standard'], 1]),
              ('SetStandardDataCallBackEx(h, cb, NULL)', 'NET_DVR_SetStandardDataCallBackEx', lambda h: [h, callbacks['standard'], 0]),
              ('SetESCallBack(h, cb, NULL)', 'NET_DVR_SetESCallBack', lambda h: [h, callbacks['es'], 0]),
              ('SetTransparentDataCallBack(h, cb, user)', 'NET_DVR_SetTransparentDataCallBack', lambda h: [h, callbacks['generic'], 0x55])]
    return cases


def transparent_args(seen, handle):
    """Shape of the SetTransparentDataCallBack calls: which argument is the handle, the user
    value 0x55, and (when an argument pair looks like pointer + length) the bytes."""
    shape = {'count': len(seen), 'handle_at': [i for i, v in enumerate(seen[0][:6]) if v & 0xFFFFFFFF == handle & 0xFFFFFFFF],
             'user_at': [i for i, v in enumerate(seen[0][:6]) if v == 0x55]}
    samples = []
    for args in seen[:12]:
        row = {'small_args': {i: v for i, v in enumerate(args[:6]) if v < 0x10000}}
        if args[6] is not None:
            row['data_hex_first_64'] = args[6][:64].hex()
        samples.append(row)
    shape['samples'] = samples
    shape['lengths'] = sorted({a[3] for a in seen if a[3] < 1 << 20})[:20]
    shape['types'] = sorted({a[1] for a in seen})
    return shape


def section_handle_calls(ctx):
    """Handle-level preview/playback calls (secret keys, NPQ, standard / ES / transparent
    callbacks) on every handle kind the bench opens: TCP and UDP preview, playback, each
    without a play window (the native situation), TCP preview and playback with a hidden
    local window, and an unknown handle. Also whether any of these calls sends a request
    and whether the callbacks fire for the synthetic stream."""
    import fn_preview_alarm_sdk_capture as raw
    import preview_sdk_capture as pc
    import playback_sdk_capture as ps
    from localcamhub_app.cameras.hikvision import camera_native_playback as wire
    preview = pc.Bench(ctx.sdk); window = _hidden_window(); fired = []
    STD = C.WINFUNCTYPE(None, C.c_int32, C.c_uint32, C.c_void_p, C.c_uint32, C.c_void_p)
    ES = C.WINFUNCTYPE(None, C.c_int32, C.c_void_p, C.c_void_p)
    GEN = C.WINFUNCTYPE(C.c_int32, *([U64] * 6))
    calls_seen = []

    def generic(*a):
        fired.append('generic')
        if len(calls_seen) < 400:
            data = C.string_at(a[2], a[3]) if a[2] > 0x10000 and 0 < a[3] <= 1 << 20 else None  # copied while valid
            calls_seen.append(list(a) + [data])
        return 0
    keep = [STD(lambda *a: fired.append('standard')), ES(lambda *a: fired.append('es')), GEN(generic)]
    callbacks = {'standard': ctx.addr(keep[0]), 'es': ctx.addr(keep[1]), 'generic': ctx.addr(keep[2])}
    ctx.keep.extend(keep)

    def run(handle, device, skip):
        rows = {}
        for label, name, args_of in handle_call_cases(ctx, callbacks):
            device.take() if device else None
            result = ctx.call(name, args_of(handle))
            if device:
                time.sleep(.05)
                result['requests'] = [struct.unpack_from('!I', p, 12)[0] for p in device.take() if struct.unpack_from('!I', p, 12)[0] not in skip]
            rows[label] = result
        del fired[:]; del calls_seen[:]; time.sleep(1.2); rows['callbacks_fired_after_1_2s'] = sorted(set(fired))
        if calls_seen:
            rows['transparent_callback_args'] = transparent_args(list(calls_seen), handle)
        return rows
    out = {'window_created': bool(window)}
    stream = [.2, pc.IMKH] + [x for _ in range(40) for x in (.05, pc.PS_PACK)]
    ack = struct.pack('!4I', 16, 1, 1, 0)
    for label, hwnd in (('preview_tcp', 0), ('preview_tcp_window', window)):
        with pc.StreamingDevice(open_reply=ack, stream=stream) as device, ctx.sdk.login(device) as uid:
            info = pc.preview_info(); info.hPlayWnd = hwnd or None
            handle = preview.real_play(uid, C.byref(info), pc.REALDATA(0), None)
            out[label] = {'handle_ok': handle >= 0}
            if handle >= 0:
                time.sleep(.6); out[label]['calls'] = run(handle, device, {pc.HEARTBEAT}); preview.stop(handle)

    def udp_open(conn, packet, device):
        conn.sendall(raw.udp_reply(50, device.port)); device.keep_reading(conn); return False
    with raw.Device({pc.OPEN_UDP: udp_open}, udp=True) as device, ctx.sdk.login(device) as uid:
        handle = preview.real_play(uid, C.byref(pc.preview_info(link=1)), pc.REALDATA(0), None)
        out['preview_udp'] = {'handle_ok': handle >= 0}
        if handle >= 0:
            time.sleep(.6); out['preview_udp']['calls'] = run(handle, device, {pc.HEARTBEAT}); preview.stop(handle)
    media = [oracle.block(19, struct.pack('!4I', 0, 0, 0, len(ps.SYSTEM)) + ps.SYSTEM)] + [oracle.block(20, pc.PS_PACK * 20) for _ in range(6)]
    by_time = ctx.sdk.fn('NET_DVR_PlayBackByTime', [C.c_int32, C.c_int32, C.c_void_p, C.c_void_p, C.c_void_p], C.c_int32)
    control = ctx.sdk.fn('NET_DVR_PlayBackControl_V40', [C.c_int32, C.c_uint32, C.c_void_p, C.c_uint32, C.c_void_p, C.c_void_p], C.c_int32)
    for label, hwnd in (('playback', 0), ('playback_window', window)):
        with oracle.FakeDevice() as device, ctx.sdk.login(device) as uid:
            device.handlers.update({wire.OPEN_BY_TIME: ps.open_ok, wire.START: lambda p, d: media, wire.KEEPALIVE: lambda p, d: b''})
            start, end = ps.t(ps.START), ps.t(ps.END)
            handle = by_time(uid, 1, C.byref(start), C.byref(end), hwnd or None)
            out[label] = {'handle_ok': handle >= 0}
            if handle >= 0:
                length = C.c_uint32(0); control(handle, 1, None, 0, ctx.buf(64), C.byref(length)); time.sleep(.8)
                out[label]['calls'] = run(handle, device, {wire.KEEPALIVE}); ctx.call('NET_DVR_StopPlayBack', [handle])
    with oracle.FakeDevice() as device, ctx.sdk.login(device):
        out['unknown_handle'] = {'handle_ok': False, 'calls': run(77, device, set())}
    # Transparent data callback set before the header arrives, then an ES callback on a
    # PS stream with a program stream map (H.264 video) and synthetic H.264 NAL units.
    with pc.StreamingDevice(open_reply=ack, stream=[.5, pc.IMKH] + [x for _ in range(6) for x in (.1, pc.PS_PACK)]) as device, ctx.sdk.login(device) as uid:
        handle = preview.real_play(uid, C.byref(pc.preview_info()), pc.REALDATA(0), None)
        del calls_seen[:]
        result = ctx.call('NET_DVR_SetTransparentDataCallBack', [handle, callbacks['generic'], 0x55]); time.sleep(1.5)
        seen = list(calls_seen); preview.stop(handle)
        received = b''.join(a[6] or b'' for a in seen)
        out['transparent_from_start'] = {'set': result, 'calls': [[a[1], a[3], (a[6] or b'')[:64].hex()] for a in seen[:12]],
                                         'received_equals_sent': received == pc.IMKH + pc.PS_PACK * 6, 'received_bytes': len(received),
                                         'user_values': sorted({a[4] for a in seen}), 'handle_values': sorted({a[0] & 0xFFFFFFFF for a in seen}),
                                         'handle': handle}
    es_seen = []
    ES2 = C.WINFUNCTYPE(None, C.c_int32, C.c_void_p, C.c_void_p)

    def on_es(handle, info, user):
        es_seen.append(C.string_at(info, 160).hex() if info else None)
    es_cb = ES2(on_es); ctx.keep.append(es_cb)
    psm = bytes.fromhex('000001bc0012' 'e0ff' '0000' '0008' '1be00000' '90c00000') + bytes(4)
    nal = lambda data: b'\x00\x00\x00\x01' + data  # noqa: E731
    video = nal(bytes.fromhex('6742c00ada79')) + nal(bytes.fromhex('68ce3880')) + nal(bytes.fromhex('6588840021') + bytes(range(1, 40)))
    pes = b'\x00\x00\x01\xe0' + struct.pack('!H', 8 + len(video)) + b'\x80\x80\x05\x21\x00\x01\x00\x01' + video
    pack = pc.PS_PACK[:14]
    imkh = b'IMKH' + bytes.fromhex('0101000002000100000000') + bytes(25)
    with pc.StreamingDevice(open_reply=ack, stream=[.5, imkh] + [x for _ in range(20) for x in (.1, pack + psm + pes)]) as device, ctx.sdk.login(device) as uid:
        handle = preview.real_play(uid, C.byref(pc.preview_info()), pc.REALDATA(0), None)
        result = ctx.call('NET_DVR_SetESCallBack', [handle, ctx.addr(es_cb), 0]); time.sleep(2.8); preview.stop(handle)
        out['es_h264_stream'] = {'set': result, 'es_callbacks': len(es_seen), 'first_info_hex': es_seen[:3]}
    return out


class ResolveServer:
    """Loopback resolve server: one TCP port; the first connection gets ``reply`` (None:
    closed without a reply), later connections (the SDK's HTTP fallback) are recorded and
    closed. A UDP socket on the same port records datagrams (none were seen)."""
    def __init__(self, reply=None):
        import socket
        self.sock = socket.socket(); self.sock.bind((oracle.LOOPBACK, 0)); self.sock.listen(8); self.port = self.sock.getsockname()[1]
        self.udp = socket.socket(socket.AF_INET, socket.SOCK_DGRAM); self.udp.bind((oracle.LOOPBACK, self.port)); self.udp.settimeout(.2)
        self.reply = reply; self.requests = []; self.datagrams = 0
        threading.Thread(target=self._tcp, daemon=True).start(); threading.Thread(target=self._udp, daemon=True).start()

    def _tcp(self):
        while True:
            try:
                conn, address = self.sock.accept()
            except OSError:
                return
            if address[0] != oracle.LOOPBACK:
                conn.close(); continue
            conn.settimeout(2)
            try:
                data = conn.recv(65536); self.requests.append(data)
                if len(self.requests) == 1 and self.reply is not None:
                    conn.sendall(self.reply); time.sleep(.3)
            except OSError:
                pass
            conn.close()

    def _udp(self):
        while True:
            try:
                self.udp.recvfrom(65536); self.datagrams += 1
            except OSError as error:
                if 'timed out' in str(error):
                    continue
                return

    def close(self):
        self.sock.close(); self.udp.close()


def resolve_reply(status=1, body=b'', middle=bytes(8)):
    payload = middle + bytes([status]) + body
    return struct.pack('<I', 4 + len(payload)) + payload


def section_resolve_server(ctx):
    """GetDVRIPByResolveSvr(_EX) and GetDVRNAMEByResolveSvr against a loopback resolve server
    (prototypes of the public function pages): request bytes for several names / serials,
    the binary reply map (pattern bodies of every length 0..40, status byte 0..255), the
    HTTP fallback the SDK sends when the binary exchange fails, and GetAddrInfoByServer."""
    out = {}

    def text(data, size=256):
        b = ctx.buf(max(size, len(data) + 1)); C.memmove(b, data, len(data)); return b

    def by_ip(reply, name=b'MYDVR', serial=b'SERIAL0123456789', name_len=None, serial_len=None, ex=True):
        server = ResolveServer(reply); ip = ctx.buf(64, fill=0xEE); port = ctx.buf(8, fill=0xEE)
        args = [ctx.addr(text(b'127.0.0.1')), server.port, ctx.addr(text(name)), len(name) if name_len is None else name_len,
                ctx.addr(text(serial)), len(serial) if serial_len is None else serial_len, ctx.addr(ip)] + ([ctx.addr(port)] if ex else [])
        result = ctx.call('NET_DVR_GetDVRIPByResolveSvr_EX' if ex else 'NET_DVR_GetDVRIPByResolveSvr', args); time.sleep(.1); server.close()
        result['requests_hex'] = [r.hex() for r in server.requests]; result['datagrams'] = server.datagrams
        result['ip_out'] = ip.raw[:ip.raw.index(b'\xee')].hex() if b'\xee' in ip.raw else ip.raw.hex()
        if ex:
            result['port_out_hex'] = port.raw[:8].hex()
        return result
    requests = {}
    for label, name, serial in (('name5_serial16', b'MYDVR', b'SERIAL0123456789'), ('name1_serial1', b'a', b'b'),
                                ('name0_serial9', b'', b'DS2CD2042'), ('name32_serial48', b'n' * 32, b's' * 48), ('name64', b'x' * 64, b'y')):
        requests[label] = {'ex': by_ip(None, name, serial), 'plain': by_ip(None, name, serial, ex=False)}
    requests['name_len_shorter'] = by_ip(None, b'MYDVRLONG', b'SERIAL', name_len=5)
    requests['serial_len_zero'] = by_ip(None, b'MYDVR', b'SERIAL', serial_len=0)
    out['by_ip_requests'] = requests
    lengths = {}
    for n in range(0, 41):
        lengths[n] = by_ip(resolve_reply(1, bytes(range(0x41, 0x41 + n))))
    out['by_ip_reply_lengths'] = lengths
    statuses = {}
    for status in range(256):
        row = by_ip(resolve_reply(status, bytes(range(0x41, 0x41 + 12))))
        statuses[status] = [row.get('ret'), row.get('err'), len(row['requests_hex'])]
    out['by_ip_reply_status'] = statuses
    middles = {}
    for label, middle in (('zero', bytes(8)), ('ones', b'\xff' * 8), ('pattern', bytes(range(1, 9)))):
        middles[label] = by_ip(resolve_reply(1, bytes(range(0x41, 0x41 + 12)), middle))
    out['by_ip_reply_middle'] = middles
    out['by_ip_reply_size_big_endian'] = by_ip(struct.pack('>I', 25) + bytes(8) + b'\x01' + bytes(range(0x41, 0x4d)))
    out['by_ip_reply_size_too_large'] = by_ip(struct.pack('<I', 200) + bytes(8) + b'\x01' + bytes(range(0x41, 0x4d)))
    out['by_ip_plain_reply'] = by_ip(resolve_reply(1, bytes(range(0x41, 0x41 + 12))), ex=False)

    def by_name(reply, ip_text=b'192.168.7.9'):
        server = ResolveServer(reply); name = ctx.buf(8192, fill=0xEE)  # the SDK may run past a 32-byte name
        host = ctx.buf(64); C.memmove(host, b'127.0.0.1', 9)  # the server address lives in its own buffer
        result = ctx.call('NET_DVR_GetDVRNAMEByResolveSvr', [ctx.addr(host), server.port, ctx.addr(text(ip_text)), ctx.addr(name)])
        time.sleep(.1); server.close()
        result['requests_hex'] = [r.hex() for r in server.requests]
        end = name.raw.find(b'\xee' * 8)
        result['name_out_hex'] = name.raw[:end].hex()
        return result
    out['by_name_requests'] = {label: by_name(None, ip_text) for label, ip_text in
                               (('192.168.7.9', b'192.168.7.9'), ('10.0.0.1', b'10.0.0.1'), ('255.255.255.255', b'255.255.255.255'),
                                ('not_an_ip', b'camera.local'), ('empty', b''))}
    names = {}
    for n in list(range(0, 41)) + [48, 64]:
        names[n] = by_name(resolve_reply(3, bytes((k % 90) + 0x21 for k in range(n))))
    out['by_name_reply_lengths'] = names
    out['by_name_reply_len_prefixed'] = {label: by_name(resolve_reply(3, body)) for label, body in
                                         (('le32_len_name', struct.pack('<I', 5) + b'MYDVR'), ('four_then_le32_len', bytes(4) + struct.pack('<I', 5) + b'MYDVR'),
                                          ('nul_terminated', b'MYDVR\0'), ('four_then_name', bytes(4) + b'MYDVR\0'))}
    out['by_name_status'] = {status: [r.get('ret'), r.get('err')] for status, r in
                             ((s, by_name(resolve_reply(s, b'ABCDEFGH'))) for s in range(256))}
    out['addr_info'] = {
        'type0_null': ctx.call('NET_DVR_GetAddrInfoByServer', [0, 0, 0, 0, 0]),
        **{'type%d_buffers' % t: ctx.call('NET_DVR_GetAddrInfoByServer', [t, ctx.addr(ctx.buf(1024)), 1024, ctx.addr(ctx.buf(1024)), 1024])
           for t in range(0, 6)}}
    return out


T1_PUSHES = {'none': [], 'frame16': [oracle.frame(1, 1, bytes(8))], 'block27': [oracle.block(27, struct.pack('!I', 5))],
             **{'be32_%d' % v: [struct.pack('>I', v)] for v in (0, 1, 2, 3, 4, 5, 8, 100)},
             **{'size8_value_%d' % v: [struct.pack('>2I', 8, v)] for v in (0, 1, 3, 100)},
             'size8_then_be32_3': [struct.pack('>2I', 8, 0), struct.pack('>I', 3)], 'close': 'close'}


def section_t1_test(ctx):
    """StartT1Test(user) on a loopback fake device: request, the reply outcomes of the
    opening, the status GetT1TestStatus reports after the device pushes synthetic bytes on
    the kept-open connection, what SendT1TestData sends, StopTT1Test, unknown handles."""
    import socket
    import fn_preview_alarm_sdk_capture as raw
    out = {}

    def status(handle):
        st = ctx.buf(64, fill=0xEE); r = ctx.call('NET_DVR_GetT1TestStatus', [handle, ctx.addr(st)])
        return [r['ret'], r['err'], st.raw[:8].hex()]
    pushes = {}
    for label, push in T1_PUSHES.items():
        log = []

        def handler(conn, packet, device, push=push, log=log):
            conn.sendall(ACK); conn.settimeout(4); time.sleep(.4)
            if push == 'close':
                return False
            for item in push:
                conn.sendall(item); time.sleep(.1)
            try:
                while True:
                    data = conn.recv(65536)
                    if not data:
                        log.append('sdk_closed'); return False
                    log.append('sdk_sent:' + data.hex())
            except socket.timeout:
                log.append('idle'); return False
            except OSError:
                log.append('sdk_reset'); return False
        with raw.Device({0x118000: handler}) as device, ctx.sdk.login(device) as uid:
            device.take(); start = ctx.call('NET_DVR_StartT1Test', [uid]); handle = start['ret']
            sent = [{'command': struct.unpack_from('!I', p, 12)[0], 'size': len(p), 'bytes30_32': p[30:32].hex(), 'tail_hex': p[32:].hex()}
                    for p in device.take()]
            row = {'start': start, 'requests': sent}
            if handle >= 0:
                row['status_at_start'] = status(handle); time.sleep(1.0); row['status_after_push'] = status(handle)
                row['send_16'] = ctx.call('NET_DVR_SendT1TestData', [handle, ctx.addr(ctx.buf(64, data=bytes(range(16)))), 16])
                row['send_len0'] = ctx.call('NET_DVR_SendT1TestData', [handle, ctx.addr(ctx.buf(64)), 0])
                time.sleep(.5); row['status_after_send'] = status(handle)
                row['stop'] = ctx.call('NET_DVR_StopTT1Test', [handle]); time.sleep(.4)
                row['stop_again'] = ctx.call('NET_DVR_StopTT1Test', [handle]); row['status_after_stop'] = status(handle)
                row['requests_after_open'] = [struct.unpack_from('!I', p, 12)[0] for p in device.take()]
            row['t1_connection'] = list(log)
            pushes[label] = row
    out['pushes'] = pushes
    replies = {}
    for label in ('ack_closed', 'body8', 's0', 's2', 's13', 'close'):
        def handler(conn, packet, device, label=label):
            if label == 'ack_closed':
                conn.sendall(ACK)
            elif label != 'close':
                conn.sendall(frame_reply(label))
            time.sleep(.2); return False
        with raw.Device({0x118000: handler}) as device, ctx.sdk.login(device) as uid:
            result = ctx.call('NET_DVR_StartT1Test', [uid])
            if result['ret'] >= 0:
                time.sleep(.5); result['status_after'] = status(result['ret']); ctx.call('NET_DVR_StopTT1Test', [result['ret']])
            replies[label] = result
    out['open_replies'] = replies
    with raw.Device() as device, ctx.sdk.login(device) as uid:
        out['unknown_handle'] = {'status': status(9), 'send': ctx.call('NET_DVR_SendT1TestData', [9, ctx.addr(ctx.buf(64)), 16]),
                                 'stop': ctx.call('NET_DVR_StopTT1Test', [9])}
        out['bad_user'] = ctx.call('NET_DVR_StartT1Test', [uid + 7])
    out['not_called'] = 'SendT1TestData with a NULL buffer faults reading address 0x10: not called again'
    return out


UPLOAD_JPEG = (b'\xff\xd8\xff\xe0' + struct.pack('>H', 16) + b'JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00'
               + bytes(range(256)) * 4 + b'\xff\xd9')  # synthetic JPEG-shaped bytes, not a picture


def section_pic_upload(ctx):
    """PicUpload(user, file name, 80-byte parameter with LE32 size 80) on a loopback fake device:
    the size-word scan result, the 0x11131a request (index-pattern parameters), the file bytes
    the SDK streams after the reply, the reply outcomes, GetPicUploadState / Progress over
    time and the close call. The file is a synthetic JPEG-shaped temporary file."""
    import socket
    import tempfile
    import fn_preview_alarm_sdk_capture as raw
    out = {}
    folder = tempfile.mkdtemp(prefix='picupload-')
    path = os.path.join(folder, 'synthetic.jpg')
    with open(path, 'wb') as handle:
        handle.write(UPLOAD_JPEG)
    name = ctx.buf(1024, data=path.encode('mbcs'))

    def parameter(pattern):
        data = bytearray(bytes([pattern]) * 80) if isinstance(pattern, int) else bytearray(pattern)
        struct.pack_into('<I', data, 0, 80)
        return ctx.buf(256, data=bytes(data))
    with raw.Device() as device, ctx.sdk.login(device) as uid:
        sizes = {}
        for size in (4, 76, 78, 79, 80, 81, 84, 96, 128):
            b = ctx.buf(256); struct.pack_into('<I', b, 0, size)
            r = ctx.call('NET_DVR_PicUpload', [uid, ctx.addr(name), ctx.addr(b)])
            if r['ret'] >= 0:
                ctx.call('NET_DVR_UploadClose', [r['ret']])
            sizes[size] = r
        out['size_word_scan'] = sizes
        out['missing_file'] = ctx.call('NET_DVR_PicUpload', [uid, ctx.addr(ctx.buf(64, data=b'Z:\\no_such_dir\\none.jpg')), ctx.addr(parameter(0))])
    cases = {}
    for label, pattern, reply in (('zero_ack', 0, 'ack'), ('ones_ack', 1, 'ack'), ('index_ack', bytes(k & 255 for k in range(80)), 'ack'),
                                  ('high_ack', bytes(((k * 7) + 0x20) & 255 for k in range(80)), 'ack'),
                                  ('zero_ack_then_ack', 0, 'ack_ack'), ('zero_ack_then_s0', 0, 'ack_s0'), ('zero_ack_then_close', 0, 'ack_close'),
                                  ('zero_s0', 0, 's0'), ('zero_s2', 0, 's2'), ('zero_s13', 0, 's13'), ('zero_body8', 0, 'body8'), ('zero_close', 0, 'close')):
        got = {'after_reply': b''}

        def handler(conn, packet, device, reply=reply, got=got):
            first = reply.split('_')[0]
            if first == 'close':
                return False
            conn.sendall(ACK if first == 'ack' else frame_reply(first)); conn.settimeout(2)
            try:
                while len(got['after_reply']) < len(UPLOAD_JPEG) + 64:
                    data = conn.recv(65536)
                    if not data:
                        break
                    got['after_reply'] += data
            except socket.timeout:
                pass
            except OSError:
                return False
            tail = reply.split('_')[1] if '_' in reply else None
            if tail == 'ack':
                conn.sendall(ACK)
            elif tail == 's0':
                conn.sendall(frame_reply('s0'))
            elif tail == 'close':
                return False
            time.sleep(2.5); return False
        with raw.Device({0x11131a: handler}) as device, ctx.sdk.login(device) as uid:
            device.take(); opened = ctx.call('NET_DVR_PicUpload', [uid, ctx.addr(name), ctx.addr(parameter(pattern))])
            row = {'open': opened, 'parameter_hex': (bytes([pattern]) * 80 if isinstance(pattern, int) else pattern).hex()}
            states = []
            if opened['ret'] >= 0:
                for _ in range(10):
                    states.append([ctx.call('NET_DVR_GetPicUploadState', [opened['ret']])['ret'],
                                   ctx.call('NET_DVR_GetPicUploadProgress', [opened['ret']])['ret']])
                    time.sleep(.3)
                row['close'] = ctx.call('NET_DVR_UploadClose', [opened['ret']])
                row['state_after_close'] = ctx.call('NET_DVR_GetPicUploadState', [opened['ret']])
            row['states'] = states
            requests = [p for p in device.take() if struct.unpack_from('!I', p, 12)[0] == 0x11131a]
            row['requests'] = [{'size': len(p), 'bytes30_32': p[30:32].hex(), 'tail_hex': p[32:].hex()} for p in requests]
            row['after_reply_equals_file'] = got['after_reply'] == UPLOAD_JPEG
            row['after_reply_len'] = len(got['after_reply']); row['after_reply_head_hex'] = got['after_reply'][:32].hex()
            cases[label] = row
    out['cases'] = cases
    with raw.Device() as device, ctx.sdk.login(device):
        out['unknown_handle'] = {'state': ctx.call('NET_DVR_GetPicUploadState', [9]), 'progress': ctx.call('NET_DVR_GetPicUploadProgress', [9]),
                                 'close': ctx.call('NET_DVR_UploadClose', [9])}
    out['file_bytes'] = len(UPLOAD_JPEG)
    os.remove(path); os.rmdir(folder)
    return out


PICTURE_BODY = bytes(range(256)) * 4
PICTURE_FILE_REPLIES = (('picture_1024', oracle.frame(1, 1, PICTURE_BODY)), ('one_byte', oracle.frame(1, 1, b'x')),
                        ('large_70000', oracle.frame(1, 1, bytes((k * 7) & 255 for k in range(70000)))),
                        ('empty_ack', ACK), ('status13', oracle.frame(1, 13)), ('status0', oracle.frame(1, 0)), ('status2', oracle.frame(1, 2)),
                        ('status13_with_body', oracle.frame(1, 13, PICTURE_BODY)),
                        ('returned_word_set', struct.pack('!4I', 16 + len(PICTURE_BODY), 1, 1, len(PICTURE_BODY)) + PICTURE_BODY), ('close', 'close'))


def section_picture_file(ctx):
    """GetPicture(user, device file name, local file name) on a loopback fake device: per
    reply, the SDK result / error, whether the local file exists afterwards and the digest
    of its bytes; a pre-existing longer file shows whether it is truncated. Every file is a
    temporary file of the bench; the replies are synthetic."""
    import hashlib
    import tempfile
    state = {}
    folder = tempfile.mkdtemp(prefix='getpicture-')
    out = {'cases': {}}

    def handler(conn, packet, device):
        reply = state['reply']
        if reply == 'close':
            return False
        conn.sendall(reply); return True
    replies = PICTURE_FILE_REPLIES
    import fn_preview_alarm_sdk_capture as raw
    with raw.Device({0x111149: handler}) as device, ctx.sdk.login(device) as uid:
        for label, reply in replies:
            for prior in ('none', 'longer'):
                state['reply'] = reply
                path = os.path.join(folder, '%s_%s.jpg' % (label, prior))
                if prior == 'longer':
                    with open(path, 'wb') as handle:
                        handle.write(b'\xab' * 5000)
                device.take()
                r = ctx.call('NET_DVR_GetPicture', [uid, ctx.addr(ctx.buf(64, data=b'ch01_pic_0001.jpg')), ctx.addr(ctx.buf(1024, data=path.encode('mbcs')))])
                time.sleep(.2)
                row = {'result': r, 'requests': packets(device, (0x111149,))}
                if os.path.isfile(path):
                    data = open(path, 'rb').read(); row['file'] = {'size': len(data), 'sha256': hashlib.sha256(data).hexdigest(), 'head_hex': data[:16].hex()}
                    os.remove(path)
                else:
                    row['file'] = None
                out['cases']['%s/%s' % (label, prior)] = row
        state['reply'] = oracle.frame(1, 1, PICTURE_BODY)
        missing = os.path.join(folder, 'no_such_dir', 'x.jpg')
        out['missing_folder'] = {'result': ctx.call('NET_DVR_GetPicture', [uid, ctx.addr(ctx.buf(64, data=b'ch01_pic_0001.jpg')), ctx.addr(ctx.buf(1024, data=missing.encode('mbcs')))]),
                                 'requests': len(packets(device, (0x111149,)))}
        out['null_local_name'] = {'result': ctx.call('NET_DVR_GetPicture', [uid, ctx.addr(ctx.buf(64, data=b'ch01_pic_0001.jpg')), 0]),
                                  'requests': len(packets(device, (0x111149,)))}
        out['empty_device_name'] = {'result': ctx.call('NET_DVR_GetPicture', [uid, ctx.addr(ctx.buf(64)), ctx.addr(ctx.buf(1024, data=os.path.join(folder, 'e.jpg').encode('mbcs')))]),
                                    'requests': len(packets(device, (0x111149,)))}
        if os.path.isfile(os.path.join(folder, 'e.jpg')):
            os.remove(os.path.join(folder, 'e.jpg')); out['empty_device_name']['file_created'] = True
    out['picture_sha256'] = hashlib.sha256(PICTURE_BODY).hexdigest()
    os.rmdir(folder)
    return out


MODEL_PATTERN = bytes((k * 7 + 0x21) & 255 for k in range(8192))


def model_body(first, second, total=None, middle=None):
    """Synthetic GetPictureModel reply body: BE32 lengths, 20 bytes, then a known pattern."""
    data = struct.pack('!2I', first, second) + (middle if middle is not None else MODEL_PATTERN[:20]) + MODEL_PATTERN[20:]
    return data[:28 + first + second] if total is None else data[:total]


MODEL_CASES = {'lengths_16_8': (16, 8, None), 'lengths_0_8': (0, 8, None), 'lengths_16_0': (16, 0, None), 'lengths_0_0': (0, 0, None),
               'lengths_3000_8': (3000, 8, None), 'lengths_2_3_extra': (2, 3, 400), 'short_51': (16, 8, 51), 'short_40': (16, 8, 40),
               'short_27': (16, 8, 27), 'short_8': (5, 0, 8), 'empty': (0, 0, 0), 'four_bytes': (0, 0, 4)}


def section_picture_model(ctx):
    """GetPictureModel(user, input structure, output structure) on a loopback fake device. The
    output structure gets two caller buffers (pointers at 32 and 40, 0xEE-filled) and the
    bytes 0..31 prefilled with 0xAA; per synthetic reply the section records the SDK result,
    output bytes 0..31 and what each caller buffer received."""
    import fn_preview_alarm_sdk_capture as raw
    state = {}

    def handler(conn, packet, device):
        conn.sendall(state['reply']); return True
    out = {'cases': {}}
    with raw.Device({0x11501c: handler}) as device, ctx.sdk.login(device) as uid:
        for label, (first, second, total) in list(MODEL_CASES.items()) + [('status13', (None, None, None)), ('status0', (None, None, None))]:
            body = model_body(first, second, total) if first is not None else None
            state['reply'] = oracle.frame(1, 1, body) if body is not None else frame_reply('s13' if label == 'status13' else 's0')
            structure = ctx.buf(1024); struct.pack_into('<2I', structure, 0, 0x01020304, 0x05060708)
            output = ctx.buf(1024, fill=0)
            C.memmove(output, b'\xaa' * 32, 32)
            buffers = [ctx.buf(8192, fill=0xEE), ctx.buf(8192, fill=0xEE)]
            struct.pack_into('<2Q', output, 32, ctx.addr(buffers[0]), ctx.addr(buffers[1]))
            device.take()
            r = ctx.call('NET_DVR_GetPictureModel', [uid, ctx.addr(structure), ctx.addr(output)])
            written = []
            for b in buffers:
                data = b.raw; n = len(data.rstrip(b'\xee'))
                written.append(data[:n].hex())
            out['cases'][label] = {'result': r, 'body_hex': body.hex() if body is not None and len(body) <= 600 else None,
                                   'body_len': None if body is None else len(body), 'body_args': [first, second, total],
                                   'output_0_32_hex': output.raw[:32].hex(), 'buffers_hex': [w if len(w) <= 1200 else None for w in written],
                                   'buffers_len': [len(w) // 2 for w in written], 'requests': packets(device, (0x11501c,))}
    return out


DB_OPENS = {'NET_DVR_InquireFaceDBRecord': ('NET_DVR_GetInquireFaceDBProgress', 0x115018, False),
            'NET_DVR_SearchFaceDB': ('NET_DVR_GetSearchFaceDBProgress', 0x11501b, False),
            'NET_DVR_InquireSnapDBRecord': ('NET_DVR_GetInquireSnapDBProgress', 0x115022, True),
            'NET_DVR_SearchSnapDB': ('NET_DVR_GetSearchSnapDBProgress', 0x115024, False)}
DB_PUSHES = {'progress': ['12,2,10', '12,2,150', '12,2,0xffffffff', '8,2', '16,2,40,7', '12,0,1', '12,3,9', '12,2,33', '12,4,1', '12,5,0',
                          '12,1,0', '12,2,20', 'close'],
             'done_short': ['8,1', '12,2,5'], 'close_first': ['12,2,33', 'close'], 'close_only': ['close'],
             'stop_mid': ['12,2,33', 'stop'], 'stop_open': ['stop'], 'stop_done': ['12,1,7', 'stop']}


def db_push(spec):
    if spec in ('close', 'stop'):
        return spec
    words = [int(x, 0) for x in spec.split(',')]
    return struct.pack('!%dI' % len(words), *words)


def section_db_progress(ctx):
    """InquireFaceDBRecord / SearchFaceDB / InquireSnapDBRecord / SearchSnapDB opened on a
    loopback fake device that keeps the connection: after each synthetic block pushed by the
    device the section reads the matching Get...Progress (with and without the output DWORD),
    records StopSearchDB, what it does to the connection and the calls after it."""
    import socket
    import fn_preview_alarm_sdk_capture as raw
    out = {}
    for opener, (progress, wire, with_database) in DB_OPENS.items():
        rows = {}
        for label, pushes in DB_PUSHES.items():
            state = {'conn': None}

            def handler(conn, packet, device, state=state):
                conn.sendall(ACK); state['conn'] = conn; time.sleep(6); return True
            with raw.Device({wire: handler}) as device, ctx.sdk.login(device) as uid:
                condition = ctx.buf(2048)
                args = [uid, 7, ctx.addr(condition)] if with_database else [uid, ctx.addr(condition)]
                device.take(); opened = ctx.call(opener, args); time.sleep(.3)
                handle = opened.get('ret', -1)
                log = []

                def poll(tag):
                    word = ctx.buf(16, fill=0xEE); first = ctx.call(progress, [handle, ctx.addr(word)])
                    log.append({'after': tag, 'with_pointer': first, 'word_hex': word.raw[:4].hex(), 'no_pointer': ctx.call(progress, [handle])})
                poll('open')
                for spec in pushes:
                    item = db_push(spec)
                    if item == 'stop':
                        closed = len(device.closed); stopped = ctx.call('NET_DVR_StopSearchDB', [handle]); time.sleep(.5)
                        log.append({'stop': stopped, 'connection_closed': len(device.closed) - closed}); poll('stop')
                        log.append({'stop_again': ctx.call('NET_DVR_StopSearchDB', [handle])}); continue
                    try:
                        if item == 'close':
                            state['conn'].shutdown(socket.SHUT_RDWR); state['conn'].close()
                        else:
                            state['conn'].sendall(item)
                    except OSError as failure:
                        log.append({'push_failed': str(failure)[:40]})
                    time.sleep(.4); poll(spec)
                requests = packets(device, (wire,))
                rows[label] = {'open': opened, 'requests': requests, 'log': log}
                if label == 'progress':
                    rows[label]['unknown_handle'] = ctx.call(progress, [999, ctx.addr(ctx.buf(16))])
                    rows[label]['stop_final'] = ctx.call('NET_DVR_StopSearchDB', [handle])
                    rows[label]['stop_final_again'] = ctx.call('NET_DVR_StopSearchDB', [handle])
        out[opener] = rows
    return out


VCALIB_FILE = b'CALIBRATION-SYNTHETIC-' * 10
VCALIB_CASES = {  # label: (reply to 0x111163, reply to 0x30b02, block pushed after the file or None, channel)
    'kind1': ('ack', 'ack', '8,1', 1), 'kind1_size12': ('ack', 'ack', '12,1,0', 1), 'kind1_frame16': ('ack', 'ack', '16,1,1,0', 1),
    'kind1_frame16_status0': ('ack', 'ack', '16,1,0,0', 1), 'kind2': ('ack', 'ack', '12,2,50', 1), 'kind3': ('ack', 'ack', '8,3', 1),
    'kind0': ('ack', 'ack', '8,0', 1), 'no_block': ('ack', 'ack', None, 1), 'close_after_file': ('ack', 'ack', 'close', 1),
    'prepare_s13': ('s13', 'ack', '8,1', 1), 'prepare_s0': ('s0', 'ack', '8,1', 1), 'prepare_close': ('close', 'ack', '8,1', 1),
    'start_s13': ('ack', 's13', None, 1), 'start_s0': ('ack', 's0', None, 1), 'start_s2': ('ack', 's2', None, 1),
    'start_close': ('ack', 'close', None, 1), 'channel_0': ('ack', 'ack', '8,1', 0), 'channel_big': ('ack', 'ack', '8,1', 0x12345678)}


def section_vcalib_upgrade(ctx):
    """VcalibUpgrade(user, channel, local file) on a loopback fake device with a synthetic
    temporary file: the requests, the bytes streamed after the ACK, GetUpgradeState /
    GetUpgradeProgress before and after the device's block, CloseUpgradeHandle."""
    import socket
    import tempfile
    import fn_preview_alarm_sdk_capture as raw
    folder = tempfile.mkdtemp(prefix='vcalib-'); path = os.path.join(folder, 'calibration.bin')
    with open(path, 'wb') as handle:
        handle.write(VCALIB_FILE)
    name = ctx.buf(1024, data=path.encode('mbcs'))
    out = {'cases': {}, 'file_bytes': len(VCALIB_FILE)}
    for label, (prepare, start, block, channel) in VCALIB_CASES.items():
        got = {'stream': b'', 'go': None}
        import threading
        go = threading.Event()

        def on_prepare(conn, packet, device, prepare=prepare):
            if prepare == 'close':
                return False
            conn.sendall(frame_reply(prepare)); return True

        def on_start(conn, packet, device, start=start, block=block, got=got, go=go):
            if start == 'close':
                return False
            conn.sendall(frame_reply(start))
            if start != 'ack':
                return True
            conn.settimeout(.3); end = time.monotonic() + 1.5
            while time.monotonic() < end and len(got['stream']) < len(VCALIB_FILE) + 4:
                try:
                    data = conn.recv(65536)
                except socket.timeout:
                    continue
                except OSError:
                    return False
                if not data:
                    return False
                got['stream'] += data
            go.wait(5)
            if block == 'close':
                return False
            if block is not None:
                conn.sendall(db_push(block))
            time.sleep(1.5); return True
        with raw.Device({0x111163: on_prepare, 0x30b02: on_start}) as device, ctx.sdk.login(device) as uid:
            device.take(); opened = ctx.call('NET_DVR_VcalibUpgrade', [uid, channel, ctx.addr(name)])
            row = {'open': opened}
            if opened.get('ret', -1) >= 0:
                handle = opened['ret']; time.sleep(.5)
                row['before_block'] = [ctx.call('NET_DVR_GetUpgradeState', [handle]), ctx.call('NET_DVR_GetUpgradeProgress', [handle])]
                go.set(); time.sleep(.6)
                row['after_block'] = [ctx.call('NET_DVR_GetUpgradeState', [handle]), ctx.call('NET_DVR_GetUpgradeProgress', [handle])]
                row['close'] = ctx.call('NET_DVR_CloseUpgradeHandle', [handle])
                row['state_after_close'] = ctx.call('NET_DVR_GetUpgradeState', [handle])
            else:
                go.set()
            row['requests'] = packets(device, (0x111163, 0x30b02))
            row['stream_len'] = len(got['stream']); row['stream_head_hex'] = got['stream'][:8].hex()
            row['stream_equals_size_and_file'] = got['stream'] == struct.pack('!I', len(VCALIB_FILE) + 4) + VCALIB_FILE
            out['cases'][label] = row
    with raw.Device() as device, ctx.sdk.login(device) as uid:
        device.take()
        out['missing_file'] = {'result': ctx.call('NET_DVR_VcalibUpgrade', [uid, 1, ctx.addr(ctx.buf(64, data=b'Z:\\no_such_dir\\none.bin'))]),
                               'requests': len(packets(device))}
        empty = os.path.join(folder, 'empty.bin'); open(empty, 'wb').close()
        out['empty_file'] = {'result': ctx.call('NET_DVR_VcalibUpgrade', [uid, 1, ctx.addr(ctx.buf(1024, data=empty.encode('mbcs')))]),
                             'requests': [p['command'] for p in packets(device)]}
        os.remove(empty)
    os.remove(path); os.rmdir(folder)
    return out


class _LoopbackPair(str):
    """The fake device listens on 127.0.0.2 and accepts the SDK connecting from 127.0.0.1:
    both ends stay on loopback, and the two addresses tell local and remote apart."""
    def __ne__(self, other):
        return other not in ('127.0.0.1', '127.0.0.2')
    __hash__ = str.__hash__


def section_link_addr(ctx):
    """GetLinkAddr(handle, kind, output) on preview handles (the second opened one and the
    first, whose number equals the login id) and on a playback handle, kinds 0, 1, 2, 4, with the
    fake device on 127.0.0.2. Kind 3 corrupted the SDK heap in the probes (a later allocation
    crashed): never called."""
    import preview_sdk_capture as pc
    import playback_sdk_capture as ps
    from localcamhub_app.cameras.hikvision import camera_native_playback as wire
    preview = pc.Bench(ctx.sdk); out = {}
    saved = oracle.LOOPBACK; oracle.LOOPBACK = _LoopbackPair('127.0.0.2')
    try:
        def query(handle, kinds):
            rows = {}
            for kind in kinds:
                b = ctx.buf(4096, fill=0xEE); r = ctx.call('NET_DVR_GetLinkAddr', [handle, kind, ctx.addr(b)])
                rows[str(kind)] = {'result': r, 'output_hex': b.raw[:40].hex()}
            return rows
        ack = struct.pack('!4I', 16, 1, 1, 0)
        stream = [.2, pc.IMKH] + [x for _ in range(60) for x in (.05, pc.PS_PACK)]
        with pc.StreamingDevice(open_reply=ack, stream=stream) as device, ctx.sdk.login(device) as uid:
            info = pc.preview_info(); info.hPlayWnd = None
            first = preview.real_play(uid, C.byref(info), pc.REALDATA(0), None)
            second = preview.real_play(uid, C.byref(info), pc.REALDATA(0), None)
            time.sleep(.6)
            out['login_id'] = uid; out['preview_handles'] = [first, second]
            out['preview_second'] = query(second, (1, 2, 0, 4))
            out['preview_first'] = query(first, (1, 2, 0, 4))
            out['unknown_handle'] = query(77, (1, 2, 0))
            out['null_output'] = ctx.call('NET_DVR_GetLinkAddr', [second, 1, 0])
            preview.stop(second); preview.stop(first)
            out['after_stop'] = query(second, (1,))
        media = [oracle.block(19, struct.pack('!4I', 0, 0, 0, len(ps.SYSTEM)) + ps.SYSTEM)] + [oracle.block(20, pc.PS_PACK * 20) for _ in range(6)]
        by_time = ctx.sdk.fn('NET_DVR_PlayBackByTime', [C.c_int32, C.c_int32, C.c_void_p, C.c_void_p, C.c_void_p], C.c_int32)
        control = ctx.sdk.fn('NET_DVR_PlayBackControl_V40', [C.c_int32, C.c_uint32, C.c_void_p, C.c_uint32, C.c_void_p, C.c_void_p], C.c_int32)
        with oracle.FakeDevice() as device, ctx.sdk.login(device) as uid:
            device.handlers.update({wire.OPEN_BY_TIME: ps.open_ok, wire.START: lambda p, d: media, wire.KEEPALIVE: lambda p, d: b''})
            start, end = ps.t(ps.START), ps.t(ps.END)
            dummy = by_time(uid, 1, C.byref(start), C.byref(end), None)
            handle = by_time(uid, 1, C.byref(start), C.byref(end), None)
            out['playback_handles'] = [dummy, handle]
            if handle >= 0:
                length = C.c_uint32(0); control(handle, 1, None, 0, ctx.buf(64), C.byref(length)); time.sleep(.6)
                out['playback'] = query(handle, (1, 2, 0, 4))
                ctx.call('NET_DVR_StopPlayBack', [handle])
            if dummy >= 0:
                ctx.call('NET_DVR_StopPlayBack', [dummy])
    finally:
        oracle.LOOPBACK = saved
    return out


LABEL_PATTERN = bytes((k * 5 + 0x31) & 255 for k in range(512))
LABEL_REPLIES = {'ack': ACK, 's0': STATUS['s0'], 's2': STATUS['s2'], 's13': STATUS['s13'],
                 'body16': oracle.frame(1, 1, LABEL_PATTERN[:16]), 'body64': oracle.frame(1, 1, LABEL_PATTERN[:64]),
                 'body68': oracle.frame(1, 1, LABEL_PATTERN[:68]), 'body200': oracle.frame(1, 1, LABEL_PATTERN[:200]),
                 's23': oracle.frame(1, 23), 'close': 'close', 'silent': 'silent'}
LABEL_CASES = [(first, 'ack') for first in LABEL_REPLIES] + [('ack', second) for second in LABEL_REPLIES if second != 'ack']


def section_record_label(ctx):
    """InsertRecordLabel(playback handle, RECORD_LABEL, LABEL_IDENTIFY 0xEE-filled) on a
    PlayBackByTime_V40 handle of a loopback fake device: per reply to 0x111156 (first) and
    to 0x111154 (second), the SDK result, error, the identify bytes and the requests."""
    import fn_preview_alarm_sdk_capture as raw
    import playback_sdk_capture as ps
    import playback_ext_sdk_capture as pe
    out = {'cases': {}}
    for first, second in LABEL_CASES:
        state = {'replies': {0x111156: LABEL_REPLIES[first], 0x111154: LABEL_REPLIES[second]}}

        def on_open(conn, packet, device, state=state):
            conn.sendall(ACK)

            def answer(conn, packet):
                reply = state['replies'].get(struct.unpack_from('!I', packet, 12)[0])
                if reply == 'close':
                    return False
                if reply not in (None, 'silent'):
                    conn.sendall(reply)
            device.keep_reading(conn, answer); return False
        with raw.Device({0x30102: on_open}) as device, ctx.sdk.login(device) as uid:
            para = ps.VodPara(); para.size = C.sizeof(ps.VodPara); para.id.size = C.sizeof(ps.StreamInfo); para.id.channel = 1
            para.start, para.end = ps.t(pe.START), ps.t(pe.END)
            handle = ctx.sdk.fn('NET_DVR_PlayBackByTime_V40', [C.c_int32, C.c_void_p], C.c_int32)(uid, C.byref(para))
            label = struct.pack('<I', 112) + pe.nt(pe.START) + bytes([0, 0, 0, 0]) + b'label'.ljust(40, b'\0') + bytes(40)
            identify = ctx.buf(256, fill=0xEE); device.take()
            started = time.monotonic()
            r = ctx.call('NET_DVR_InsertRecordLabel', [handle, ctx.addr(ctx.buf(1024, data=label)), ctx.addr(identify)])
            seconds = round(time.monotonic() - started, 1); time.sleep(.3)
            requests = packets(device, (0x111156, 0x111154))
            ctx.call('NET_DVR_StopPlayBack', [handle])
        out['cases']['%s/%s' % (first, second)] = {
            'handle_ok': handle >= 0, 'result': r, 'seconds': seconds, 'identify_hex': identify.raw[:96].hex(),
            'requests': [{'command': p['command'], 'size': p['size'], 'tail_hex': p['tail_hex']} for p in requests]}
    out['pattern_hex'] = LABEL_PATTERN[:200].hex()
    return out


V50_NAMES = {'one': b'a', 'typical': b'ch01_0001.mp4', 'n32': b'ch01_00000000123000000_abcdefghij', 'n33': b'c' * 33, 'n100': b'd' * 100}


def section_file_by_name_v50(ctx):
    """GetFileByName_V50(user, structure): the structure starts with two pointers (device
    file name at 0, local file at 8), found black-box. Per case the SDK result, the OPEN
    request, the same for NET_DVR_GetFileByName(user, name, local file), the rest of the
    structure filled with 0x01 / 0xFF, NULL pointers (a NULL structure crashed the SDK, not
    called), the busy reply, and a whole download
    (PlayBackControl_V40 PLAYSTART, GetDownloadPos, StopGetFile) of both forms on the same
    synthetic media, compared file for file."""
    import hashlib
    import tempfile
    import playback_sdk_capture as ps
    from localcamhub_app.cameras.hikvision import camera_native_playback as wire
    v50 = ctx.sdk.fn('NET_DVR_GetFileByName_V50', [C.c_int32, C.c_void_p], C.c_int32)
    legacy = ctx.sdk.fn('NET_DVR_GetFileByName', [C.c_int32, C.c_char_p, C.c_char_p], C.c_int32)
    stop = ctx.sdk.fn('NET_DVR_StopGetFile', [C.c_int32], C.c_int32)
    control = ctx.sdk.fn('NET_DVR_PlayBackControl_V40', [C.c_int32, C.c_uint32, C.c_void_p, C.c_uint32, C.c_void_p, C.c_void_p], C.c_int32)
    position = ctx.sdk.fn('NET_DVR_GetDownloadPos', [C.c_int32], C.c_int32)
    folder = tempfile.mkdtemp(prefix='v50-'); out = {}

    def structure(name, local, fill=0, size=4096, byte16=0):
        st = ctx.buf(size, fill=fill); st[16] = byte16
        struct.pack_into('<2Q', st, 0, ctx.addr(ctx.buf(1024, data=name)) if name is not None else 0,
                         ctx.addr(ctx.buf(1024, data=local.encode('mbcs'))) if local is not None else 0)
        return st

    def opened(device):
        return [{'command': p['command'], 'size': p['size'], 'bytes30_32': p['bytes30_32'], 'tail_hex': p['tail_hex']}
                for p in packets(device) if p['command'] == wire.OPEN_BY_NAME]
    with oracle.FakeDevice() as device, ctx.sdk.login(device) as uid:
        device.handlers.update({wire.OPEN_BY_NAME: ps.open_ok, wire.KEEPALIVE: lambda p, d: b''})
        names = {}
        for label, name in V50_NAMES.items():
            row = {}
            for form in ('v50', 'legacy'):
                local = os.path.join(folder, '%s_%s.mp4' % (label, form)); device.take()
                if form == 'v50':
                    st = structure(name, local); handle = v50(uid, st)
                else:
                    handle = legacy(uid, name, local.encode('mbcs'))
                error = ctx.sdk.last_error() if handle < 0 else 0
                if handle >= 0:
                    stop(handle)
                time.sleep(.2)
                row[form] = {'handle_ok': handle >= 0, 'err': error, 'requests': opened(device)}
                if os.path.exists(local):
                    os.remove(local)
            names[label] = row
        out['names'] = names
        fills = {}
        for label, fill, byte16 in (('rest_01', 1, 0), ('rest_ff', 0xFF, 0), ('byte16_1', 0, 1), ('byte16_ff', 0, 0xFF), ('all_01', 1, 1)):
            local = os.path.join(folder, 'fill.mp4'); device.take()
            handle = v50(uid, structure(V50_NAMES['typical'], local, fill=fill, byte16=byte16)); error = ctx.sdk.last_error() if handle < 0 else 0
            if handle >= 0:
                stop(handle)
            time.sleep(.2); fills[label] = {'handle_ok': handle >= 0, 'err': error, 'requests': opened(device)}
            if os.path.exists(local):
                os.remove(local)
        out['fills'] = fills
        nulls = {}
        # A NULL structure made the SDK read address 8 (access violation): not called.
        for label, (name, local) in (('null_local', (V50_NAMES['typical'], None)), ('null_name', (None, os.path.join(folder, 'n.mp4')))):
            device.take()
            handle = v50(uid, structure(name, local))
            nulls[label] = {'handle_ok': handle >= 0, 'err': ctx.sdk.last_error() if handle < 0 else 0, 'requests': len(opened(device))}
            if handle >= 0:
                stop(handle)
        out['nulls'] = nulls
    with oracle.FakeDevice() as device, ctx.sdk.login(device) as uid:
        device.handlers.update({wire.OPEN_BY_NAME: ps.open_busy})
        busy = {}
        for form in ('v50', 'legacy'):
            local = os.path.join(folder, 'busy_%s.mp4' % form)
            handle = v50(uid, structure(V50_NAMES['typical'], local)) if form == 'v50' else legacy(uid, V50_NAMES['typical'], local.encode('mbcs'))
            busy[form] = {'handle_ok': handle >= 0, 'err': ctx.sdk.last_error() if handle < 0 else 0}
            if handle >= 0:
                stop(handle)
            if os.path.exists(local):
                os.remove(local)
        out['busy'] = busy
    downloads = {}
    for form in ('v50', 'legacy'):
        with oracle.FakeDevice() as device, ctx.sdk.login(device) as uid:
            device.handlers.update({wire.OPEN_BY_NAME: ps.open_ok, wire.START: ps.media, wire.KEEPALIVE: lambda p, d: b''})
            local = os.path.join(folder, 'download_%s.mp4' % form); device.take()
            handle = v50(uid, structure(V50_NAMES['typical'], local)) if form == 'v50' else legacy(uid, V50_NAMES['typical'], local.encode('mbcs'))
            row = {'handle_ok': handle >= 0}
            if handle >= 0:
                row['start_ok'] = bool(control(handle, wire.PLAYSTART, None, 0, None, None)); positions = []
                deadline = time.monotonic() + 12
                while time.monotonic() < deadline:
                    value = position(handle); positions.append(value)
                    if value >= 100:
                        break
                    time.sleep(.2)
                time.sleep(.3); row['stop_ok'] = bool(stop(handle)); row['positions_tail'] = positions[-3:]
            data = open(local, 'rb').read() if os.path.exists(local) else None
            row['file_len'] = None if data is None else len(data)
            row['file_sha256'] = None if data is None else hashlib.sha256(data).hexdigest()
            row['file_is_header_plus_media'] = data == ps.SYSTEM + ps.MEDIA
            row['requests'] = [{'command': p['command'], 'tail_hex': p['tail_hex']} for p in packets(device) if p['command'] != wire.KEEPALIVE]
            if os.path.exists(local):
                os.remove(local)
            downloads[form] = row
    out['downloads'] = downloads
    for leftover in os.listdir(folder):
        os.remove(os.path.join(folder, leftover))
    os.rmdir(folder)
    return out


LEGACY_LINKS = ((1, 0), (2, 0), (64, 0), (1, 0x80000000), (3, 0x80000000), (1, 1), (1, 2), (1, 3), (1, 4), (1, 0x80000001))


def section_realplay_legacy(ctx):
    """NET_DVR_RealPlay(user, CLIENTINFO) and NET_DVR_RealPlay_V30(user, CLIENTINFO, callback,
    user data, blocked) on a loopback streaming fake device: per (lChannel, lLinkMode) the
    handle, error and the OPEN request. CLIENTINFO x64: lChannel, lLinkMode, hPlayWnd (NULL),
    sMultiCastIP (NULL), byProtoType 0."""
    import preview_sdk_capture as pc
    legacy = ctx.sdk.fn('NET_DVR_RealPlay', [C.c_int32, C.c_void_p], C.c_int32)
    v30 = ctx.sdk.fn('NET_DVR_RealPlay_V30', [C.c_int32, C.c_void_p, C.c_void_p, C.c_void_p, C.c_int32], C.c_int32)
    stop = ctx.sdk.fn('NET_DVR_StopRealPlay', [C.c_int32], C.c_int32)
    out = {}
    ack = struct.pack('!4I', 16, 1, 1, 0)
    for form in ('RealPlay', 'RealPlay_V30'):
        rows = {}
        for channel, mode in LEGACY_LINKS:
            stream = [.2, pc.IMKH] + [x for _ in range(4) for x in (.05, pc.PS_PACK)]
            with pc.StreamingDevice(open_reply=ack, stream=stream) as device, ctx.sdk.login(device) as uid:
                info = ctx.buf(64); struct.pack_into('<iI', info, 0, channel, mode)
                device.take()
                handle = legacy(uid, info) if form == 'RealPlay' else v30(uid, info, None, None, 1)
                error = ctx.sdk.last_error() if handle < 0 else 0
                time.sleep(.4)
                requests = [p for p in packets(device) if p['command'] not in (0x30006,)]
                if handle >= 0:
                    stop(handle)
            rows['%d/%#x' % (channel, mode)] = {'handle_ok': handle >= 0, 'err': error,
                                                'requests': [{'command': p['command'], 'family': p['family'], 'bytes30_32': p['bytes30_32'],
                                                              'tail_hex': p['tail_hex']} for p in requests]}
        out[form] = rows
    return out


LEGACY_CONTROLS = ((1, 0), (3, 0), (4, 0), (12, 50), (5, 0), (6, 0), (7, 0), (13, 0))


def section_legacy_entry_points(ctx):
    """Legacy entry points next to their compared V40 forms, on the same loopback streams:
    SetRealDataCallBackEx vs SetRealDataCallBack (TCP preview), SetPlayDataCallBack vs
    SetPlayDataCallBack_V40 (playback by time) - the data each delivers - and
    PlayBackControl(handle, code, in DWORD, out DWORD*) vs PlayBackControl_V40 - result,
    output DWORD and the wire requests per control code."""
    import hashlib
    import preview_sdk_capture as pc
    import playback_sdk_capture as ps
    import playback_ext_sdk_capture as pe
    from localcamhub_app.cameras.hikvision import camera_native_playback as wire
    CB = C.WINFUNCTYPE(None, C.c_int32, C.c_uint32, C.c_void_p, C.c_uint32, C.c_uint32)
    CB_V40 = C.WINFUNCTYPE(None, C.c_int32, C.c_uint32, C.c_void_p, C.c_uint32, C.c_void_p)
    out = {}

    def collector():
        seen = []
        return seen, (lambda h, kind, data, size, user: seen.append((kind, C.string_at(data, size), user)))

    def summary(seen):
        return {'calls': len(seen), 'kinds': [k for k, _, _ in seen], 'users': sorted({u or 0 for _, _, u in seen}),
                'bytes_sha256': hashlib.sha256(b''.join(d for _, d, _ in seen)).hexdigest(), 'first_hex': seen[0][1][:48].hex() if seen else ''}
    preview = pc.Bench(ctx.sdk); ack = struct.pack('!4I', 16, 1, 1, 0)
    rows = {}
    for setter, shape in (('NET_DVR_SetRealDataCallBack', CB), ('NET_DVR_SetRealDataCallBackEx', CB)):
        stream = [.4, pc.IMKH] + [x for _ in range(8) for x in (.05, pc.PS_PACK)]
        with pc.StreamingDevice(open_reply=ack, stream=stream) as device, ctx.sdk.login(device) as uid:
            info = pc.preview_info(); info.hPlayWnd = None
            handle = preview.real_play(uid, C.byref(info), pc.REALDATA(0), None)
            seen, fn = collector(); cb = shape(fn); ctx.keep.append(cb)
            ok = ctx.sdk.fn(setter, [C.c_int32, shape, C.c_uint32], C.c_int32)(handle, cb, 0x55)
            time.sleep(1.5); preview.stop(handle)
            rows[setter] = {'set': ok, 'data': summary(list(seen))}
    out['preview_callbacks'] = rows
    rows = {}
    for setter, shape, user in (('NET_DVR_SetPlayDataCallBack', CB, 0x55), ('NET_DVR_SetPlayDataCallBack_V40', CB_V40, None)):
        with oracle.FakeDevice() as device, ctx.sdk.login(device) as uid:
            device.handlers.update({wire.OPEN_BY_TIME: ps.open_ok, wire.START: ps.media, wire.KEEPALIVE: lambda p, d: b''})
            start, end = ps.t(pe.START), ps.t(pe.END)
            handle = ctx.sdk.fn('NET_DVR_PlayBackByTime', [C.c_int32, C.c_int32, C.c_void_p, C.c_void_p, C.c_void_p], C.c_int32)(
                uid, 1, C.byref(start), C.byref(end), None)
            seen, fn = collector(); cb = shape(fn); ctx.keep.append(cb)
            ok = ctx.sdk.fn(setter, [C.c_int32, shape, C.c_uint32 if user is not None else C.c_void_p], C.c_int32)(handle, cb, user)
            control = ctx.sdk.fn('NET_DVR_PlayBackControl_V40', [C.c_int32, C.c_uint32, C.c_void_p, C.c_uint32, C.c_void_p, C.c_void_p], C.c_int32)
            control(handle, wire.PLAYSTART, None, 0, None, None); time.sleep(1.5)
            ctx.call('NET_DVR_StopPlayBack', [handle])
            rows[setter] = {'set': ok, 'data': summary(list(seen))}
    out['playback_callbacks'] = rows
    rows = {}
    for form in ('legacy', 'v40'):
        with oracle.FakeDevice() as device, ctx.sdk.login(device) as uid:
            device.handlers.update({wire.OPEN_BY_TIME: ps.open_ok, wire.START: ps.media_open, wire.KEEPALIVE: lambda p, d: b''})
            start, end = ps.t(pe.START), ps.t(pe.END)
            handle = ctx.sdk.fn('NET_DVR_PlayBackByTime', [C.c_int32, C.c_int32, C.c_void_p, C.c_void_p, C.c_void_p], C.c_int32)(
                uid, 1, C.byref(start), C.byref(end), None)
            steps = []
            for code, value in LEGACY_CONTROLS:
                device.take(); outv = C.c_uint32(0xEEEEEEEE)
                if form == 'legacy':
                    r = ctx.call('NET_DVR_PlayBackControl', [handle, code, value, C.addressof(outv)])
                else:
                    inbuf = ctx.buf(16); struct.pack_into('<I', inbuf, 0, value); length = C.c_uint32(0)
                    r = ctx.call('NET_DVR_PlayBackControl_V40', [handle, code, ctx.addr(inbuf) if code in (12,) else 0, 4 if code in (12,) else 0,
                                                                 C.addressof(outv), C.addressof(length)])
                time.sleep(.3)
                steps.append({'code': code, 'value': value, 'result': r, 'out': outv.value,
                              'requests': [{'command': p['command'], 'tail_hex': p['tail_hex']} for p in packets(device) if p['command'] != wire.KEEPALIVE]})
            ctx.call('NET_DVR_StopPlayBack', [handle])
            rows[form] = steps
    out['controls'] = rows
    return out


MESSAGE_PUSHES = ('v1_random_0', 'v30_random_0', 'v30_random_1', 'alarmhost_random_0', 'v40_io', 'v40_motion', 'v40_type2', 'heartbeat')


def section_message_callback_v30(ctx):
    """SetDVRMessageCallBack_V30 (void callback) next to the SDK-compared V31 on the alarm bench
    of tools/alarm_sdk_capture.py: SetupAlarmChan_V41, then the same synthetic pushes; per push
    the callback arguments each form received (command, alarmer, length, buffer, user)."""
    import alarm_sdk_capture as ac
    MSG_V30 = C.WINFUNCTYPE(None, C.c_int32, C.POINTER(ac.ALARMER), C.c_void_p, C.c_uint32, C.c_void_p)
    cases = {name: (kind, payload) for name, kind, payload, _extra in ac.push_cases() if name in MESSAGE_PUSHES}
    out = {}
    for form in ('V30', 'V31'):
        events = []; lock = threading.Lock()

        def record(command, alarmer, info, length, user):
            raw = C.string_at(info, length) if info and length else b''
            with lock:
                events.append({'command': command & 0xffffffff, 'alarmer': C.string_at(C.addressof(alarmer.contents), C.sizeof(ac.ALARMER)).hex(),
                               'length': length, 'buffer': raw.hex(), 'user': user or 0})
        if form == 'V30':
            cb = MSG_V30(lambda *a: record(*a)); ok = ctx.sdk.fn('NET_DVR_SetDVRMessageCallBack_V30', [MSG_V30, C.c_void_p], C.c_int32)(cb, C.c_void_p(0x66))
        else:
            cb = ac.MSG_V31(lambda *a: record(*a) or 1); ok = ctx.sdk.fn('NET_DVR_SetDVRMessageCallBack_V31', [ac.MSG_V31, C.c_void_p], C.c_int32)(cb, C.c_void_p(0x66))
        ctx.keep.append(cb)
        device = ac.Device()
        try:
            with ctx.sdk.login(device) as uid:
                handle = ctx.sdk.fn('NET_DVR_SetupAlarmChan_V41', [C.c_int32, C.c_void_p], C.c_int32)(uid, None)
                conn = device.armed.get(timeout=5); time.sleep(.3)
                with lock:
                    del events[:]
                rows = {}
                for name in MESSAGE_PUSHES:
                    kind, payload = cases[name]
                    conn.sendall(struct.pack('!2I', 8 + len(payload), kind) + payload); time.sleep(.4)
                    with lock:
                        rows[name] = list(events); del events[:]
                ctx.call('NET_DVR_CloseAlarmChan_V30', [handle])
        finally:
            device.close()
        out[form] = {'set': ok, 'pushes': rows, 'login_id': uid, 'device_port': device.port}
    out['payloads'] = {name: [cases[name][0], cases[name][1].hex()] for name in MESSAGE_PUSHES}
    return out


SAVE_PACKS = 12


def section_file_outputs(ctx):
    """Files the SDK writes from loopback streams: SaveRealData / SaveRealData_V30 /
    StopSaveRealData on TCP preview handles (without and with a hidden play window, save
    started before and after the IMKH header), PlayBackSaveData / StopPlayBackSave on a
    playback-by-time handle, CaptureJPEGPicture(user, channel, JPEGPARA, file) for synthetic
    replies. Per case the SDK result, error and the file (size, SHA-256, head, whether it is
    the stream as sent). Every file is a temporary file of the bench."""
    import hashlib
    import tempfile
    import preview_sdk_capture as pc
    import playback_sdk_capture as ps
    import playback_ext_sdk_capture as pe
    from localcamhub_app.cameras.hikvision import camera_native_playback as wire
    folder = tempfile.mkdtemp(prefix='fileout-'); out = {}
    preview = pc.Bench(ctx.sdk); window = _hidden_window(); ack = struct.pack('!4I', 16, 1, 1, 0)

    def describe(path, reference=None):
        if not os.path.exists(path):
            return None
        data = open(path, 'rb').read(); os.remove(path)
        row = {'size': len(data), 'sha256': hashlib.sha256(data).hexdigest(), 'head_hex': data[:48].hex()}
        if reference is not None:
            row['equals_reference'] = data == reference
            row['reference_prefix'] = reference.startswith(data); row['is_suffix_of_reference'] = reference.endswith(data)
        return row
    stream_bytes = pc.IMKH + pc.PS_PACK * SAVE_PACKS
    rows = {}
    for label, hwnd, when, api, trans in (('nowindow_after_header', 0, 'after', 'v1', None), ('window_after_header', window, 'after', 'v1', None),
                                          ('window_before_header', window, 'before', 'v1', None),
                                          ('window_v30_type0', window, 'after', 'v30', 0), ('window_v30_type1', window, 'after', 'v30', 1),
                                          ('window_v30_type2', window, 'after', 'v30', 2), ('window_v30_type3', window, 'after', 'v30', 3)):
        stream = [.6, pc.IMKH] + [x for _ in range(SAVE_PACKS) for x in (.08, pc.PS_PACK)]
        with pc.StreamingDevice(open_reply=ack, stream=stream) as device, ctx.sdk.login(device) as uid:
            info = pc.preview_info(); info.hPlayWnd = hwnd or None
            path = os.path.join(folder, '%s.bin' % label)
            handle = preview.real_play(uid, C.byref(info), pc.REALDATA(0), None)
            if when == 'after':
                time.sleep(.8)
            name = ctx.buf(1024, data=path.encode('mbcs'))
            saved = ctx.call('NET_DVR_SaveRealData', [handle, ctx.addr(name)]) if api == 'v1' else \
                ctx.call('NET_DVR_SaveRealData_V30', [handle, trans, ctx.addr(name)])
            time.sleep(.08 * SAVE_PACKS + 1.0)
            stopped = ctx.call('NET_DVR_StopSaveRealData', [handle]); stopped_again = ctx.call('NET_DVR_StopSaveRealData', [handle])
            preview.stop(handle)
            rows[label] = {'handle_ok': handle >= 0, 'save': saved, 'stop': stopped, 'stop_again': stopped_again,
                           'file': describe(path, stream_bytes)}
    with pc.StreamingDevice(open_reply=ack, stream=[.2, pc.IMKH]) as device, ctx.sdk.login(device) as uid:
        info = pc.preview_info(); info.hPlayWnd = window or None
        handle = preview.real_play(uid, C.byref(info), pc.REALDATA(0), None); time.sleep(.4)
        missing = os.path.join(folder, 'no_such_dir', 'x.bin')
        rows['missing_folder'] = {'save': ctx.call('NET_DVR_SaveRealData', [handle, ctx.addr(ctx.buf(1024, data=missing.encode('mbcs')))])}
        existing = os.path.join(folder, 'existing.bin'); open(existing, 'wb').write(b'\xab' * 5000)
        rows['existing_file'] = {'save': ctx.call('NET_DVR_SaveRealData', [handle, ctx.addr(ctx.buf(1024, data=existing.encode('mbcs')))])}
        time.sleep(.3); ctx.call('NET_DVR_StopSaveRealData', [handle])
        rows['existing_file']['file'] = describe(existing)
        rows['unknown_handle'] = {'save': ctx.call('NET_DVR_SaveRealData', [77, ctx.addr(ctx.buf(64, data=b'x'))]),
                                  'stop': ctx.call('NET_DVR_StopSaveRealData', [77])}
        preview.stop(handle)
    out['preview'] = rows; out['preview_stream_sha256'] = hashlib.sha256(stream_bytes).hexdigest()
    rows = {}
    playback_bytes = ps.SYSTEM + ps.MEDIA
    for label, when in (('before_start', 'before'), ('after_start', 'after')):
        with oracle.FakeDevice() as device, ctx.sdk.login(device) as uid:
            device.handlers.update({wire.OPEN_BY_TIME: ps.open_ok, wire.START: ps.media, wire.KEEPALIVE: lambda p, d: b''})
            start, end = ps.t(pe.START), ps.t(pe.END)
            handle = ctx.sdk.fn('NET_DVR_PlayBackByTime', [C.c_int32, C.c_int32, C.c_void_p, C.c_void_p, C.c_void_p], C.c_int32)(
                uid, 1, C.byref(start), C.byref(end), None)
            control = ctx.sdk.fn('NET_DVR_PlayBackControl_V40', [C.c_int32, C.c_uint32, C.c_void_p, C.c_uint32, C.c_void_p, C.c_void_p], C.c_int32)
            path = os.path.join(folder, 'pb_%s.bin' % label); name = ctx.buf(1024, data=path.encode('mbcs'))
            saved = None
            if when == 'before':
                saved = ctx.call('NET_DVR_PlayBackSaveData', [handle, ctx.addr(name)])
            control(handle, wire.PLAYSTART, None, 0, None, None)
            if when == 'after':
                time.sleep(.05); saved = ctx.call('NET_DVR_PlayBackSaveData', [handle, ctx.addr(name)])
            time.sleep(1.5)
            stopped = ctx.call('NET_DVR_StopPlayBackSave', [handle]); stopped_again = ctx.call('NET_DVR_StopPlayBackSave', [handle])
            ctx.call('NET_DVR_StopPlayBack', [handle])
            rows[label] = {'handle_ok': handle >= 0, 'save': saved, 'stop': stopped, 'stop_again': stopped_again,
                           'file': describe(path, playback_bytes)}
    with oracle.FakeDevice() as device, ctx.sdk.login(device) as uid:
        device.handlers.update({wire.OPEN_BY_TIME: ps.open_ok, wire.START: ps.media, wire.KEEPALIVE: lambda p, d: b''})
        start, end = ps.t(pe.START), ps.t(pe.END)
        handle = ctx.sdk.fn('NET_DVR_PlayBackByTime', [C.c_int32, C.c_int32, C.c_void_p, C.c_void_p, C.c_void_p], C.c_int32)(
            uid, 1, C.byref(start), C.byref(end), None)
        rows['never_saved'] = {'handle_ok': handle >= 0, 'stop': ctx.call('NET_DVR_StopPlayBackSave', [handle])}
        ctx.call('NET_DVR_StopPlayBack', [handle])
        rows['unknown_handle'] = {'save': ctx.call('NET_DVR_PlayBackSaveData', [77, ctx.addr(ctx.buf(64, data=b'x'))]),
                                  'stop': ctx.call('NET_DVR_StopPlayBackSave', [77])}
    out['playback'] = rows; out['playback_stream_sha256'] = hashlib.sha256(playback_bytes).hexdigest()
    jpeg = pc.synthetic_jpeg()
    replies = (('jpeg', oracle.frame(1, 1, jpeg)), ('not_jpeg', oracle.frame(1, 1, b'not a jpeg at all')), ('empty_ack', ACK),
               ('status13', oracle.frame(1, 13)), ('status0', oracle.frame(1, 0)), ('status2', oracle.frame(1, 2)), ('close', None))
    rows = {}
    capture_file = ctx.sdk.fn('NET_DVR_CaptureJPEGPicture', [C.c_int32, C.c_int32, C.POINTER(pc.JPEGPARA), C.c_char_p], C.c_int32)
    for label, reply in replies:
        for prior in ('none', 'existing'):
            with oracle.FakeDevice({pc.JPEG: (lambda packet, device, reply=reply: reply)}) as device, ctx.sdk.login(device) as uid:
                path = os.path.join(folder, 'cap_%s_%s.jpg' % (label, prior))
                if prior == 'existing':
                    open(path, 'wb').write(b'\xab' * 5000)
                device.take(); para = pc.JPEGPARA(0xFF, 0)
                ok = capture_file(uid, 1, C.byref(para), path.encode('mbcs')); error = ctx.sdk.last_error() if not ok else 0
                time.sleep(.1)
                requests = [{'command': p['command'], 'tail_hex': p['tail_hex']} for p in packets(device) if p['command'] == pc.JPEG]
                rows['%s/%s' % (label, prior)] = {'ok': ok, 'err': error, 'requests': requests, 'file': describe(path, jpeg)}
    with oracle.FakeDevice({pc.JPEG: lambda packet, device: oracle.frame(1, 1, jpeg)}) as device, ctx.sdk.login(device) as uid:
        missing = os.path.join(folder, 'no_such_dir', 'x.jpg'); device.take()
        ok = capture_file(uid, 1, C.byref(pc.JPEGPARA(0xFF, 0)), missing.encode('mbcs'))
        rows['missing_folder'] = {'ok': ok, 'err': ctx.sdk.last_error() if not ok else 0, 'requests': len(packets(device))}
    capture_new = ctx.sdk.fn('NET_DVR_CaptureJPEGPicture_NEW', [C.c_int32, C.c_int32, C.POINTER(pc.JPEGPARA), C.c_void_p, C.c_uint32,
                                                               C.POINTER(C.c_uint32)], C.c_int32)
    new_rows = {}
    for label, reply in (('status13', oracle.frame(1, 13)), ('status13_with_body', oracle.frame(1, 13, b'xyz')), ('jpeg', oracle.frame(1, 1, jpeg))):
        with oracle.FakeDevice({pc.JPEG: (lambda packet, device, reply=reply: reply)}) as device, ctx.sdk.login(device) as uid:
            buffer = ctx.buf(1 << 16, fill=0xEE); returned = C.c_uint32(0)
            ok = capture_new(uid, 1, C.byref(pc.JPEGPARA(0xFF, 0)), buffer, 1 << 16, C.byref(returned))
            new_rows[label] = {'ok': ok, 'err': ctx.sdk.last_error() if not ok else 0, 'returned': returned.value}
    out['capture_jpeg_new'] = new_rows
    out['capture_jpeg'] = rows; out['jpeg_sha256'] = hashlib.sha256(jpeg).hexdigest(); out['jpeg_hex'] = jpeg.hex()
    for leftover in os.listdir(folder):
        os.remove(os.path.join(folder, leftover))
    os.rmdir(folder)
    return out


RULE_FLOATS = (0.0, 0.1, 0.25, 0.5, 0.9999, 1.0, 1.5, 0.0005, 0.0015, 0.0025, 0.0045, 2.0, 65.0, 65.535, 66.0, 100.0, -0.5, -0.0, -1e-9,
               1e-9, 1e6, 1e9, float('nan'), float('inf'), float('-inf'))


LARGE_FLOATS = (214.824, 214.825, 214.826, -214.825, 238616.64, -238616.64, 2147483.5, 2147483.648, 2147484.0, 4294967.296,
                61466844.0, -61466844.0, 123456.789, 99999.9995, 65536.0, 1048576.5, 1e7, -1e7, 3.0e12, 9.2e15, 9.3e15,
                1e17, -1e17, 1e30)  # 64-bit float-to-integer edges of the thousandths rule


def position_rule_inputs(form='v30'):
    """label -> (channel, position, structure): synthetic, deterministic. 'v30': 4096 bytes,
    rules 392 bytes apart; 'v41': 5172 bytes, rules 620 bytes apart."""
    size, stride = (4096, 392) if form == 'v30' else (5172, 620)
    rng = random.Random(20261130 if form == 'v30' else 20261201); out = {}
    out['zero'] = (1, 0, bytes(size))
    for k in range(12):
        data = bytearray(rng.randbytes(size))
        for rule in range(8):
            start = 108 + stride * rule + 132
            for slot in range(8):
                struct.pack_into('<f', data, start + 4 * slot, rng.choice(RULE_FLOATS) if k % 3 else rng.uniform(0, 1.2))
        out['random%d' % k] = (rng.choice((1, 2, 33)), rng.choice((0, 1, 7)), bytes(data))
    out['raw_random'] = (1, 1, rng.randbytes(size))  # random floats as they come (mostly invalid rectangles)
    data = bytearray(size)
    for rule in range(8):  # large x / y (no size check on them), valid w / h
        start = 108 + stride * rule + 132
        for slot in range(8):
            value = LARGE_FLOATS[(8 * rule + slot) % len(LARGE_FLOATS)] if slot % 4 < 2 else 0.5
            struct.pack_into('<f', data, start + 4 * slot, value)
    out['large_xy'] = (1, 1, bytes(data))
    return out


def section_position_rule(ctx):
    """SetPositionRule(user, channel, position, structure) and _V41 on a loopback fake device
    (ACK to everything): the wire packet (bytes 30.. = header bytes 30:32 + tail) per input,
    to compare the native serializer of camera_native_devfam_vca with."""
    import fn_preview_alarm_sdk_capture as raw
    out = {}
    for name in ('NET_DVR_SetPositionRule', 'NET_DVR_SetPositionRule_V41'):
        rows = {}
        with raw.Device() as device, ctx.sdk.login(device) as uid:
            for label, (channel, position, data) in position_rule_inputs('v41' if name.endswith('_V41') else 'v30').items():
                device.take()
                r = ctx.call(name, [uid, channel, position, ctx.addr(ctx.buf(8192, data=data))])
                sent = [p for p in device.take() if struct.unpack_from('!I', p, 12)[0] == 0x100066]
                rows[label] = {'result': r, 'channel': channel, 'position': position,
                               'command': struct.unpack_from('!I', sent[0], 12)[0] if sent else None,
                               'family': struct.unpack_from('!I', sent[0], 4)[0] if sent else None,
                               'wire_hex': sent[0][30:].hex() if sent else None}
        out[name] = rows
    return out


def position_rule_bodies(set_rows):
    """label -> GetPositionRule reply body: the SetPositionRule wire of each captured structure
    from its size word on (wire bytes 10..), plus three random bodies with the size word 1908."""
    rng = random.Random(20261201); bodies = {}
    for label, row in sorted(set_rows.items()):
        bodies['set_' + label] = bytes.fromhex(row['wire_hex'])[10:]
    for k in range(3):
        body = bytearray(rng.randbytes(1908)); struct.pack_into('!I', body, 0, 1908); bodies['random%d' % k] = bytes(body)
    return bodies


def section_position_rule_get(ctx):
    """GetPositionRule(user, channel, position, output) answered with each body of
    position_rule_bodies (needs the 'position_rule' section in the fixture): the output
    structure (3236 bytes) with the caller buffer prefilled 0xEE and 0x11 (bytes equal to the
    fill in both runs were not written)."""
    import fn_preview_alarm_sdk_capture as raw
    sections = json.loads(FIXTURE.read_text(encoding='utf-8'))['sections']
    bodies = position_rule_bodies(sections['position_rule']['NET_DVR_SetPositionRule'])
    out = {}
    for name in ('NET_DVR_GetPositionRule', 'NET_DVR_GetPositionRule_V41'):
        rows = {}
        state = {}

        def handler(conn, packet, device, state=state):
            conn.sendall(oracle.frame(1, 1, state['body'])); return True
        with raw.Device({0x100067: handler}) as device, ctx.sdk.login(device) as uid:
            for label, body in bodies.items():
                state['body'] = body; runs = []
                for fill in (0xEE, 0x11):
                    buf = ctx.buf(8192, fill=fill)
                    r = ctx.call(name, [uid, 1, 0, ctx.addr(buf)]); runs.append((r, buf.raw[:5200]))
                (r1, a), (r2, b) = runs
                written = bytes(x if x == y else 0 for x, y in zip(a, b))
                untouched = [k for k in range(5200) if a[k] != b[k]]
                rows[label] = {'result': r1, 'result2': r2, 'output_hex': written[:5200].hex(),
                               'untouched_runs': _runs(untouched)}
        out[name] = rows
    return out


def _runs(indexes):
    out = []
    for k in indexes:
        if out and out[-1][1] == k:
            out[-1][1] = k + 1
        else:
            out.append([k, k + 1])
    return out


def smart_picture_cases():
    """label -> list of block-27 payloads (BE32 count + 368-byte records): synthetic, deterministic."""
    rng = random.Random(20261202); out = {}

    def record(word=None, rect=None):
        data = bytearray(rng.randbytes(368))
        if word is not None:
            struct.pack_into('!H', data, 90, word)
        if rect is not None:
            struct.pack_into('!4H', data, 120, *rect)
        return bytes(data)
    out['zero'] = [struct.pack('!I', 1) + bytes(368)]
    out['random3'] = [struct.pack('!I', 3) + b''.join(record() for _ in range(3))]
    out['words'] = [struct.pack('!I', 5) + b''.join(record(word=w) for w in (0, 7, 253, 255, 256))]
    out['rects'] = [struct.pack('!I', 3) + b''.join(record(rect=r) for r in ((0, 1, 500, 1000), (65535, 1, 2, 3), (123, 456, 789, 1011)))]
    out['partial'] = [struct.pack('!I', 1) + record() + record()[:184]]
    out['two_blocks'] = [struct.pack('!I', 1) + record(), struct.pack('!I', 9) + record()]
    out['count_zero'] = [struct.pack('!I', 0) + record()]
    for chunk in range(5):  # every union value 0..24 of the BE WORD at 76, five per block
        kinds = range(5 * chunk, 5 * chunk + 5)
        payload = b''
        for kind in kinds:
            data = bytearray(record(word=rng.choice((0, 9, 300)), rect=(rng.randrange(65536) for _ in range(4))))
            struct.pack_into('!H', data, 76, kind)
            struct.pack_into('!6H', data, 80, *(rng.randrange(65536) for _ in range(6)))
            payload += bytes(data)
        out['union%d' % chunk] = [struct.pack('!I', 5) + payload]
    return out


def section_smart_picture(ctx):
    """SmartSearchPicture (0x01-filled condition, union selector 0) then FindNextSmartPicture
    until it stops, per smart_picture_cases: the states and the 368 bytes each result writes
    (caller buffer prefilled 0xEE)."""
    import fn_preview_alarm_sdk_capture as raw
    state = {}

    def handler(conn, packet, device):
        conn.sendall(ACK); conn.sendall(oracle.block(25))
        for payload in state['payloads']:
            conn.sendall(oracle.block(27, payload))
        conn.sendall(oracle.block(26)); return True
    condition = bytearray([1]) * 1024; struct.pack_into('<H', condition, 148, 0)
    out = {}
    with raw.Device({0x1110ce: handler}) as device, ctx.sdk.login(device) as uid:
        for label, payloads in smart_picture_cases().items():
            state['payloads'] = payloads
            handle = ctx.call('NET_DVR_SmartSearchPicture', [uid, ctx.addr(ctx.buf(2048, data=bytes(condition)))])
            results = []
            if handle.get('ret', -1) >= 0:
                for _ in range(8):
                    buf = ctx.buf(4096, fill=0xEE); st = 1002; deadline = time.monotonic() + 2
                    while st == 1002 and time.monotonic() < deadline:
                        st = ctx.call('NET_DVR_FindNextSmartPicture', [handle['ret'], ctx.addr(buf)])['ret']
                        if st == 1002:
                            time.sleep(.01)
                    results.append({'state': st, 'output_hex': buf.raw[:368].hex() if st == 1000 else None,
                                    'written_past_368': buf.raw[368:400] != b'\xee' * 32})
                    if st != 1000:
                        break
                ctx.call('NET_DVR_CloseSmartSearchPicture', [handle['ret']])
            out[label] = {'open': handle, 'results': results}
    return out


def snap_picture_cases():
    """label -> (opener, list of block-27 payloads: BE32 count + 6196-byte records): synthetic, deterministic."""
    rng = random.Random(20261203); out = {}

    def record(length=None):
        data = bytearray(rng.randbytes(6196))
        if length is not None:
            struct.pack_into('!I', data, 4, length)
        return bytes(data)
    find, advance = 'NET_DVR_FindSnapPicture', 'NET_DVR_AdvanceFindSnapPicture'
    out['zero'] = (find, [struct.pack('!I', 1) + bytes(6196)])
    out['lengths'] = (find, [struct.pack('!I', 8) + b''.join(record(n) for n in (0, 1, 100, 6143, 6144, 6145, 0x10000, 0xFFFFFFFF))])
    out['random3'] = (find, [struct.pack('!I', 3) + b''.join(record() for _ in range(3))])
    out['partial'] = (find, [struct.pack('!I', 1) + record(500) + record(500)[:3100]])
    out['two_blocks'] = (find, [struct.pack('!I', 1) + record(200), struct.pack('!I', 9) + record(6144)])
    out['count_zero'] = (find, [struct.pack('!I', 0) + record(300)])
    out['short_block'] = (find, [struct.pack('!I', 1) + record(10)[:6195]])
    out['advance'] = (advance, [struct.pack('!I', 2) + record(77) + record(6000)])
    return out


def section_snap_picture(ctx):
    """FindSnapPicture / AdvanceFindSnapPicture (zero condition) then FindNextSnapPic until it
    stops, per snap_picture_cases: the states and the 6196 bytes each result writes (caller
    buffer prefilled 0xEE), and whether anything past them was written."""
    import fn_preview_alarm_sdk_capture as raw
    state = {}

    def handler(conn, packet, device):
        conn.sendall(ACK); conn.sendall(oracle.block(25))
        for payload in state['payloads']:
            conn.sendall(oracle.block(27, payload))
        conn.sendall(oracle.block(26)); return True
    out = {}
    with raw.Device({0x11500a: handler, 0x11500b: handler}) as device, ctx.sdk.login(device) as uid:
        for label, (opener, payloads) in snap_picture_cases().items():
            state['payloads'] = payloads
            handle = ctx.call(opener, [uid, ctx.addr(ctx.buf(1024))])
            results = []
            if handle.get('ret', -1) >= 0:
                for _ in range(12):
                    buf = ctx.buf(8192, fill=0xEE); st = 1002; deadline = time.monotonic() + 2
                    while st == 1002 and time.monotonic() < deadline:
                        st = ctx.call('NET_DVR_FindNextSnapPic', [handle['ret'], ctx.addr(buf)])['ret']
                        if st == 1002:
                            time.sleep(.01)
                    results.append({'state': st, 'output_hex': buf.raw[:6196].hex() if st == 1000 else None,
                                    'written_past_6196': buf.raw[6196:8192] != b'\xee' * 1996})
                    if st != 1000:
                        break
                ctx.call('NET_DVR_FindSnapPicClose', [handle['ret']])
            out[label] = {'open': handle, 'results': results}
    return out


def detect_image_request_cases():
    """label -> (216-byte structure without the pointer at 184, picture): synthetic, deterministic."""
    rng = random.Random(20261204); out = {}

    def structure(floats=None, rects=None, length=0, size=216, seed_bytes=True):
        data = bytearray(rng.randbytes(216) if seed_bytes else bytes(216))
        struct.pack_into('<I', data, 0, size)
        struct.pack_into('<8f', data, 32, *(rects if rects is not None else [rng.uniform(0, 30) for _ in range(8)]))
        struct.pack_into('<20f', data, 68, *(floats if floats is not None else [rng.uniform(-70, 70) for _ in range(20)]))
        struct.pack_into('<I', data, 160, length); data[184:192] = bytes(8)
        return bytes(data)

    def picture(n):
        return rng.randbytes(n)
    out['zero'] = (struct.pack('<I', 216) + bytes(212), b'')
    for k in range(4):
        n = (0, 1, 1000, 60000)[k]
        out['random%d' % k] = (structure(length=n), picture(n))
    edge = [0.0025, 0.0045, 0.0235, 12.3456, -0.0004, -0.0014, 6.5535, 6.5537, 66.51393884019294, 65.536,
            float('nan'), 1e10, -1.0, float('inf'), float('-inf'), -0.0, 65.5355, 0.0005, 3.4e38, -32.769]
    out['edge_floats'] = (structure(floats=edge, length=3), picture(3))
    for label, rects in (('rect_first_negative', [1, 2, -0.5, 3, 4, 5, 6, 7]), ('rect_second_big', [1, 2, 3, 4, 5, 6, 65.536, 7]),
                         ('rect_first_big_h', [1, 2, 3, 65.5355, 5, 6, 7, 8]), ('rect_edge_ok', [1, 2, 65.535, 0.0, 5, 6, 7, 65.535]),
                         ('rect_nan', [float('nan'), 2, float('nan'), 3, 4, 5, 6, 7]), ('rect_negative_zero', [1, 2, -0.0, 3, 4, 5, 6, 7])):
        out[label] = (structure(rects=rects), b'')
    for size in (0, 215, 217, 0xFFFFFFFF):
        out['size_%x' % size] = (structure(size=size), b'')
    out['large_floats'] = (structure(floats=list(LARGE_FLOATS[:20]), length=2), picture(2))
    out['large_floats_2'] = (structure(floats=list(LARGE_FLOATS[20:]) + list(LARGE_FLOATS[:16]), length=2), picture(2))
    out['large_rects'] = (structure(rects=[238616.64, 61466844.0, 1.0, 2.0, 214.825, -1e17, 3.0, 4.0]), b'')
    return out


def detect_image_reply_cases():
    """label -> raw reply frame bytes from the fake device (after the request)."""
    rng = random.Random(20261205); out = {}

    def body(lengths=(), head_random=True, extra=b''):
        data = bytearray(rng.randbytes(1112) if head_random else bytes(1112))
        struct.pack_into('!I', data, 0, 1112)
        lengths = list(lengths) + [0] * (30 - len(lengths))
        for k, n in enumerate(lengths):
            struct.pack_into('!I', data, 32 + 36 * k, n)
        return bytes(data) + b''.join(rng.randbytes(n) for n in lengths) + extra

    def frame(payload, status=1):
        return struct.pack('!4I', 16 + len(payload), 1, status, 0) + payload
    out['zero'] = frame(struct.pack('!I', 1112) + bytes(1108))
    out['random_no_pictures'] = frame(body())
    out['pictures'] = frame(body([16, 0, 7, 1000] + [0] * 25 + [3]))
    out['all_pictures'] = frame(body([rng.randrange(1, 200) for _ in range(30)]))
    out['extra_bytes'] = frame(body([5], extra=b'\x99' * 37))
    out['short_1111'] = frame(struct.pack('!I', 1112) + bytes(1107))
    out['size_word_1116'] = frame(struct.pack('!I', 1116) + bytes(1112))
    out['size_word_0'] = frame(bytes(1112))
    out['ack_only'] = frame(b'')
    for status in (0, 2, 13, 23):
        out['status_%d' % status] = frame(b'', status)
    return out


def section_detect_image(ctx):
    """DetectImage and DetectImage_V50: the request for each detect_image_request_cases structure
    (a valid empty reply), then each detect_image_reply_cases reply for the zero structure: result,
    the result (1712 bytes, V50 2672) written into a 0xEE-filled structure whose record picture
    pointers (+48, V50 +80) lead to 0xEE-filled 64 KiB buffers, and the bytes written into each."""
    import fn_preview_alarm_sdk_capture as raw
    state = {'reply': None}; seen = []

    def handler(conn, packet, device):
        seen.append(packet)
        conn.sendall(state['reply']); return True
    ok = struct.pack('!4I', 16 + 1112, 1, 1, 0) + struct.pack('!I', 1112) + bytes(1108)
    out = {}
    with raw.Device({0x115003: handler}) as device, ctx.sdk.login(device) as uid:
        for name in ('NET_DVR_DetectImage', 'NET_DVR_DetectImage_V50'):
            requests = {}
            for label, (data, image) in detect_image_request_cases().items():
                state['reply'] = ok; del seen[:]
                s = ctx.buf(216, data=data); pic = ctx.buf(max(len(image), 1), data=image)
                if image:
                    struct.pack_into('<Q', s, 184, ctx.addr(pic))
                result = ctx.call(name, [uid, ctx.addr(s), ctx.addr(ctx.buf(4096))])
                time.sleep(.05)
                requests[label] = {'result': result, 'packets': len(seen),
                                   'wire_hex': seen[0][30:].hex() if seen else None, 'command': struct.unpack_from('!I', seen[0], 12)[0] if seen else None}
            replies = {}
            size, stride, pointer = {'NET_DVR_DetectImage': (1712, 56, 48), 'NET_DVR_DetectImage_V50': (2672, 88, 80)}[name]
            for label, reply in detect_image_reply_cases().items():
                state['reply'] = reply
                s = ctx.buf(216, data=struct.pack('<I', 216) + bytes(212))
                result_buf = ctx.buf(4096, fill=0xEE); slots = []
                for k in range(30):
                    b = ctx.buf(65536, fill=0xEE); slots.append(b); struct.pack_into('<Q', result_buf, 32 + stride * k + pointer, ctx.addr(b))
                before = result_buf.raw[:]
                result = ctx.call(name, [uid, ctx.addr(s), ctx.addr(result_buf)])
                after = result_buf.raw
                for k in range(30):  # the pointers are addresses of this run: blank them out
                    at = 32 + stride * k + pointer
                    after = after[:at] + bytes(8) + after[at + 8:]
                lengths = []
                body = reply[16:]
                if len(body) >= 1112:
                    lengths = [struct.unpack_from('!I', body, 32 + 36 * k)[0] for k in range(30)]
                replies[label] = {'result': result, 'result_hex': after[:size].hex(), 'written_past_result': after[size:] != before[size:],
                                  'pictures_hex': [slots[k].raw[:n].hex() for k, n in enumerate(lengths)] if result.get('ret') == 1 else None,
                                  'slots_past_length_untouched': all(slots[k].raw[n:65536] == b'\xee' * (65536 - n) for k, n in enumerate(lengths))
                                  if lengths and result.get('ret') == 1 else None}
            out[name] = {'requests': requests, 'replies': replies}
    return out


def sms_list_cases():
    """label -> (start time, end time, buffer size, reply frame): synthetic, deterministic."""
    rng = random.Random(20261206); out = {}

    def body(count, records=None, extra=b''):
        head = rng.randbytes(4) + struct.pack('!I', count) + rng.randbytes(8)
        return head + b''.join(rng.randbytes(20) for _ in range(count if records is None else records)) + extra

    def frame(payload, status=1):
        return struct.pack('!4I', 16 + len(payload), 1, status, 0) + payload

    def times():
        return rng.randbytes(8), rng.randbytes(8)
    for label, size, reply in (('zero_times_empty', 65536, frame(b'')), ('count0', 65536, frame(body(0))),
                               ('count1', 65536, frame(body(1))), ('count3_extra', 65536, frame(body(3, extra=rng.randbytes(13)))),
                               ('count50', 65536, frame(body(50))), ('buffer_0_count0', 0, frame(body(0))),
                               ('buffer_60_count3', 60, frame(body(3))), ('buffer_61_count3', 61, frame(body(3))),
                               ('buffer_20_count1', 20, frame(body(1))), ('buffer_21_count1', 21, frame(body(1))),
                               ('status0', 65536, frame(b'', 0)), ('status2', 65536, frame(b'', 2)), ('status13', 65536, frame(b'', 13)),
                               ('status23', 65536, frame(b'', 23)), ('status47', 65536, frame(b'', 47)),
                               ('status13_body', 65536, frame(body(1), 13))):
        start, end = (bytes(8), bytes(8)) if label == 'zero_times_empty' else times()
        out[label] = (start, end, size, reply)
    return out


def section_sms_list(ctx):
    """GetSmsListInfo(user, start, end, list) on the private login for each sms_list_cases case:
    the request, the result, the first 40 bytes of the list structure (0xEE-filled, buffer
    pointer at +16 blanked, size at +24) and the bytes written into the 0xEE-filled buffer; plus
    a NULL buffer pointer (error 17, nothing sent)."""
    state = {}
    device = oracle.FakeDevice({0x111307: lambda packet, dev: [state['reply']]})
    out = {}
    fn = ctx.sdk.fn('NET_DVR_GetSmsListInfo', [oracle.I32, C.c_void_p, C.c_void_p, C.c_void_p], oracle.I32)
    with device, ctx.sdk.login(device) as uid:
        def call(start, end, size, null_buffer=False):
            buffer = ctx.buf(65536, fill=0xEE)
            structure = bytearray([0xEE]) * 64
            struct.pack_into('<QI', structure, 16, 0 if null_buffer else ctx.addr(buffer), size)
            listing = ctx.buf(64, data=bytes(structure))
            with device.lock:
                device.requests.clear()
            ctx.sdk.fn('NET_DVR_GetLastError', [], oracle.U32)
            ret = fn(uid, ctx.addr(ctx.buf(8, data=start)), ctx.addr(ctx.buf(8, data=end)), ctx.addr(listing))
            err = ctx.sdk.last_error(); time.sleep(.05)
            with device.lock:
                sent = [packet for _t, command, packet in device.requests if command == 0x111307]
            after = bytearray(listing.raw[:40]); after[16:24] = bytes(8)
            written = buffer.raw.rstrip(b'\xee')
            return {'result': {'ret': ret, 'err': err}, 'packets': len(sent), 'wire_hex': sent[0][30:].hex() if sent else None,
                    'structure_hex': bytes(after).hex(), 'buffer_hex': buffer.raw[:max(len(written), 1)].hex() if ret == 1 else None,
                    'buffer_written': len(written)}
        for label, (start, end, size, reply) in sms_list_cases().items():
            state['reply'] = reply
            out[label] = call(start, end, size)
        state['reply'] = struct.pack('!4I', 16, 1, 1, 0)
        out['null_buffer'] = call(bytes(8), bytes(8), 65536, null_buffer=True)
    return out


# name -> (wire, fixed body size, result size, length fields (body offset, result offset) in picture order,
#          result picture pointer offsets in the same order)
FACE_PICTURE_FORMS = {
    'NET_DVR_FindMatchPicture': (0x115025, 84, 96, ((16, 16),), (88,)),
    'NET_DVR_GetFaceMatchPic': (0x11500d, 32, 48, ((4, 4), (8, 8)), (32, 40)),
    'NET_DVR_GetBlockListPicture': (0x115005, 308, 512, tuple(x for k in range(10) for x in ((28 + 28 * k, 32 + 48 * k), (32 + 28 * k, 36 + 48 * k))),
                                    tuple(x for k in range(10) for x in (64 + 48 * k, 72 + 48 * k))),
}


def face_picture_cases(name):
    """label -> reply frame for one of FACE_PICTURE_FORMS: synthetic, deterministic."""
    _wire, size, _result, lengths, _pointers = FACE_PICTURE_FORMS[name]
    rng = random.Random('face-pictures:' + name); out = {}

    def body(picture_lengths, random_fields=True, extra=b'', word=None):
        data = bytearray(rng.randbytes(size) if random_fields else bytes(size))
        struct.pack_into('!I', data, 0, size if word is None else word)
        for (at, _r), n in zip(lengths, picture_lengths):
            struct.pack_into('!I', data, at, n)
        return bytes(data) + b''.join(rng.randbytes(n) for n in picture_lengths) + extra

    def frame(payload, status=1):
        return struct.pack('!4I', 16 + len(payload), 1, status, 0) + payload
    count = len(lengths)
    out['zero'] = frame(body([0] * count, random_fields=False))
    out['random_no_pictures'] = frame(body([0] * count))
    out['pictures'] = frame(body([rng.randrange(1, 300) for _ in range(count)]))
    out['some_pictures'] = frame(body([rng.choice((0, 0, 17, 1000)) for _ in range(count)]))
    out['pictures_extra'] = frame(body([5] * count, extra=rng.randbytes(29)))
    out['size_word_plus4'] = frame(body([0] * count, extra=bytes(4), word=size + 4))
    out['size_word_zero'] = frame(body([0] * count, word=0))
    out['ack_only'] = frame(b'')
    for status in (0, 2, 13, 23):
        out['status_%d' % status] = frame(b'', status)
    return out


def section_face_pictures(ctx):
    """FindMatchPicture (zero 1024-byte condition), GetFaceMatchPic (36-byte condition, dwSize 36)
    and GetBlockListPicture (channel 1), each with every face_picture_cases reply: the request,
    the result, the result structure (1 MiB output filled with 0xEE, picture pointers leading to
    0xEE-filled 64 KiB buffers, then blanked) and the bytes written into each picture buffer."""
    import fn_preview_alarm_sdk_capture as raw
    state = {}; seen = []

    def handler(conn, packet, device):
        seen.append(packet); conn.sendall(state['reply']); return True
    out = {}
    handlers = {form[0]: handler for form in FACE_PICTURE_FORMS.values()}
    with raw.Device(handlers) as device, ctx.sdk.login(device) as uid:
        for name, (wire, size, result_size, lengths, pointers) in FACE_PICTURE_FORMS.items():
            rows = {}
            for label, reply in face_picture_cases(name).items():
                state['reply'] = reply; del seen[:]
                result_buf = ctx.buf(1 << 20, fill=0xEE); slots = []
                for at in pointers:
                    b = ctx.buf(65536, fill=0xEE); slots.append(b); struct.pack_into('<Q', result_buf, at, ctx.addr(b))
                if name == 'NET_DVR_GetBlockListPicture':
                    args = [uid, 1, ctx.addr(result_buf)]
                else:
                    condition = ctx.buf(1024, data=struct.pack('<I', 36) if name == 'NET_DVR_GetFaceMatchPic' else b'')
                    args = [uid, ctx.addr(condition), ctx.addr(result_buf)]
                result = ctx.call(name, args); time.sleep(.03)
                after = bytearray(result_buf.raw[:result_size + 64])
                for at in pointers:
                    after[at:at + 8] = bytes(8)
                body = reply[16:]
                declared = [struct.unpack_from('!I', body, at)[0] for at, _r in lengths] if len(body) >= size else []
                rows[label] = {'result': result, 'packets': len(seen), 'wire_hex': seen[0][30:].hex() if seen else None,
                               'command': struct.unpack_from('!I', seen[0], 12)[0] if seen else None,
                               'result_hex': bytes(after[:result_size]).hex(), 'written_past_result': bytes(after[result_size:]) != b'\xee' * 64,
                               'pictures_hex': [slots[k].raw[:n].hex() for k, n in enumerate(declared)] if result.get('ret') == 1 and declared else None,
                               'buffers_past_length_untouched': all(slots[k].raw[n:] == b'\xee' * (65536 - n) for k, n in enumerate(declared))
                               if result.get('ret') == 1 and declared else None}
                ctx.keep.clear()
            out[name] = rows
    return out


def dial_param_set_cases():
    """label -> (first request byte, structure source, reply frame); structure source is
    ('get', 292-byte GetDialParam reply body) or ('raw', 532 bytes). Synthetic, deterministic."""
    rng = random.Random(20261207); out = {}
    ack = struct.pack('!4I', 16, 1, 1, 0)

    def raw(edits=(), size=532):
        data = bytearray(532); struct.pack_into('<I', data, 0, size)
        for at, text in edits:
            data[at:at + len(text)] = text
        return ('raw', bytes(data))
    for k in range(4):
        out['from_get%d' % k] = (rng.randrange(256), ('get', rng.randbytes(292)), ack)
    out['zero'] = (1, raw(), ack)
    out['random_copies'] = (7, ('raw', struct.pack('<I', 532) + rng.randbytes(144) + bytes(288) + rng.randbytes(96)), ack)
    for label, at, text in (('v4_full', 148, b'255.255.255.255'), ('v4_zeros', 148, b'127.000.000.001'), ('v4_decimal', 292, b'01.02.03.010'),
                            ('v6_loop', 164, b'::1'), ('v6_mapped', 308, b'::ffff:1.2.3.4'), ('v6_upper', 164, b'FE80::ABCD'),
                            ('v6_full', 308, b'1:2:3:4:5:6:7:8'),
                            ('lenient_v4_space', 148, b' 1.2.3.4'), ('lenient_v4_suffix', 292, b'1.2.3.4x'), ('bad_v4_range', 148, b'256.1.1.1'),
                            ('bad_v6', 164, b'garbage'), ('bad_v6_double', 308, b'1::2::3')):
        out[label] = (1, raw([(at, text)]), ack)
    for size in (0, 531, 533):
        out['size_%d' % size] = (1, raw(size=size), ack)
    for status in (0, 2, 13, 23):
        out['status_%d' % status] = (1, raw(), struct.pack('!4I', 16, 1, status, 0))
    out['ack_with_body'] = (1, raw(), struct.pack('!4I', 24, 1, 1, 0) + bytes(8))
    return out


def section_dial_param_set(ctx):
    """SetDialParam(user, dial request, NET_DVR_DIALPARAM) for each dial_param_set_cases case (the
    'get' structures are first produced by GetDialParam from that reply body): request, result."""
    state = {}
    device = oracle.FakeDevice({0x111302: lambda packet, dev: [oracle.frame(1, 1, state['get_body'])],
                                0x111303: lambda packet, dev: [state['reply']]})
    get = ctx.sdk.fn('NET_DVR_GetDialParam', [oracle.I32, C.c_void_p, C.c_void_p], oracle.I32)
    put = ctx.sdk.fn('NET_DVR_SetDialParam', [oracle.I32, C.c_void_p, C.c_void_p], oracle.I32)
    out = {}
    with device, ctx.sdk.login(device) as uid:
        for label, (first, (kind, data), reply) in dial_param_set_cases().items():
            structure = data
            if kind == 'get':
                state['get_body'] = data; result = ctx.buf(4096)
                assert get(uid, ctx.addr(ctx.buf(64, data=bytes([1]))), ctx.addr(result)) == 1
                structure = result.raw[:532]
            state['reply'] = reply
            with device.lock:
                device.requests.clear()
            ctx.sdk.fn('NET_DVR_GetLastError', [], oracle.U32)
            ret = put(uid, ctx.addr(ctx.buf(64, data=bytes([first]))), ctx.addr(ctx.buf(4096, data=structure)))
            err = ctx.sdk.last_error(); time.sleep(.05)
            with device.lock:
                sent = [packet for _t, command, packet in device.requests if command == 0x111303]
            out[label] = {'result': {'ret': ret, 'err': err}, 'packets': len(sent), 'structure_hex': bytes(structure).hex(),
                          'wire_hex': sent[0][30:].hex() if sent else None}
    return out


def picture_v50_cases():
    """label -> dict(name bytes or None, buffer size, length pointer, reserved fill, NULL buffer, reply frame)."""
    rng = random.Random(20261208); out = {}
    picture = rng.randbytes(5000)

    def frame(payload, status=1):
        return struct.pack('!4I', 16 + len(payload), 1, status, 0) + payload

    def case(name=b'ch01_test.jpg', size=65536, length_pointer=True, reserved=0, null_buffer=False, reply=None):
        return {'name': name, 'size': size, 'length_pointer': length_pointer, 'reserved': reserved, 'null_buffer': null_buffer,
                'reply': frame(picture[:22]) if reply is None else reply}
    out['basic'] = case()
    out['no_length_pointer'] = case(length_pointer=False)
    out['name_1'] = case(name=b'a')
    out['name_99'] = case(name=bytes(rng.randrange(0x21, 0x7f) for _ in range(99)))
    out['name_200'] = case(name=b'n' * 200)
    out['name_201'] = case(name=b'n' * 201)
    out['name_empty'] = case(name=b'')
    out['name_null'] = case(name=None)
    out['buffer_null'] = case(null_buffer=True)
    out['buffer_size_0'] = case(size=0)
    out['picture_5000'] = case(reply=frame(picture))
    out['picture_equals_buffer'] = case(size=22)
    out['picture_over_buffer'] = case(size=21)
    out['empty_ack'] = case(reply=frame(b''))
    out['reserved_ff'] = case(reserved=0xFF)
    for status in (0, 2, 13, 23):
        out['status_%d' % status] = case(reply=frame(b'', status))
    return out


def section_picture_v50(ctx):
    """GetPicture_V50(user, NET_DVR_PIC_PARAM) with the pointer structure found on the bench (file
    name pointer at 0, picture buffer at 8, its size at 16, picture length pointer at 24, bytes 32..63
    reserved) for each picture_v50_cases case: request, result, bytes written into the 0xEE-filled
    buffer and the length DWORD (0xEE-filled)."""
    state = {}
    device = oracle.FakeDevice({0x111149: lambda packet, dev: [state['reply']]})
    fn = ctx.sdk.fn('NET_DVR_GetPicture_V50', [oracle.I32, C.c_void_p], oracle.I32)
    out = {}
    with device, ctx.sdk.login(device) as uid:
        for label, case in picture_v50_cases().items():
            state['reply'] = case['reply']
            picture = ctx.buf(70000, fill=0xEE); length = ctx.buf(8, fill=0xEE)
            structure = bytearray([case['reserved']]) * 64
            struct.pack_into('<QQIIQ', structure, 0, 0 if case['name'] is None else ctx.addr(ctx.buf(512, data=case['name'] + b'\0')),
                             0 if case['null_buffer'] else ctx.addr(picture), case['size'], case['reserved'] * 0x01010101,
                             ctx.addr(length) if case['length_pointer'] else 0)
            with device.lock:
                device.requests.clear()
            ctx.sdk.fn('NET_DVR_GetLastError', [], oracle.U32)
            ret = fn(uid, ctx.addr(ctx.buf(64, data=bytes(structure))))
            err = ctx.sdk.last_error(); time.sleep(.05)
            with device.lock:
                sent = [packet for _t, command, packet in device.requests if command == 0x111149]
            written = picture.raw.rstrip(b'\xee')
            out[label] = {'result': {'ret': ret, 'err': err}, 'packets': len(sent), 'wire_hex': sent[0][30:].hex() if sent else None,
                          'picture_sha256': hashlib.sha256(written).hexdigest(), 'picture_written': len(written),
                          'length_hex': length.raw.hex()}
            ctx.keep.clear()
    return out


ADDR_OUT_SIZES = {0: 1152, 1: 512, 2: 512, 3: 512, 4: 1024, 5: 1024, 6: 512, 7: 512}


def addr_info_input(query_type, server=b'127.0.0.1', code=0, nickname=b'', serial=b'', client=b'', port=0):
    """GetAddrInfoByServer's 512-byte input as measured: types 0, 1 code WORD at 0, server at 2,
    client-version suffix at 66; types 2..5 server at 0, nickname at 64, serial at 128, suffix at
    176; types 6, 7 server at 0, port WORD at 64, nickname at 66, serial at 130."""
    data = bytearray(512)

    def put(at, value):
        data[at:at + len(value)] = value
    if query_type < 2:
        struct.pack_into('<H', data, 0, code); put(2, server); put(66, client)
    elif query_type < 6:
        put(0, server); put(64, nickname); put(128, serial); put(176, client)
    else:
        put(0, server); struct.pack_into('<H', data, 64, port); put(66, nickname); put(130, serial)
    return bytes(data)


def addr_http(body, head=None):
    if head is None:
        head = b'HTTP/1.1 200 OK\r\nContent-Length: %d' % len(body)
    return head + b'\r\n\r\n' + body


def addr_info_cases():
    """label -> case: query type, native arguments (server text, code, nickname, serial, client,
    port), optional input / output length, the loopback server's reply (bytes) and 'expect':
    same (native == SDK), sdk_refused (SDK 17 with nothing sent, native ValueError), native_refused
    (the SDK sends, the native side refuses the arguments) or reply_refused (the SDK returns TRUE,
    the native side refuses the reply). Replies that made the SDK crash are not replayed."""
    xml = b'<?xml version="1.0" encoding="UTF-8"?>'
    out = {}
    default = {0: dict(code=86, client=b'iVMS-4500'), 1: dict(code=1, client=b'iVMS-4500'), 2: dict(nickname=b'frontdoor', client=b'iVMS-4500'),
               3: dict(serial=b'DS-2CD2042WD-I20170101AACH123456789', client=b'iVMS-4500'), 4: dict(nickname=b'frontdoor', client=b'iVMS-4500'),
               5: dict(serial=b'DS-2CD2042WD-I20170101AACH123456789', client=b'iVMS-4500'), 6: dict(nickname=b'frontdoor', port=8000),
               7: dict(serial=b'DS-2CD2042WD-I20170101AACH123456789', port=8000)}
    full = {0: b'<ret>0</ret><ddnsdomain>ddns.example.test</ddnsdomain><alarmdomain>alarm.example.test</alarmdomain>',
            1: b'<ret>0</ret><ip>10.20.30.40</ip><port>7660</port>',
            2: b'<ret>0</ret><ip>203.0.113.7</ip><httpport>8081</httpport>', 4: b'<ret>3</ret><ip>203.0.113.7</ip><httpport>8081</httpport><region>12</region>'}
    full[3], full[5] = full[2], full[4]
    ok_binary = resolve_reply(1, bytes(4) + bytes([203, 0, 113, 7]) + struct.pack('<H', 8000))

    def case(label, query_type, reply=None, expect='same', server='127.0.0.1', in_len=512, out_len=None, **args):
        values = dict(default.get(query_type, default[0])); values.update(args)
        if reply is None:
            reply = ok_binary if query_type >= 6 else addr_http(xml + b'<response>' + full[query_type] + b'</response>')
        out[label] = {'type': query_type, 'server': server, 'args': values, 'in_len': in_len,
                      'out_len': ADDR_OUT_SIZES.get(query_type, 512) if out_len is None else out_len, 'reply': reply, 'expect': expect}
    # requests
    for t in range(8):
        case('t%d_basic' % t, t)
    for code in (0, 5, 65535):
        case('t0_code_%d' % code, 0, code=code); case('t1_code_%d' % code, 1, code=code)
    for t in (0, 2, 5):
        case('t%d_client_1' % t, t, client=b'V'); case('t%d_client_64' % t, t, client=bytes(0x41 + k % 26 for k in range(64)))
    case('t3_client_utf8', 3, client=bytes([0xC3, 0xA9]) + b'x')
    for t in (2, 4):
        case('t%d_nickname_empty' % t, t, nickname=b''); case('t%d_nickname_63' % t, t, nickname=b'n' * 63)
        case('t%d_nickname_spaces' % t, t, nickname=b"cam 01's door")
    for t in (3, 5):
        case('t%d_serial_empty' % t, t, serial=b''); case('t%d_serial_47' % t, t, serial=b's' * 47)
    for size in (0, 1, 32, 33, 64):
        case('t6_nickname_%d' % size, 6, nickname=bytes(0x61 + k % 26 for k in range(size)))
    for size in (0, 1, 48):
        case('t7_serial_%d' % size, 7, serial=bytes(0x30 + k % 10 for k in range(size)))
    case('t6_port_0', 6, port=0); case('t7_port_0', 7, port=0)
    for t in (0, 3, 6):
        case('t%d_host_name' % t, t, server='ddns.example.test')
    # local refusals (17, nothing sent)
    case('t0_server_empty', 0, server='', expect='sdk_refused'); case('t2_server_empty', 2, server='', expect='sdk_refused')
    case('t0_client_empty', 0, client=b'', expect='sdk_refused'); case('t4_client_empty', 4, client=b'', expect='sdk_refused')
    for label, server in (('localhost', 'localhost'), ('broadcast', '255.255.255.255'), ('leading_space', ' 127.0.0.1'), ('with_port', '127.0.0.1:80')):
        case('t0_server_%s' % label, 0, server=server, expect='sdk_refused')
    case('t8', 8, expect='sdk_refused')
    case('t0_out_512', 0, out_len=512, expect='sdk_refused'); case('t4_out_512', 4, out_len=512, expect='sdk_refused')
    case('t2_in_511', 2, in_len=511, expect='sdk_refused'); case('t6_out_1024', 6, out_len=1024, expect='sdk_refused')
    # arguments the SDK sends but the native side refuses
    case('t0_server_short_form', 0, server='127.1', expect='native_refused')
    case('t2_nickname_quote', 2, nickname=b'a"b<c>&d', expect='native_refused')
    case('t2_nickname_64', 2, nickname=b'n' * 64, expect='native_refused')
    case('t3_serial_48', 3, serial=b's' * 48, expect='native_refused')
    case('t6_server_empty', 6, server='', expect='native_refused')
    # HTTP replies
    def body(t, inner):
        return addr_http(xml + b'<response>' + inner + b'</response>')
    for t in range(6):
        case('t%d_ret_only' % t, t, body(t, b'<ret>0</ret>'))
        case('t%d_ret_missing' % t, t, body(t, b'<ip>10.0.0.1</ip>'))
        for value in (b'1', b'12', b'1abc', b'2', b'20', b'3', b'-1', b'abc', b'', b' 1', b'+1', b'7'):
            case('t%d_ret_%s' % (t, value.decode().replace(' ', 'sp').replace('+', 'plus') or 'empty'), t, body(t, b'<ret>' + value + b'</ret>' + full[t][full[t].index(b'</ret>') + 6:]))
        case('t%d_ret_unclosed_0' % t, t, addr_http(xml + b'<response><ret>0'))
        case('t%d_ret_unclosed_1' % t, t, addr_http(xml + b'<response><ret>1'))
        case('t%d_ret_at_end' % t, t, addr_http(xml + b'<response><ret>'))
        case('t%d_ret_twice' % t, t, body(t, b'<ret>0</ret><ret>1</ret>'))
        case('t%d_fields_before_ret' % t, t, body(t, full[t][full[t].index(b'</ret>') + 6:] + b'<ret>0</ret>'))
    for t in (0, 1, 2, 3):
        case('t%d_ret_close_first' % t, t, body(t, b'</ret><ret>0</ret>'))
    for t in (4, 5):
        for value in (b'0', b'2', b'29', b'255', b'256', b'4294967297', b'\t9'):
            case('t%d_status_%s' % (t, value.strip().decode()), t, body(t, b'<ret>' + value + b'</ret>'))
    words = {1: b'port', 2: b'httpport', 4: b'httpport'}
    for t in (1, 2, 4):
        for label, value in (('70000', b'70000'), ('minus1', b'-1'), ('blank_plus', b'  +81'), ('tab_minus', b'\t-2'), ('big', b'4294967297'),
                             ('very_negative', b'-99999999999'), ('suffix', b'81abc'), ('hex', b'0x51'), ('empty', b''), ('unclosed', None)):
            tag = words[t]
            inner = b'<ret>0</ret><%s>%s' % (tag, value or b'81') + (b'' if value is None else b'</%s>' % tag)
            case('t%d_number_%s' % (t, label), t, body(t, inner))
    case('t4_region_minus1', 4, body(4, b'<ret>0</ret><region>-1</region>'))
    texts = {0: (b'ddnsdomain', 64), 1: (b'ip', 64), 2: (b'ip', 48), 4: (b'ip', 48)}
    for t in (0, 1, 2, 4):
        tag, size = texts[t]
        for label, value in (('max', b'd' * size), ('max_minus_1', b'd' * (size - 1)), ('blanks', b' \r\n10.0.0.1\t'), ('entities', b'a&amp;b&lt;c'),
                             ('cdata', b'<![CDATA[x<y]]>'), ('utf8', bytes([0xC3, 0xA9, 0xE4, 0xB8, 0xAD]))):
            case('t%d_text_%s' % (t, label), t, body(t, b'<ret>0</ret><%s>%s</%s>' % (tag, value, tag)))
        case('t%d_text_over' % t, t, body(t, b'<ret>0</ret><%s>%s</%s>' % (tag, b'o' * (size + 1), tag)), expect='reply_refused')
        case('t%d_text_nested' % t, t, body(t, b'<ret>0</ret><%s>a<%s>b</%s>' % (tag, tag, tag)))
        case('t%d_text_attribute' % t, t, body(t, b'<ret>0</ret><%s a="1">x</%s>' % (tag, tag)))
        case('t%d_text_upper' % t, t, body(t, b'<ret>0</ret><%s>x</%s>' % (tag.upper(), tag.upper())))
        case('t%d_text_unclosed' % t, t, body(t, b'<ret>0</ret><%s>x' % tag))
        case('t%d_text_empty' % t, t, body(t, b'<ret>0</ret><%s></%s>' % (tag, tag)))
        case('t%d_text_outside_root' % t, t, addr_http(xml + b'<response><ret>0</ret></response><%s>x</%s>' % (tag, tag)))
    case('t0_alarm_only', 0, body(0, b'<ret>0</ret><alarmdomain>a.example.test</alarmdomain>'))
    # HTTP framing (type 2)
    inner = xml + b'<response>' + full[2] + b'</response>'
    case('http_no_length', 2, b'HTTP/1.1 200 OK\r\n\r\n' + inner)
    case('http_lowercase_length', 2, b'HTTP/1.1 200 OK\r\ncontent-length: %d\r\n\r\n' % len(inner) + inner)
    case('http_length_0', 2, b'HTTP/1.1 200 OK\r\nContent-Length: 0\r\n\r\n')
    case('http_length_short', 2, b'HTTP/1.1 200 OK\r\nContent-Length: 70\r\n\r\n' + inner)
    case('http_length_minus_1', 2, b'HTTP/1.1 200 OK\r\nContent-Length: %d\r\n\r\n' % (len(inner) - 1) + inner)
    case('http_length_long', 2, b'HTTP/1.1 200 OK\r\nContent-Length: %d\r\n\r\n' % (len(inner) + 50) + inner)
    case('http_status_404', 2, addr_http(inner, b'HTTP/1.1 404 Not Found\r\nContent-Length: %d' % len(inner)))
    case('http_status_garbage', 2, addr_http(inner, b'XTTP/9 999\r\nContent-Length: %d' % len(inner)))
    case('http_extra_headers', 2, addr_http(inner, b'HTTP/1.1 200 OK\r\nServer: x\r\nContent-Type: text/xml\r\nContent-Length: %d\r\nConnection: close' % len(inner)))
    case('http_chunked', 2, b'HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n%x\r\n' % len(inner) + inner + b'\r\n0\r\n\r\n')
    case('http_headers_too_long', 2, addr_http(inner, b'HTTP/1.1 200 OK\r\nX-Pad: ' + b'q' * 2100 + b'\r\nContent-Length: %d' % len(inner)))
    case('http_empty_reply', 2, b'')
    head = b'HTTP/1.1 200 OK\r\nContent-Length: %d'
    for total in (2047, 2048, 2049, 2100):
        size = total - len(head % 1000) - 4
        padded = inner[:-len(b'</response>')] + b'<!--' + b'p' * (size - len(inner) - 7) + b'-->' + b'</response>'
        assert len(padded) == size
        case('http_total_%d' % total, 2, addr_http(padded, head % size), expect='same' if total <= 2048 else 'reply_refused')
    # resolve-server replies (types 6, 7)
    for t in (6, 7):
        for n in (0, 2, 4, 5, 6, 7, 8, 10, 20):
            case('t%d_binary_len_%d' % (t, n), t, resolve_reply(1, bytes(range(0x41, 0x41 + n))))
        for status in (0, 2, 3, 255):
            case('t%d_binary_status_%d' % (t, status), t, resolve_reply(status, bytes(4) + bytes([203, 0, 113, 7]) + struct.pack('<H', 8000)))
        case('t%d_binary_size_big_endian' % t, t, struct.pack('>I', 23) + bytes(8) + b'\x01' + bytes(4) + bytes([203, 0, 113, 7]) + struct.pack('<H', 8000))
        case('t%d_binary_size_too_large' % t, t, struct.pack('<I', 200) + bytes(8) + b'\x01' + bytes(4) + bytes([203, 0, 113, 7]) + struct.pack('<H', 8000))
        case('t%d_binary_empty' % t, t, b'')
        for size in (0, 3, 4, 22, 24, 260, 261, 1000):
            case('t%d_binary_size_%d' % (t, size), t, struct.pack('<I', size) + bytes(8) + b'\x01' + bytes(4) + bytes([203, 0, 113, 7]) + struct.pack('<H', 8000))
    return out


class AddrServer:
    """Loopback TCP server: reads one request (HTTP headers + Content-Length, or the LE32-sized
    binary packet), records it, answers ``reply`` and closes."""
    def __init__(self):
        self.listener = socket.socket(); self.listener.bind(('127.0.0.1', 0)); self.listener.listen(8)
        self.port = self.listener.getsockname()[1]; self.reply = b''; self.requests = []; self.done = threading.Event()
        threading.Thread(target=self.serve, daemon=True).start()

    def serve(self):
        while True:
            try:
                peer, _ = self.listener.accept()
            except OSError:
                return
            data = b''; peer.settimeout(3)
            try:
                while True:
                    if data[:4].isalpha():
                        end = data.find(b'\r\n\r\n')
                        if end >= 0:
                            length = [line[15:] for line in data[:end].split(b'\r\n') if line.startswith(b'Content-Length:')]
                            if len(data) >= end + 4 + int(length[0]):
                                break
                    elif len(data) >= 4 and len(data) >= struct.unpack_from('<I', data)[0]:
                        break
                    chunk = peer.recv(65536)
                    if not chunk:
                        break
                    data += chunk
                self.requests.append(data)
                if self.reply:
                    peer.sendall(self.reply)
            except OSError:
                self.requests.append(data)
            finally:
                peer.close(); self.done.set()


def section_addr_info(ctx):
    """GetAddrInfoByServer(type, input, input length, output, output length) for each
    addr_info_cases case with tools/loopback_netguard.py installed: every socket of this process
    is held to 127.0.0.1 (ports 80 and 8000 redirected to the bench server), host names are
    answered as 127.0.0.1 without DNS. Recorded: result, connections and lookups the SDK made,
    the request bytes and the output buffer (0xEE-filled before the call)."""
    import loopback_netguard as guard
    guard.install(); guard.FAKE_DNS['on'] = True
    server = AddrServer(); guard.REDIRECT.update({80: server.port, 8000: server.port})
    fn = ctx.sdk.fn('NET_DVR_GetAddrInfoByServer', [oracle.U32, C.c_void_p, oracle.U32, C.c_void_p, oracle.U32], oracle.I32)
    ctx.sdk.fn('NET_DVR_SetConnectTime', [oracle.U32, oracle.U32], oracle.I32)(1500, 1)
    out = {}
    for label, case in addr_info_cases().items():
        args = case['args']
        data = addr_info_input(case['type'], case['server'].encode('ascii'), args.get('code', 0), args.get('nickname', b''), args.get('serial', b''),
                               args.get('client', b''), args.get('port', 0))
        server.reply = case['reply']; server.requests.clear(); server.done.clear(); guard.CALLS.clear()
        source = ctx.buf(1024, data=data); target = ctx.buf(4096, fill=0xEE)
        ret = fn(case['type'], ctx.addr(source), case['in_len'], ctx.addr(target), case['out_len'])
        err = ctx.sdk.last_error()
        if any(call[0] == 'connect' for call in guard.CALLS):
            server.done.wait(3)
        out[label] = {'result': {'ret': ret, 'err': err}, 'requests_hex': [r.hex() for r in server.requests],
                      'connects': [list(call[1]) if call[1] else None for call in guard.CALLS if call[0] == 'connect'],
                      'lookups': [call[1].decode('latin-1') if isinstance(call[1], bytes) else call[1] for call in guard.CALLS if call[0] == 'getaddrinfo'],
                      'output_hex': target.raw[:ADDR_OUT_SIZES.get(case['type'], 512)].hex()}
        ctx.keep.clear()
    return out


def background_pic_cases():
    """label -> dict(channel, status, body, expect): synthetic, deterministic. 'reads_past': the
    declared length exceeds the body (the SDK copies memory after it; the native side refuses)."""
    rng = random.Random(20261211); out = {}
    picture = rng.randbytes(300000)

    def case(body=None, channel=1, status=1, expect='same'):
        out_body = (struct.pack('!I', 64) + picture[:64]) if body is None else body
        return {'channel': channel, 'status': status, 'body': out_body, 'expect': expect}
    for channel in (0, 1, 2, 33, 255, 65536, -1, 2 ** 31 - 1):
        out['channel_%d' % channel] = case(channel=channel)
    out['empty_ack'] = case(b'')
    for size in (0, 1, 3, 4, 1000, 65536, 300000):
        out['picture_%d' % size] = case(struct.pack('!I', size) + picture[:size])
    out['trailing_bytes'] = case(struct.pack('!I', 10) + picture[:40])
    out['size_word_only'] = case(struct.pack('!I', 0))
    out['picture_starts_ee'] = case(struct.pack('!I', 6) + bytes([0xEE]) * 6)
    out['reads_past'] = case(struct.pack('!I', 65) + picture[:64], expect='reads_past')
    for status in (0, 2, 13, 23):
        out['status_%d' % status] = case(status=status)
    return out


def section_background_pic(ctx):
    """FindBackgroundPic(user, channel, picture buffer, pointer to the DWORD length) for each
    background_pic_cases case: request, result, the bytes the SDK put in a 0xEE-filled 1 MiB
    buffer (SHA-256 of the first <length> bytes, and whether the byte after them is untouched)
    and the length DWORD (0xEE-filled before the call)."""
    state = {}
    device = oracle.FakeDevice({0x115009: lambda packet, dev: [oracle.frame(1, state['case']['status'], state['case']['body'])]})
    fn = ctx.sdk.fn('NET_DVR_FindBackgroundPic', [oracle.I32, oracle.I32, C.c_void_p, C.c_void_p], oracle.I32)
    out = {}
    with device, ctx.sdk.login(device) as uid:
        for label, case in background_pic_cases().items():
            state['case'] = case
            picture = ctx.buf(1 << 20, fill=0xEE); length = ctx.buf(8, fill=0xEE)
            with device.lock:
                device.requests.clear()
            ret = fn(uid, case['channel'], ctx.addr(picture), ctx.addr(length))
            err = ctx.sdk.last_error(); time.sleep(.05)
            with device.lock:
                sent = [packet for _t, command, packet in device.requests if command == 0x115009]
            written = struct.unpack_from('<I', length.raw)[0] if length.raw[:4] != bytes([0xEE]) * 4 else None
            copied = picture.raw[:written] if written is not None and written <= len(picture.raw) else b''
            out[label] = {'result': {'ret': ret, 'err': err}, 'packets': len(sent), 'wire_hex': sent[0][30:].hex() if sent else None,
                          'length_hex': length.raw.hex(), 'picture_sha256': hashlib.sha256(copied).hexdigest(),
                          'after_untouched': picture.raw[len(copied)] == 0xEE, 'untouched': picture.raw[:64] == bytes([0xEE]) * 64}
            ctx.keep.clear()
    return out


def face_match_request_cases():
    """label -> (DWORD at 0, start time, end time) for FindFaceMatchAlarm: synthetic."""
    out = {}
    base_start, base_end = (2026, 4, 4, 0, 0, 0), (2026, 8, 2, 0, 0, 0)

    def case(label, word=0, start=base_start, end=base_end):
        out[label] = (word, list(start), list(end))
    case('basic'); case('word', 0x11223344, (2001, 2, 3, 4, 5, 6), (2030, 11, 12, 13, 14, 15)); case('word_max', 0xFFFFFFFF)
    for year in (0, 1, 1900, 2000, 2100, 9999, 65535, 65536):
        case('year_%d' % year, start=(year, 1, 1, 0, 0, 0), end=(65535, 12, 31, 23, 59, 59))
    for month in (0, 1, 12, 13):
        case('month_%d' % month, start=(2026, month, 1, 0, 0, 0))
    for year, month, day in ((2026, 1, 0), (2026, 1, 31), (2026, 1, 32), (2026, 2, 28), (2026, 2, 29), (2024, 2, 29), (2024, 2, 30),
                             (1900, 2, 29), (2000, 2, 29), (2100, 2, 29), (0, 2, 29), (2026, 4, 30), (2026, 4, 31), (2026, 12, 31)):
        case('day_%d_%d_%d' % (year, month, day), start=(year, month, day, 0, 0, 0), end=(65535, 1, 1, 0, 0, 0))
    for field, values in ((3, (23, 24, 25)), (4, (59, 60)), (5, (59, 60))):
        for value in values:
            start = [2026, 1, 1, 0, 0, 0]; start[field] = value
            case('field%d_%d' % (field, value), start=start)
    for label, start, end in (('equal', (2026, 1, 1, 0, 0, 0), (2026, 1, 1, 0, 0, 0)), ('end_second_before', (2026, 1, 1, 0, 0, 1), (2026, 1, 1, 0, 0, 0)),
                              ('end_year_before', (2026, 1, 1, 0, 0, 0), (2025, 12, 31, 23, 59, 59)), ('hour24_vs_next_day', (2026, 1, 1, 24, 0, 0), (2026, 1, 2, 0, 0, 0)),
                              ('next_day_vs_hour24', (2026, 1, 2, 0, 0, 0), (2026, 1, 1, 24, 0, 0)), ('month_order', (2026, 2, 1, 0, 0, 0), (2026, 1, 31, 0, 0, 0)),
                              ('end_invalid', (2026, 1, 1, 0, 0, 0), (2026, 13, 1, 0, 0, 0)), ('end_day_zero', (2026, 1, 1, 0, 0, 0), (2026, 1, 0, 0, 0, 0))):
        case(label, start=start, end=end)
    return out


def face_match_record(rng, size_word=328, fields=None):
    record = bytearray(rng.randbytes(328)); struct.pack_into('!I', record, 0, size_word)
    for at, value in (fields or {}).items():
        record[at:at + len(value)] = value
    return bytes(record)


def face_match_result_cases():
    """label -> list of reply chunks after the request (ACK, blocks): synthetic, deterministic."""
    rng = random.Random(20261212); out = {}
    ack = oracle.ACK

    def blocks(*payloads, tail=True):
        return [ack, oracle.block(25)] + [oracle.block(27, p) for p in payloads] + ([oracle.block(26)] if tail else [])
    for k in range(6):
        out['random%d' % k] = blocks(struct.pack('!I', 1) + face_match_record(rng))
    out['two_in_one_block'] = blocks(struct.pack('!I', 2) + face_match_record(rng) + face_match_record(rng))
    out['two_blocks'] = blocks(struct.pack('!I', 1) + face_match_record(rng), struct.pack('!I', 1) + face_match_record(rng))
    out['count_zero'] = blocks(struct.pack('!I', 0))
    out['count_zero_with_record'] = blocks(struct.pack('!I', 0) + face_match_record(rng))
    out['count_two_one_record'] = blocks(struct.pack('!I', 2) + face_match_record(rng))
    out['no_results'] = blocks()
    for size in (0, 327, 329, 488):
        out['size_word_%d' % size] = blocks(struct.pack('!I', 1) + face_match_record(rng, size))
    out['short_record'] = blocks(struct.pack('!I', 1) + face_match_record(rng)[:300])
    out['record_plus_bytes'] = blocks(struct.pack('!I', 1) + face_match_record(rng) + rng.randbytes(40))
    out['zero_record'] = blocks(struct.pack('!I', 1) + struct.pack('!I', 328) + bytes(324))
    for a, b in ((0, 0), (0, 7), (7, 0), (1, 0), (0, 1), (3, 9)):
        out['flags_%d_%d' % (a, b)] = blocks(struct.pack('!I', 1) + face_match_record(rng, fields={46: bytes([a, b])}))
    ipv6 = ('::', '::1', '::2', '::90.0.0.0', '::ffff:1.2.3.4', '::ffff:0:1.2.3.4', '::5efe:1.2.3.4', 'fe80::200:5efe:1.2.3.4',
            '1:0:1:0:1:0:1:0', '1:0:0:1:0:0:0:1', '1:0:0:0:1:0:0:1', '1:0:0:1:0:0:1:1', '::100', '::ffff:0:0', '::ffff:0.0.1.0',
            '2001:db8::', 'ffff:ffff:ffff:ffff:ffff:ffff:255.255.255.255', '::1.0.0.0', '1:2:3:4:5:6:7:0', '0:1:2:3:4:5:6:7',
            'fe80::5efe:1.2.3.4', '0:0:0:0:0:5efe:0.0.0.0', '1:2:3:4:300:5efe:1.2.3.4', '::ffff:0:0.0.0.1')
    for k, text in enumerate(ipv6):
        out['ipv6_%d' % k] = blocks(struct.pack('!I', 1) + face_match_record(rng, fields={24: ipaddress.IPv6Address(text).packed}))
    for k, ip in enumerate((b'\0\0\0\0', b'\xff\xff\xff\xff', b'\x7f\0\0\x01', b'\x0a\x00\x00\xff')):
        out['ipv4_%d' % k] = blocks(struct.pack('!I', 1) + face_match_record(rng, fields={20: ip}))
    for k, score in enumerate((0, 1, 999, 1000, 1001, 12345, 65535)):
        out['score_%d' % score] = blocks(struct.pack('!I', 1) + face_match_record(rng, fields={4: struct.pack('!H', score)}))
    for label, body in (('body_4', face_match_record(rng)[:4]), ('body_400', face_match_record(rng) + rng.randbytes(72)),
                        ('body_656_zero_tail', face_match_record(rng) + bytes(328)), ('body_984', b''.join(face_match_record(rng) for _ in range(3))),
                        ('bad_first', rng.randbytes(328) + face_match_record(rng))):
        out[label] = blocks(struct.pack('!I', 1) + body)
    out['bad_then_next_block'] = blocks(struct.pack('!I', 1) + face_match_record(rng, 5), struct.pack('!I', 1) + face_match_record(rng))
    out['status_0'] = [oracle.frame(1, 0)]
    out['status_13'] = [oracle.frame(1, 13)]
    out['status_2'] = [oracle.frame(1, 2)]
    out['status_23'] = [oracle.frame(1, 23)]
    out['ack_body'] = [oracle.frame(1, 1, b'\0\0\0\0')]
    out['no_block_25'] = [ack, oracle.block(27, struct.pack('!I', 1) + face_match_record(rng)), oracle.block(26)]
    out['other_block'] = blocks(struct.pack('!I', 1) + face_match_record(rng))[:2] + [oracle.block(28, b'\0' * 8), oracle.block(26)]
    return out


def section_face_match_alarm(ctx):
    """FindFaceMatchAlarm(user, structure) / FindNextFaceMatchAlarm(handle, result) /
    FindFaceMatchAlarmClose(handle) on a loopback fake device: 'requests' - result and request tail
    per face_match_request_cases case (structure: DWORD at 0, start NET_DVR_TIME at 4, end at 28);
    'results' - the sequence of FindNext results (1002 waits left out, at most 8) and the 492
    bytes after each call (0xEE canvas) per face_match_result_cases case."""
    state = {}
    device = oracle.FakeDevice({0x11500c: lambda packet, dev: list(state['chunks'])})
    find = ctx.sdk.fn('NET_DVR_FindFaceMatchAlarm', [oracle.I32, C.c_void_p], oracle.I32)
    nxt = ctx.sdk.fn('NET_DVR_FindNextFaceMatchAlarm', [oracle.I32, C.c_void_p], oracle.I32)
    close = ctx.sdk.fn('NET_DVR_FindFaceMatchAlarmClose', [oracle.I32], oracle.I32)
    out = {'requests': {}, 'results': {}}
    with device, ctx.sdk.login(device) as uid:
        state['chunks'] = [oracle.ACK, oracle.block(25), oracle.block(26)]
        for label, (word, start, end) in face_match_request_cases().items():
            data = bytearray(4096); struct.pack_into('<I', data, 0, word)
            struct.pack_into('<6I', data, 4, *start); struct.pack_into('<6I', data, 28, *end)
            with device.lock:
                device.requests.clear()
            handle = find(uid, ctx.addr(ctx.buf(4096, data=bytes(data)))); err = ctx.sdk.last_error()
            with device.lock:
                sent = [packet for _t, command, packet in device.requests if command == 0x11500c]
            closed = [close(handle), ctx.sdk.last_error()] if handle >= 0 else None
            out['requests'][label] = {'result': {'ret': handle, 'err': err}, 'packets': len(sent), 'wire_hex': sent[0][30:].hex() if sent else None,
                                      'close': closed}
            ctx.keep.clear()
        structure = ctx.buf(4096); struct.pack_into('<6I', structure, 4, 2026, 1, 1, 0, 0, 0); struct.pack_into('<6I', structure, 28, 2026, 2, 1, 0, 0, 0)
        for label, chunks in face_match_result_cases().items():
            state['chunks'] = chunks
            handle = find(uid, ctx.addr(structure)); err = ctx.sdk.last_error()
            calls = []
            if handle >= 0:
                result = ctx.buf(4096, fill=0xEE); deadline = time.monotonic() + 5
                while len(calls) < 8 and time.monotonic() < deadline:
                    ctx.sdk.fn('NET_DVR_GetLastError', [], oracle.U32)
                    ret = nxt(handle, ctx.addr(result)); e = ctx.sdk.last_error()
                    if ret == 1002:
                        time.sleep(.02); continue
                    calls.append({'ret': ret, 'err': e, 'out_hex': result.raw[:492].hex()})
                    C.memset(result, 0xEE, 4096)
                    if ret != 1000:
                        break
                close(handle)
            out['results'][label] = {'open': {'ret': handle, 'err': err}, 'calls': calls}
        ctx.keep.clear()
    return out


def verify_calibration_cases():
    """label -> dict(command, channel, input bytes, input size, output size, reply: (status, body)):
    synthetic, deterministic (VerifyCalibration seven-argument form)."""
    rng = random.Random(20261213); out = {}

    def case(command=1, channel=1, data=b'\x01', in_size=4, out_size=1024, status=1, body=None):
        if body is None:
            body = rng.randbytes(8 if command == 1 else 4)
        return {'command': command, 'channel': channel, 'input': data, 'in_size': in_size, 'out_size': out_size, 'status': status, 'body': body}
    for command in (1, 2):
        c = 'c%d_' % command
        for channel in (0, 1, 33, -1):
            out[c + 'channel_%d' % channel] = case(command, channel)
        for size in (0, 1, 3, 4, 1024):
            out[c + 'in_size_%d' % size] = case(command, in_size=size)
        for first in (0, 2, 0x7F, 0xFF):
            out[c + 'input_first_%d' % first] = case(command, data=bytes([first]) + rng.randbytes(15), in_size=16)
        for size in (0, 3, 4, 15, 16, 1024):
            out[c + 'out_size_%d' % size] = case(command, out_size=size)
        for k in range(12):
            out[c + 'random%d' % k] = case(command)
        for length in (0, 1, 4, 7, 9, 12, 16, 64):
            if length != (8 if command == 1 else 4):
                out[c + 'body_%d' % length] = case(command, body=rng.randbytes(length))
        for status in (0, 2, 13, 23):
            out[c + 'status_%d' % status] = case(command, status=status, body=b'')
    for label, body in (('zero', bytes(8)), ('ones', struct.pack('!4H', 1, 1, 1, 1)), ('max', b'\xff' * 8), ('mixed', struct.pack('!4H', 999, 1000, 1001, 65535))):
        out['c1_words_' + label] = case(1, body=body)
    for label, value in (('zero', 0), ('one', 1), ('max', 0xFFFFFFFF), ('big', 0x01000001), ('thousand', 1000), ('odd', 16777217)):
        out['c2_value_' + label] = case(2, body=struct.pack('!I', value))
    for command in (0, 3, 4, 100):
        out['command_%d' % command] = case(command, body=b'')
    edges = (0.0, 0.5, 1.5, 0.0025, 0.0045, 6.5535, 65.535, 65.536, -0.0014, 238616.64, 61466844.0, float('nan'), float('inf'), -1.0)
    for k in range(8):
        floats = [rng.uniform(-70, 70) if k % 2 else rng.choice(edges) for _ in range(6)]
        out['c1_floats%d' % k] = case(1, data=struct.pack('<2f', *floats[:2]), in_size=8)
        out['c2_floats%d' % k] = case(2, data=bytes([rng.randrange(256)]) + rng.randbytes(3) + struct.pack('<5f', *floats[:5]), in_size=24)
    out['c2_floats_after_24'] = case(2, data=bytes([1]) + bytes(3) + struct.pack('<8f', *[0.5 * (j + 1) for j in range(8)]), in_size=36)
    for length in (2, 3, 8):
        out['c3_body_%d' % length] = case(3, body=rng.randbytes(length))
    out['c3_body_4'] = case(3, body=rng.randbytes(4))
    out['c2_body_2'] = case(2, body=rng.randbytes(2)); out['c2_body_3'] = case(2, body=rng.randbytes(3))
    return out


def section_verify_calibration(ctx):
    """VerifyCalibration(user, command, channel, input, input size, output, output size) for each
    verify_calibration_cases case on a loopback fake device: result, request tail and the first 64
    bytes of the 0xEE-filled output buffer."""
    state = {}

    def handler(packet, dev):
        return [oracle.frame(1, state['case']['status'], state['case']['body'])]
    device = oracle.FakeDevice({0x100084: handler, 0x100085: handler})
    fn = ctx.sdk.fn('NET_DVR_VerifyCalibration', [oracle.I32, oracle.U32, oracle.I32, C.c_void_p, oracle.U32, C.c_void_p, oracle.U32], oracle.I32)
    out = {}
    with device, ctx.sdk.login(device) as uid:
        for label, case in verify_calibration_cases().items():
            state['case'] = case
            source = ctx.buf(4096, data=case['input']); target = ctx.buf(65536, fill=0xEE)
            with device.lock:
                device.requests.clear()
            ret = fn(uid, case['command'], case['channel'], ctx.addr(source), case['in_size'], ctx.addr(target), case['out_size'])
            err = ctx.sdk.last_error(); time.sleep(.03)
            with device.lock:
                sent = [(command, packet) for _t, command, packet in device.requests if command in (0x100084, 0x100085)]
            out[label] = {'result': {'ret': ret, 'err': err}, 'commands': [hex(c) for c, _p in sent], 'wire_hex': sent[0][1][30:].hex() if sent else None,
                          'output_hex': target.raw[:64].hex()}
            ctx.keep.clear()
    return out


def naked_data_cases():
    """label -> (listener type, [chunks sent in order on one TCP connection]): synthetic."""
    rng = random.Random(20261214); out = {}

    def msg(n, size=None, data=None):
        body = bytearray(rng.randbytes(n) if data is None else data)
        struct.pack_into('<I', body, 0, n if size is None else size)
        return bytes(body)
    for n in (5, 6, 8, 16, 100, 1500, 65536, 300000):
        out['size_%d' % n] = (1, [msg(n)])
    out['size_word_only_4'] = (1, [struct.pack('<I', 4)])
    out['size_4_plus_bytes'] = (1, [struct.pack('<I', 4) + rng.randbytes(8)])
    for size in (0, 1, 3):
        out['size_word_%d' % size] = (1, [msg(16, size)])
    out['size_below_length'] = (1, [msg(40, 32)])
    out['size_above_length'] = (1, [msg(32, 40)])
    out['size_above_then_rest'] = (1, [msg(32, 40), rng.randbytes(8)])
    out['two_in_one_send'] = (1, [msg(32) + msg(16)])
    out['two_sends'] = (1, [msg(32), msg(16)])
    out['split_header'] = (1, [b'\x20\x00', b'\x00\x00' + rng.randbytes(28)])
    out['split_body'] = (1, (lambda m: [m[:20], m[20:]])(msg(32)))
    out['big_endian_size'] = (1, [struct.pack('>I', 32) + rng.randbytes(28)])
    out['cap_32mib_waits'] = (1, [struct.pack('<I', 0x2000000) + rng.randbytes(60)])
    out['cap_over_resets'] = (1, [struct.pack('<I', 0x2000001) + rng.randbytes(60)])
    out['max_word'] = (1, [struct.pack('<I', 0xFFFFFFFF) + rng.randbytes(60)])
    for kind in (0, 2, 3, 7):
        out['type_%d' % kind] = (kind, [msg(32)])
    return out


def section_naked_data(ctx):
    """StartRecvNakedDataListen(type, parameter with the LE16 port at 0) + SetNakedDataRecvCallBack
    on 127.0.0.1 (tools/loopback_netguard.py: the SDK binds its listener to the PC's LAN address, the
    guard moves every bind to 127.0.0.1 and blocks outbound traffic; the requested address is not
    recorded). For each naked_data_cases case one TCP connection sends the chunks; recorded: the
    callback calls (first argument, sender text, length, SHA-256 of the data) and whether the
    connection was ended by the SDK or still open 0.5 s later. Plus Stop / SetCallBack on unknown
    handles and the start result of each type."""
    import loopback_netguard as guard
    guard.install()
    start = ctx.sdk.fn('NET_DVR_StartRecvNakedDataListen', [oracle.I32, C.c_void_p], oracle.I32)
    stop = ctx.sdk.fn('NET_DVR_StopRecvNakedDataListen', [oracle.I32], oracle.I32)
    setcb = ctx.sdk.fn('NET_DVR_SetNakedDataRecvCallBack', [oracle.I32, C.c_void_p, C.c_void_p], oracle.I32)
    calls = []

    def on(a0, ip, data, size, a4, a5):
        calls.append({'first': a0, 'sender': C.string_at(ip).decode('latin-1'), 'length': size,
                      'sha256': hashlib.sha256(C.string_at(data, size)).hexdigest(), 'fifth': a4})
    callback = C.WINFUNCTYPE(None, U64, U64, U64, U64, U64, U64)(on)
    listeners = {}

    def listener(kind):
        if kind not in listeners:
            probe = socket.socket(); probe.bind(('127.0.0.1', 0)); port = probe.getsockname()[1]; probe.close()
            parameter = ctx.buf(4096); struct.pack_into('<H', parameter, 0, port)
            handle = start(kind, ctx.addr(parameter))
            setcb(handle, ctx.addr(callback), 0x1234)
            listeners[kind] = (handle, port)
        return listeners[kind]
    out = {'cases': {}}
    for label, (kind, chunks) in naked_data_cases().items():
        handle, port = listener(kind)
        calls.clear(); s = socket.socket(); s.settimeout(.5); ended = None
        try:
            s.connect(('127.0.0.1', port))
            for chunk in chunks:
                s.sendall(chunk); time.sleep(.05)
            got = s.recv(16); ended = 'closed' if not got else 'reply'
        except socket.timeout:
            ended = 'open'
        except OSError:
            ended = 'ended'
        finally:
            s.close()
        time.sleep(.2)
        out['cases'][label] = {'callbacks': list(calls), 'connection': 'open' if ended == 'open' else 'ended'}
    out['stop_unknown'] = [stop(77), ctx.sdk.last_error()]
    out['setcb_unknown'] = [setcb(55, ctx.addr(callback), 0), ctx.sdk.last_error()]
    out['stops'] = {kind: stop(handle) for kind, (handle, _port) in listeners.items()}
    return out


def register_server_cases():
    """label -> list of chunks sent on one TCP connection to the StartServer listener: synthetic."""
    rng = random.Random(20261215); out = {}

    def msg(n=52, edits=None, fill=None, size=None):
        body = bytearray(rng.randbytes(n) if fill == 'random' else bytes(n))
        struct.pack_into('<I', body, 0, n if size is None else size)
        body[4], body[5], body[8:12] = 0xBB, 0xBF, bytes([0, 1, 0, 0])
        if n > 190:
            struct.pack_into('!I', body, 187, rng.randrange(0, n - 190))  # a valid length
        for at, value in (edits or {}).items():
            body[at] = value
        return bytes(body)
    out['basic'] = [msg()]
    for n in (32, 33, 44, 51, 53, 64, 100, 128, 129, 200, 256, 1024):
        out['size_%d' % n] = [msg(n)]
    for n in (5, 12, 31):
        out['short_%d' % n] = [msg(52, size=n)[:n] if n >= 12 else struct.pack('<I', n) + bytes(n - 4)]
    for k in range(24):
        out['random%d' % k] = [msg(rng.choice((32, 40, 52, 52, 64, 96, 128, 160, 190, 240)), fill='random')]
    for at, value in ((4, 2), (4, 3), (5, 31), (5, 32), (4, 0xFF), (5, 0xFF), (6, 0xFF), (7, 0x7F), (7, 0xFF),
                      (8, 1), (9, 0), (9, 2), (10, 1), (11, 1)):
        out['byte%d_%d' % (at, value)] = [msg(edits={at: value})]
    for at in (187, 188, 189, 190):
        out['long_byte%d' % at] = [msg(256, edits={at: 0x41})]
    out['two_messages'] = [msg() + msg()]
    for n, value in ((256, 65), (256, 66), (300, 109), (300, 110), (191, 0), (191, 1), (200, 9), (200, 10)):
        body = bytearray(msg(n)); struct.pack_into('!I', body, 187, value)
        out['length_%d_%d' % (n, value)] = [bytes(body)]
    out['size_190_byte187'] = [msg(190, edits={187: 1})]
    out['split'] = (lambda m: [m[:7], m[7:]])(msg(fill='random'))
    return out


def section_register_server(ctx):
    """SetRegisterCallBack + StartServer(127.0.0.1, port, 0) under tools/loopback_netguard.py; a fake
    device connects once per register_server_cases case and sends the chunks. Recorded: the
    callback calls (first argument, user argument, the first 104 bytes behind the first pointer),
    the 60-byte reply (the SDK resets the connection right after it, which can discard the reply
    on the client: accepted cases are retried up to 5 times until it is read) and how the
    connection ended. Plus StopServer on the handle and on an unknown handle."""
    import loopback_netguard as guard
    guard.install()
    calls = []

    def on(a0, p1, p2, user, a4, a5):
        calls.append({'first': a0, 'user': user, 'head_hex': C.string_at(p1, 104).hex()})
        return 1
    callback = C.WINFUNCTYPE(oracle.I32, U64, U64, U64, U64, U64, U64)(on)
    ctx.keep.append(callback)
    out = {'set_callback': [ctx.sdk.fn('NET_DVR_SetRegisterCallBack', [C.c_void_p, C.c_void_p], oracle.I32)(ctx.addr(callback), 0x1234), ctx.sdk.last_error()]}
    probe = socket.socket(); probe.bind(('127.0.0.1', 0)); port = probe.getsockname()[1]; probe.close()
    handle = ctx.sdk.fn('NET_DVR_StartServer', [C.c_char_p, oracle.U32, oracle.U32], oracle.I32)(b'127.0.0.1', port, 0)
    out['start'] = [handle, ctx.sdk.last_error()]
    out['cases'] = {}
    for label, chunks in register_server_cases().items():
        for attempt in range(5):
            calls.clear(); s = socket.socket(); s.settimeout(2.0); reply = None; ended = None; t0 = time.monotonic()
            try:
                s.connect(('127.0.0.1', port))
                for k, chunk in enumerate(chunks):
                    if k:
                        time.sleep(.03)
                    s.sendall(chunk)
                reply = s.recv(4096)
                if not reply:
                    reply, ended = None, 'closed'
                else:
                    try:
                        more = s.recv(4096); ended = 'closed' if not more else 'more'
                    except OSError:
                        ended = 'reset'
            except socket.timeout:
                ended = 'open'
            except OSError:
                ended = 'reset'
            finally:
                s.close()
            elapsed = time.monotonic() - t0; time.sleep(.15)
            if not calls or reply is not None:
                break
        out['cases'][label] = {'callbacks': list(calls), 'reply_hex': reply.hex() if reply else None,
                               'ended_after_1s': ended != 'open' and elapsed >= .9 and reply is None, 'attempts': attempt + 1}
    stop = ctx.sdk.fn('NET_DVR_StopServer', [oracle.I32], oracle.I32)
    out['stop'] = [stop(handle), ctx.sdk.last_error()]
    out['stop_unknown'] = [stop(77), ctx.sdk.last_error()]
    return out


ES_IMKH = b'IMKH' + bytes.fromhex('0101000002000100000000') + bytes(25)  # synthetic: version 0x101, PS, H.264
ES_SPS, ES_PPS = bytes.fromhex('6742001e9a6602802dd080'), bytes.fromhex('68ce3c80')  # synthetic parameter sets
ES_SYSTEM_UNIT = b'\0\0\1\xbb' + struct.pack('!H', 12) + bytes((0x80, 0, 1, 0x04, 0xE1, 0xFF, 0xE0, 0xE0, 0x80, 0xC0, 0xC0, 0x08))
ES_MAP_UNIT = (b'\0\0\1\xbc' + struct.pack('!H', 18) + bytes((0xE0, 0xFF)) + struct.pack('!HH', 0, 8)
               + bytes((0x1B, 0xE0, 0, 0, 0x90, 0xC0, 0, 0)) + bytes(4))  # H.264 on 0xE0, G.711 on 0xC0, CRC left 0
ES_PREFIXES = ((), (ES_SPS, ES_PPS), (bytes.fromhex('0605ff'),), (bytes.fromhex('0910'),), (ES_SPS, ES_PPS, bytes.fromhex('0605ff')))
ES_HEADER_SETS = ('', 's', 'm', 'sm', 'mm')  # s = system header, m = program stream map, before the PES


def _es_ue(value):
    value += 1
    return '0' * (value.bit_length() - 1) + format(value, 'b')


def es_slice(rng, nal_header, slice_type, size):
    """A synthetic slice NAL: header byte, first_mb_in_slice and slice_type as ue(v), then
    random bytes without zero bytes (no start code or emulation prevention can appear)."""
    while True:
        bits = _es_ue(rng.randrange(0, 300)) + _es_ue(slice_type) + ''.join(rng.choice('01') for _ in range(12))
        bits += '1' + '0' * (-(len(bits) + 1) % 8)
        nal = bytes([nal_header]) + int(bits, 2).to_bytes(len(bits) // 8, 'big') + bytes(rng.randrange(1, 256) for _ in range(size))
        if b'\0\0' not in nal[1:12]:
            return nal


def es_pts(pts):
    return bytes([0x21 | (((pts >> 30) & 7) << 1), (pts >> 22) & 0xFF, (((pts >> 15) & 0x7F) << 1) | 1, (pts >> 7) & 0xFF, ((pts & 0x7F) << 1) | 1])


def es_pes(stream_id, payload, pts=None):
    header = bytes((0x80, 0x00, 0x00)) if pts is None else bytes((0x80, 0x80, 0x05)) + es_pts(pts)
    return b'\0\0\1' + bytes([stream_id]) + struct.pack('!H', len(header) + len(payload)) + header + payload


def es_pack(parts, stream_id=0xE0, headers='', pts=None, stuffing=0, middle_map=None, map_after=False):
    """One MPEG-PS pack: pack header (+ stuffing), the headers named in ``headers`` (s =
    system header, m = program stream map), the PES of ``parts`` (a map before part
    ``middle_map``), optionally a map after the last PES."""
    out = b'\0\0\1\xba' + bytes((0x44, 0, 4, 0, 4, 1, 0, 0, 3, 0xF8 | stuffing)) + b'\xff' * stuffing
    out += b''.join({'s': ES_SYSTEM_UNIT, 'm': ES_MAP_UNIT}[h] for h in headers)
    for k, part in enumerate(parts):
        if k and k == middle_map:
            out += ES_MAP_UNIT
        out += es_pes(stream_id, part, pts if k == 0 else None)
    return out + (ES_MAP_UNIT if map_after else b'')


def es_random_pack(rng, index):
    if rng.random() < .22:
        return es_pack([rng.randbytes(rng.randrange(20, 400))], 0xC0, rng.choice(ES_HEADER_SETS), rng.choice((None, 3600 * index)),
                       rng.randrange(4))
    slice_type = rng.choice(tuple(range(10)) + (11, 12, 30))
    nals = list(rng.choice(ES_PREFIXES)) + [es_slice(rng, rng.choice((0x41, 0x65, 0x21, 0x01)), slice_type, rng.randrange(30, 2500))]
    if rng.random() < .2:
        nals.append(es_slice(rng, 0x41, rng.randrange(10), rng.randrange(30, 300)))
    es = b''.join(b'\0\0\0\1' + nal for nal in nals)
    k = rng.choice((1, 1, 2, 3, 4))
    cuts = sorted(rng.sample(range(1, len(es)), k - 1))
    parts = [es[a:b] for a, b in zip([0] + cuts, cuts + [len(es)])]
    return es_pack(parts, 0xE0, rng.choice(ES_HEADER_SETS), rng.choice((None, 3600 * index)), rng.randrange(4),
                   rng.choice((None, None, 1, 2, 3)), rng.random() < .15)


def es_callback_cases():
    """label -> {'before': packs sent before SetESCallBack, 'after': packs sent after it,
    'split': each pack sent in two RTP packets}. Synthetic, deterministic."""
    rng = random.Random(20261201); out = {}

    def video(index, size, slice_type=0, **options):
        es = b'\0\0\0\1' + es_slice(rng, 0x41, slice_type, size)
        k = options.pop('pes', 1); step = len(es) // k
        return es_pack([es[j * step:(j + 1) * step if j < k - 1 else len(es)] for j in range(k)], pts=3600 * index, **options)
    out['one_pes_lengths'] = {'before': [], 'after': [video(i, 40 + 97 * i) for i in range(12)]}
    for k in (2, 3, 4, 5):
        out['pes_%d' % k] = {'before': [], 'after': [video(i, 300 + 31 * i, pes=k) for i in range(5)]}
    out['slice_types'] = {'before': [], 'after': [video(i, 120 + i, slice_type=st) for i, st in enumerate(list(range(10)) + [11, 12, 0])]}
    out['nal_types'] = {'before': [], 'after': [es_pack([b'\0\0\0\1' + es_slice(rng, 0x60 | t, 2, 60 + t)], pts=3600 * t) for t in range(32)]}
    out['headers'] = {'before': [], 'after': [video(i, 150 + 11 * i, headers=h) for i, h in enumerate(ES_HEADER_SETS + ('ss', 'msm'))]}
    out['map_positions'] = {'before': [], 'after': [video(i, 300 + 7 * i, pes=3, middle_map=(None, 1, 2)[i % 3], map_after=i % 2 == 1) for i in range(7)]}
    out['audio'] = {'before': [], 'after': [video(0, 200)] + [es_pack([rng.randbytes(50 + 9 * i)], 0xC0, ES_HEADER_SETS[i % 5], 3600 * i) for i in range(1, 7)]
                    + [video(7, 210), video(8, 220)]}
    sizes = (100, 251, 252, 253, 254, 300, 600, 1200, 2000)
    out['audio_no_pts'] = {'before': [], 'after': [video(0, 150)] + [es_pack([rng.randbytes(n)], 0xC0, ES_HEADER_SETS[k % 5], None)
                                                                   for k, n in enumerate(sizes)] + [video(1, 160)]}
    out['audio_pts_then_none'] = {'before': [], 'after': [video(0, 150)] + [es_pack([rng.randbytes(n)], 0xC0, '', pts)
                                  for n, pts in ((300, 3600), (300, None), (500, None), (300, 7200), (260, None))] + [video(1, 160)]}
    out['before_registration'] = {'before': [video(i, 100 + i) for i in range(3)], 'after': [video(3 + i, 200 + 13 * i) for i in range(5)]}
    out['split_rtp'] = {'before': [], 'after': [video(i, 400 + i) for i in range(5)], 'split': True}
    for seed in range(8):
        stream = random.Random(7000 + seed)
        out['random_%d' % seed] = {'before': [], 'after': [es_random_pack(stream, i) for i in range(20)]}
    return out


def section_es_callback(ctx):
    """SetESCallBack on a RealPlaySpecial handle (link mode 0) under tools/loopback_netguard.py:
    a loopback RTSP fake answers DESCRIBE (SDP with a=Media_header:MEDIAINFO=ES_IMKH), SETUP
    (RTP/AVP/TCP interleaved=0-1), PLAY, TEARDOWN, and sends each es_callback_cases pack as one
    $-interleaved RTP packet (two when 'split') on the control connection: the 'before' packs
    right after PLAY, then the callback is set (user 0x1234), then the 'after' packs 0.12 s
    apart; stop 1 s after the last. Recorded per callback: type, size, SHA-256 of the data;
    whether the first argument was the handle and the user pointer came back; the RTSP
    methods; the header bytes of type 0."""
    import re
    import loopback_netguard as guard
    guard.install()
    import fn_preview_alarm_sdk_capture as raw
    import preview_sdk_capture as pc
    preview = pc.Bench(ctx.sdk)
    escb = C.CFUNCTYPE(None, U64, U64, U64, U64, U64, U64)
    special = ctx.sdk.fn('NET_DVR_RealPlaySpecial', [oracle.I32, C.c_void_p, pc.REALDATA, C.c_void_p], oracle.I32)
    set_es = ctx.sdk.fn('NET_DVR_SetESCallBack', [oracle.I32, escb, C.c_void_p], oracle.I32)
    crlf = '\r\n'

    def sdp():
        return crlf.join(['v=0', 'o=- 1 0 IN IP4 0.0.0.0', 's=Synthetic Media Server', 'e=NONE', 'c=IN IP4 0.0.0.0', 't=0 0',
                          'a=control:*', 'a=range:npt=now-', 'm=video 0 RTP/AVP 96', 'a=rtpmap:96 MP2P/90000', 'a=control:trackID=1',
                          'a=Media_header:MEDIAINFO=%s;' % ES_IMKH.hex().upper(), 'a=appversion:1.0']) + crlf

    def run(case):
        before_sent, registered, done = threading.Event(), threading.Event(), threading.Event()
        methods, seen = [], []

        def send(conn):
            seq = 1
            for group, packs in (('before', case['before']), ('after', case['after'])):
                if group == 'after':
                    before_sent.set(); registered.wait(10); time.sleep(.3)
                for index, pack in enumerate(packs):
                    pieces = [pack[:len(pack) // 2], pack[len(pack) // 2:]] if case.get('split') else [pack]
                    for j, piece in enumerate(pieces):
                        packet = struct.pack('!BBHII', 0x80, (0x80 if j == len(pieces) - 1 else 0) | 96, seq, 3600 * index, 0x11223344) + piece
                        conn.sendall(b'$\x00' + struct.pack('!H', len(packet)) + packet); seq += 1
                    time.sleep(.12)
            done.set()

        def serve(conn):
            conn.settimeout(20); buffer = b''
            try:
                while True:
                    chunk = conn.recv(65536)
                    if not chunk:
                        return
                    buffer += chunk
                    while b'\r\n\r\n' in buffer:
                        head, buffer = buffer.split(b'\r\n\r\n', 1); text = head.decode('latin1'); method = text.split(' ', 1)[0]
                        url = text.split(' ')[1].rstrip('/') + '/'; cseq = re.search(r'(?i)cseq:\s*(\d+)', text).group(1)
                        methods.append(method)
                        if method == 'DESCRIBE':
                            body = sdp()
                            reply = 'RTSP/1.0 200 OK\r\nCSeq: %s\r\nContent-Type: application/sdp\r\nContent-Base: %s\r\nContent-Length: %d\r\n\r\n%s' % (cseq, url, len(body), body)
                        elif method == 'SETUP':
                            reply = 'RTSP/1.0 200 OK\r\nCSeq: %s\r\nSession: 12345678;timeout=60\r\nTransport: RTP/AVP/TCP;unicast;interleaved=0-1;ssrc=11223344\r\n\r\n' % cseq
                        elif method == 'PLAY':
                            reply = 'RTSP/1.0 200 OK\r\nCSeq: %s\r\nSession: 12345678\r\nRTP-Info: url=%strackID=1;seq=1;rtptime=0\r\n\r\n' % (cseq, url)
                        else:
                            reply = 'RTSP/1.0 200 OK\r\nCSeq: %s\r\nSession: 12345678\r\n\r\n' % cseq
                        conn.sendall(reply.encode())
                        if method == 'PLAY':
                            threading.Thread(target=send, args=(conn,), daemon=True).start()
            except OSError:
                pass
        listener = socket.socket(); listener.bind((oracle.LOOPBACK, 0)); listener.listen(4); port = listener.getsockname()[1]

        def accept():
            while True:
                try:
                    conn, address = listener.accept()
                except OSError:
                    return
                if address[0] == oracle.LOOPBACK:
                    threading.Thread(target=serve, args=(conn,), daemon=True).start()
        threading.Thread(target=accept, daemon=True).start()

        @escb
        def on_es(handle, kind, buffer, size, user, _unused):
            data = C.string_at(buffer, size) if buffer and size else b''
            seen.append((handle, kind, user, data))

        def port_reply(conn, packet, device):
            conn.sendall(oracle.frame(1, 1, struct.pack('!IH', 60, port) + bytes(54)))
        row = {}
        with raw.Device({0x20c04: port_reply}) as device, ctx.sdk.login(device) as uid:
            url = ('rtsp://%s:%d/Streaming/Channels/101' % (oracle.LOOPBACK, port)).encode()
            info = bytearray(1024 + 4 + 8 + 4 + 4 + 64 + 64); info[:len(url)] = url
            struct.pack_into('<I', info, 1040, 1)
            info_buffer = ctx.buf(len(info), data=bytes(info))
            handle = special(uid, ctx.addr(info_buffer), pc.REALDATA(0), None)
            row['handle_ok'] = handle >= 0
            if handle >= 0:
                before_sent.wait(10); time.sleep(.4)
                row['set'] = [set_es(handle, on_es, C.c_void_p(0x1234)), ctx.sdk.last_error()]
                registered.set(); done.wait(60); time.sleep(1.0)
                preview.stop(handle); time.sleep(.4)
        listener.close()
        row['rtsp_methods'] = methods
        row['callbacks'] = [[kind, len(data), hashlib.sha256(data).hexdigest()] for _, kind, _, data in seen]
        row['header_hex'] = next((data.hex() for _, kind, _, data in seen if kind == 0), None)
        row['first_is_handle'] = all(first == handle for first, _, _, _ in seen)
        row['user_back'] = all(user == 0x1234 for _, _, user, _ in seen)
        return row
    return {'cases': {label: run(case) for label, case in es_callback_cases().items()}}


SPECIAL_NONCE = '0123456789abcdef0123456789abcdef'  # synthetic


class RtspSpecialFake:
    """Loopback RTSP server for RealPlaySpecial (SDK capture and native test alike): answers
    DESCRIBE / SETUP / PLAY / HEARTBEAT / TEARDOWN as configured by the case, records every
    request (raw text and arrival time) and, once ``go`` is set after PLAY, sends the case
    packs as $-interleaved RTP on channel 0, 0.1 s apart."""

    def __init__(self, case):
        self.case = case; self.requests = []; self.go = threading.Event(); self.packs_sent = threading.Event()
        self.sock = socket.socket(); self.sock.bind((oracle.LOOPBACK, 0)); self.sock.listen(4); self.port = self.sock.getsockname()[1]
        self.t0 = time.monotonic()
        threading.Thread(target=self._accept, daemon=True).start()

    def url(self):
        return self.case.get('url', 'rtsp://127.0.0.1/Streaming/Channels/101').format(port=self.port)

    def close(self):
        self.sock.close()

    def _accept(self):
        while True:
            try:
                conn, address = self.sock.accept()
            except OSError:
                return
            if address[0] == oracle.LOOPBACK:
                threading.Thread(target=self._serve, args=(conn,), daemon=True).start()

    def _sdp(self):
        lines = ['v=0', 'o=- 1 0 IN IP4 0.0.0.0', 's=Synthetic Media Server', 'e=NONE', 'c=IN IP4 0.0.0.0', 't=0 0', 'a=control:*',
                 'a=range:npt=now-', 'm=video 0 RTP/AVP 96', 'a=rtpmap:96 MP2P/90000', 'a=control:' + self.case.get('control', 'trackID=1').format(port=self.port)]
        lines += self.case.get('extra_sdp', []) + ['a=Media_header:MEDIAINFO=%s;' % self.case.get('imkh', ES_IMKH).hex().upper(), 'a=appversion:1.0']
        return '\r\n'.join(lines) + '\r\n'

    def _challenge(self):
        kind = self.case.get('auth')
        if kind == 'basic':
            return 'WWW-Authenticate: Basic realm="Synthetic"\r\n'
        extra = {'digest_qop': ', qop="auth"', 'digest_opaque': ', opaque="5ccc", algorithm="MD5", stale=FALSE'}.get(kind, '')
        return 'WWW-Authenticate: Digest realm="Synthetic", nonce="%s"%s\r\n' % (SPECIAL_NONCE, extra)

    def _send_packs(self, conn):
        self.go.wait(20)
        for index, pack in enumerate(self.case.get('packs', [])):
            packet = struct.pack('!BBHII', 0x80, 0xE0, index + 1, 3600 * index, 0x11223344) + pack
            try:
                conn.sendall(b'$\x00' + struct.pack('!H', len(packet)) + packet)
            except OSError:
                break
            time.sleep(.1)
        self.packs_sent.set()

    def _serve(self, conn):
        import re
        conn.settimeout(40); buffer = b''; case = self.case
        try:
            while True:
                chunk = conn.recv(65536)
                if not chunk:
                    return
                buffer += chunk
                while b'\r\n\r\n' in buffer:
                    head, buffer = buffer.split(b'\r\n\r\n', 1)
                    self.requests.append((time.monotonic() - self.t0, (head + b'\r\n\r\n').decode('latin1')))
                    text = head.decode('latin1'); method = text.split(' ', 1)[0]; url = text.split(' ')[1]
                    found = re.search(r'(?i)cseq:\s*(\d+)', text); cseq = found.group(1) if found else '0'
                    credentials = re.search(r'(?im)^authorization:\s*\S+\s+\S', text) is not None and not case.get('auth_never')
                    status = '200 OK'; extra = ''; body = ''
                    if method == 'DESCRIBE' and case.get('auth') and not credentials:
                        status, extra = '401 Unauthorized', self._challenge()
                    elif method == 'DESCRIBE':
                        status = case.get('describe_status', '200 OK') if not credentials or case.get('describe_status_always') else '200 OK'
                        body = self._sdp() if status.startswith('200') else ''
                        extra = 'Content-Type: application/sdp\r\nContent-Base: %s/\r\nContent-Length: %d\r\n' % (url.rstrip('/'), len(body))
                    elif method == 'SETUP':
                        status = case.get('setup_status', '200 OK')
                        extra = 'Session: %s\r\nTransport: RTP/AVP/TCP;unicast;interleaved=0-1;ssrc=11223344\r\n' % case.get('session', '12345678;timeout=60')
                    elif method == 'PLAY':
                        status = case.get('play_status', '200 OK')
                        extra = 'Session: 12345678\r\nRTP-Info: url=%s;seq=1;rtptime=0\r\n' % url
                    else:
                        extra = 'Session: 12345678\r\n'
                    conn.sendall(('RTSP/1.0 %s\r\nCSeq: %s\r\n%s\r\n%s' % (status, cseq, extra, body)).encode('latin1'))
                    if method == 'PLAY' and status.startswith('200'):
                        threading.Thread(target=self._send_packs, args=(conn,), daemon=True).start()
        except OSError:
            pass


def rtsp_special_cases():
    """label -> fake configuration (+ 'link', 'duration' after the packs). Synthetic."""
    def packs(seed, count=8):
        stream = random.Random(9100 + seed)
        return [es_random_pack(stream, i) for i in range(count)]
    cases = {
        'plain': {'packs': packs(0)},
        'link4': {'link': 4, 'packs': packs(1)},
        'explicit_port': {'url': 'rtsp://127.0.0.1:{port}/Streaming/Channels/101', 'packs': packs(2)},
        'basic': {'auth': 'basic', 'packs': packs(3)},
        'digest': {'auth': 'digest', 'packs': packs(4)},
        'digest_qop': {'auth': 'digest_qop', 'packs': packs(5)},
        'digest_opaque': {'auth': 'digest_opaque', 'packs': packs(6)},
        'url_credentials_digest': {'url': 'rtsp://user1:pw1@127.0.0.1/Streaming/Channels/101', 'auth': 'digest', 'packs': packs(7)},
        'url_slash': {'url': 'rtsp://127.0.0.1/Streaming/Channels/101/', 'packs': packs(8)},
        'control_absolute': {'control': 'rtsp://127.0.0.1/abs/trackID=7', 'packs': packs(9)},
        'two_tracks': {'extra_sdp': ['m=audio 0 RTP/AVP 0', 'a=rtpmap:0 PCMU/8000', 'a=control:trackID=2'], 'packs': packs(10)},
        'session_plain_heartbeat': {'session': '87654321', 'packs': packs(11, 4), 'duration': 11.0},
        'digest_heartbeat': {'auth': 'digest', 'packs': packs(12, 4), 'duration': 11.0},
        'query_closed': {'query': 'close', 'packs': packs(13)},
        'describe_404': {'describe_status': '404 Not Found', 'describe_status_always': True},
        'auth_refused_basic': {'auth': 'basic', 'auth_never': True},
        'auth_refused_digest': {'auth': 'digest', 'auth_never': True},
        'setup_454': {'setup_status': '454 Session Not Found', 'packs': packs(14, 3)},
        'play_454': {'play_status': '454 Session Not Found', 'packs': packs(15, 3)},
        'no_server': {'no_server': True},
    }
    return cases


def section_rtsp_special(ctx):
    """RealPlaySpecial (link mode 0 or 4) against RtspSpecialFake under tools/loopback_netguard.py
    (a URL without port reaches the fake through REDIRECT 554 -> fake port), then SetESCallBack
    (user 0x1234), the case packs, the case duration, StopRealPlay. Recorded: handle / SDK
    error, the 0x20c04 query tails, every RTSP request text (the fake port as {port}) and its
    time after PLAY, the data callback calls and the ES callbacks (type, size, SHA-256)."""
    import loopback_netguard as guard
    guard.install()
    import fn_preview_alarm_sdk_capture as raw
    import preview_sdk_capture as pc
    preview = pc.Bench(ctx.sdk)
    escb = C.CFUNCTYPE(None, U64, U64, U64, U64, U64, U64)
    special = ctx.sdk.fn('NET_DVR_RealPlaySpecial', [oracle.I32, C.c_void_p, pc.REALDATA, C.c_void_p], oracle.I32)
    set_es = ctx.sdk.fn('NET_DVR_SetESCallBack', [oracle.I32, escb, C.c_void_p], oracle.I32)
    out = {}
    for label, case in rtsp_special_cases().items():
        fake = RtspSpecialFake(case); guard.REDIRECT[554] = fake.port
        data_calls, es_calls, queries = [], [], []

        @pc.REALDATA
        def on_data(handle, kind, buffer, size, user):
            data_calls.append([kind, size])

        @escb
        def on_es(handle, kind, buffer, size, user, _unused):
            data = C.string_at(buffer, size) if buffer and size else b''
            es_calls.append([kind, len(data), hashlib.sha256(data).hexdigest()])

        def port_reply(conn, packet, device):
            queries.append(packet[32:].hex())
            if case.get('query') == 'close':
                return False
            conn.sendall(oracle.frame(1, 1, struct.pack('!IH', 60, fake.port) + bytes(54)))
        row = {}
        with raw.Device({0x20c04: port_reply}) as device, ctx.sdk.login(device) as uid:
            url = ('rtsp://127.0.0.1:9/x' if case.get('no_server') else fake.url()).encode()
            info = bytearray(1024 + 4 + 8 + 4 + 4 + 64 + 64); info[:len(url)] = url
            struct.pack_into('<I', info, 1024, case.get('link', 0)); struct.pack_into('<I', info, 1040, 1)
            info_buffer = ctx.buf(len(info), data=bytes(info))
            handle = special(uid, ctx.addr(info_buffer), on_data, C.c_void_p(0x77))
            row['handle_ok'] = handle >= 0; row['sdk_error'] = 0 if handle >= 0 else ctx.sdk.last_error()
            if handle >= 0:
                row['set_es'] = [set_es(handle, on_es, C.c_void_p(0x1234)), ctx.sdk.last_error()]
                fake.go.set(); fake.packs_sent.wait(20); time.sleep(case.get('duration', .8))
                preview.stop(handle); time.sleep(.4)
        fake.close(); guard.REDIRECT.pop(554, None)
        play = next((t for t, text in fake.requests if text.startswith('PLAY ')), None)
        row['requests'] = [text.replace(':%d/' % fake.port, ':{port}/') for _, text in fake.requests]
        row['after_play_s'] = [round(t - play, 1) if play is not None else None for t, _ in fake.requests]
        row['queries'] = queries; row['data_calls'] = data_calls; row['es_callbacks'] = es_calls
        out[label] = row
    return {'cases': out}


ES_PPS = bytes.fromhex('68ce3c80')  # synthetic


def es_sps(width, height):
    """A synthetic baseline SPS NAL (header included) for a width x height picture."""
    bits = '01100111' + format(66, '08b') + '00000000' + format(30, '08b')
    bits += _es_ue(0) + _es_ue(0) + _es_ue(0) + _es_ue(0) + _es_ue(1) + '0'
    bits += _es_ue((width + 15) // 16 - 1) + _es_ue((height + 15) // 16 - 1) + '1' + '1' + '0' + '0' + '1'
    bits += '0' * (-len(bits) % 8)
    nal = int(bits, 2).to_bytes(len(bits) // 8, 'big')
    assert b'\0\0' not in nal
    return nal


def ps_mux_imkh(channels, bits, rate, bitrate, audio_format=0x7110):
    return (b'IMKH' + bytes.fromhex('010100000200' '0100') + struct.pack('<HBBII', audio_format, channels, bits, rate, bitrate) + bytes(16))


def ps_mux_frame(rng, kind, pts, *, size=None, sps=None, pes=1, headers='', extra=()):
    """One video pack: optional SPS + PPS, ``extra`` NALs, one slice of the frame kind."""
    slice_type = {'I': rng.choice((2, 7)), 'P': rng.choice((0, 5)), 'B': rng.choice((1, 6))}[kind]
    header = 0x65 if kind == 'I' and sps else (0x41 if kind != 'B' else 0x01)
    nals = ([sps, ES_PPS] if sps else []) + list(extra) + [es_slice(rng, header, slice_type, size or rng.randrange(40, 3000))]
    es = b''.join(b'\0\0\0\1' + nal for nal in nals)
    cuts = sorted(rng.sample(range(1, len(es)), pes - 1))
    return es_pack([es[a:b] for a, b in zip([0] + cuts, cuts + [len(es)])], 0xE0, headers, pts)


def ps_mux_random(seed, count=20):
    rng = random.Random(seed); packs = []; pts = rng.randrange(0, 90000)
    sizes = ((640, 480), (1280, 720), (1920, 1088), (352, 288), (2560, 1440))
    for index in range(count):
        if index and rng.random() < .2:
            packs.append(es_pack([rng.randbytes(rng.randrange(40, 900))], 0xC0, '', max(0, pts - rng.randrange(0, 3000))))
            if rng.random() < .3:
                packs.append(es_pack([rng.randbytes(rng.randrange(20, 300))], 0xC0, '', None))
        kind = 'I' if index == 0 or rng.random() < .15 else rng.choice('PPB')
        sps = es_sps(*rng.choice(sizes)) if kind == 'I' and rng.random() < .85 else None
        extra = [bytes.fromhex('0605ff')] if rng.random() < .3 else []
        big = rng.random() < .15
        packs.append(ps_mux_frame(rng, kind, pts, size=rng.randrange(5100, 15000) if big else None, sps=sps, pes=rng.choice((1, 1, 2, 3)),
                                  headers='m' if index == 0 else rng.choice(('', '', '', 's', 'm', 'sm')), extra=extra))
        pts += rng.choice((3600, 3600, 3000, 1800)) + rng.randrange(0, 90)
    return packs


def ps_mux_cases():
    """label -> RtspSpecialFake case (packs, optional SDP IMKH). Synthetic."""
    rng = random.Random(20261202); cases = {}
    key = lambda pts, **kw: ps_mux_frame(rng, 'I', pts, sps=es_sps(1280, 720), **kw)
    frame = lambda kind, pts, **kw: ps_mux_frame(rng, kind, pts, **kw)
    cases['start_at_map'] = {'packs': [frame('P', 0), key(3600), key(7200, headers='m'), frame('P', 10800), frame('B', 14400), frame('P', 18000)]}
    cases['frame_types'] = {'packs': [key(0, headers='m')] + [frame(k, 3600 * i) for i, k in enumerate('PBBPIPBBP', 1)]}
    cases['fragments'] = {'packs': [key(0, headers='m', size=12000), frame('P', 3600, size=5100), frame('B', 7200, size=11000),
                                    frame('P', 10800, size=6000, extra=[bytes.fromhex('0605ff')]), frame('P', 14400, size=40)]}
    cases['piece_threshold'] = {'packs': [key(0, headers='m')] + [frame('P', 3600 * (i + 1), size=n) for i, n in enumerate(range(5096, 5112))] + [frame('P', 90000)]}
    cases['audio'] = {'packs': [key(0, headers='m'), es_pack([rng.randbytes(160)], 0xC0, '', 3500), es_pack([rng.randbytes(320)], 0xC0, '', 3999),
                                es_pack([rng.randbytes(80)], 0xC0, '', None), frame('P', 7200), es_pack([rng.randbytes(1000)], 0xC0, '', 7300), frame('P', 10800)],
                      'imkh': ps_mux_imkh(1, 16, 8000, 64000)}
    cases['imkh_audio_44k'] = {'packs': [key(0, headers='m'), frame('P', 3600), key(7200), frame('P', 10800)], 'imkh': ps_mux_imkh(2, 16, 44100, 128000, 0x2001)}
    cases['same_and_missing_pts'] = {'packs': [key(0, headers='m'), frame('P', 3600), frame('P', 3600), frame('P', None), frame('P', 7200), frame('P', 3600), frame('P', 10800)]}
    cases['quantized_pts'] = {'packs': [key(1, headers='m'), frame('P', 3601), frame('B', 7245), frame('P', 10799), key(14444), frame('P', 18089)]}
    cases['resolutions'] = {'packs': [ps_mux_frame(rng, 'I', 3600 * i, sps=es_sps(w, h), headers='m' if not i else '') for i, (w, h) in
                                      enumerate(((640, 480), (1920, 1088), (352, 288), (3840, 2160)))] + [frame('I', 14400), frame('P', 18000)]}
    cases['time_carry'] = {'packs': [key(0, headers='m'), frame('P', 3000), key(99000), key(189000), key(900000), key(5400000), frame('P', 5403000)]}
    for seed in range(6):
        cases['random_%d' % seed] = {'packs': ps_mux_random(31000 + seed)}
    return cases


def section_ps_mux(ctx):
    """The RealPlaySpecial data callback on RtspSpecialFake under tools/loopback_netguard.py
    (no SetESCallBack): each ps_mux_cases stream once. Recorded per callback: type, size,
    SHA-256; and the 7 time bytes of the first PSM the SDK wrote (its local wall clock),
    which the native side needs as its clock."""
    import loopback_netguard as guard
    guard.install()
    import fn_preview_alarm_sdk_capture as raw
    import preview_sdk_capture as pc
    preview = pc.Bench(ctx.sdk)
    special = ctx.sdk.fn('NET_DVR_RealPlaySpecial', [oracle.I32, C.c_void_p, pc.REALDATA, C.c_void_p], oracle.I32)
    out = {}
    for label, case in ps_mux_cases().items():
        fake = RtspSpecialFake(case); guard.REDIRECT[554] = fake.port; calls = []; first_time = []

        @pc.REALDATA
        def on_data(handle, kind, buffer, size, user):
            data = C.string_at(buffer, size) if size else b''
            calls.append([kind, len(data), hashlib.sha256(data).hexdigest()])
            at = data.find(b'\0\0\1\xbc')
            if at >= 0 and not first_time:
                first_time.append(data[at + 16:at + 23].hex())

        def port_reply(conn, packet, device):
            conn.sendall(oracle.frame(1, 1, struct.pack('!IH', 60, fake.port) + bytes(54)))
        row = {}
        with raw.Device({0x20c04: port_reply}) as device, ctx.sdk.login(device) as uid:
            url = fake.url().encode()
            info = bytearray(1024 + 4 + 8 + 4 + 4 + 64 + 64); info[:len(url)] = url; struct.pack_into('<I', info, 1040, 1)
            info_buffer = ctx.buf(len(info), data=bytes(info))
            handle = special(uid, ctx.addr(info_buffer), on_data, C.c_void_p(0x77))
            row['handle_ok'] = handle >= 0
            if handle >= 0:
                fake.go.set(); fake.packs_sent.wait(30); time.sleep(.8)
                preview.stop(handle); time.sleep(.4)
        fake.close(); guard.REDIRECT.pop(554, None)
        row['callbacks'] = calls; row['first_map_time_hex'] = first_time[0] if first_time else None
        out[label] = row
    return {'cases': out}


CLOSE_UPLOAD_PHASES = ('waiting_answer', 'after_answer_s1', 'after_answer_s0', 'after_device_close', 'immediately')


def _device_watch(conn, seen, idle=5.0):
    """Wait on the device side until the SDK ends the connection; note how and when."""
    conn.settimeout(.1); started = time.monotonic()
    while time.monotonic() - started < idle:
        try:
            data = conn.recv(65536)
        except socket.timeout:
            continue
        except OSError:
            seen['end'] = ('reset', time.monotonic()); return
        if not data:
            seen['end'] = ('eof', time.monotonic()); return
        seen.setdefault('extra', b''); seen['extra'] += data
    seen['end'] = ('open', time.monotonic())


def section_close_upload_handle(ctx):
    """CloseUploadHandle on PicUpload handles (the handle family it closes) at each phase of the
    upload; the fake device records the file bytes, then how the SDK ended the connection
    (reset / eof / still open) and whether that was before or after the close call. Recorded:
    results of a first and a second close, GetPicUploadState / Progress before and after,
    UploadClose after, the commands the device received."""
    import tempfile
    import fn_preview_alarm_sdk_capture as raw
    folder = tempfile.mkdtemp(prefix='closeupload-'); path = os.path.join(folder, 'synthetic.jpg')
    with open(path, 'wb') as handle:
        handle.write(UPLOAD_JPEG)
    name = ctx.buf(1024, data=path.encode('mbcs')); parameter = ctx.buf(256, data=struct.pack('<I', 80) + bytes(76))
    out = {}
    for phase in CLOSE_UPLOAD_PHASES:
        seen = {}

        def handler(conn, packet, device, phase=phase, seen=seen):
            conn.sendall(ACK); conn.settimeout(.5); data = b''; started = time.monotonic()
            while len(data) < len(UPLOAD_JPEG) + 4 and time.monotonic() - started < 2:
                try:
                    chunk = conn.recv(65536)
                except socket.timeout:
                    continue
                except OSError:
                    break
                if not chunk:
                    break
                data += chunk
            seen['data'] = data
            if phase == 'after_answer_s1':
                conn.sendall(ACK)
            elif phase == 'after_answer_s0':
                conn.sendall(frame_reply('s0'))
            elif phase == 'after_device_close':
                seen['end'] = ('device_closed', time.monotonic()); return False
            _device_watch(conn, seen); return False
        with raw.Device({0x11131a: handler}) as device, ctx.sdk.login(device) as uid:
            device.take()
            opened = ctx.call('NET_DVR_PicUpload', [uid, ctx.addr(name), ctx.addr(parameter)]); handle = opened['ret']
            if phase != 'immediately':
                time.sleep(1.0)
            before = [ctx.call('NET_DVR_GetPicUploadState', [handle]), ctx.call('NET_DVR_GetPicUploadProgress', [handle])]
            closed_at = time.monotonic()
            first = ctx.call('NET_DVR_CloseUploadHandle', [handle]); second = ctx.call('NET_DVR_CloseUploadHandle', [handle])
            after = {'state': ctx.call('NET_DVR_GetPicUploadState', [handle]), 'progress': ctx.call('NET_DVR_GetPicUploadProgress', [handle]),
                     'upload_close': ctx.call('NET_DVR_UploadClose', [handle])}
            time.sleep(1.5)
            commands = [struct.unpack_from('!I', p, 12)[0] for p in device.take()]
        end = seen.get('end', ('none', closed_at))
        out[phase] = {'open': opened, 'before': before, 'first_close': first, 'second_close': second, 'after': after,
                      'device_end': end[0], 'end_before_close': end[1] < closed_at, 'data_equals_file': seen.get('data') == struct.pack('!I', len(UPLOAD_JPEG) + 4) + UPLOAD_JPEG,
                      'extra_bytes': len(seen.get('extra', b'')), 'commands': [c for c in commands if c not in (0x10000, 0x10100)]}
    os.remove(path); os.rmdir(folder)
    return out


DOWNLOAD_INFO_POINTS = (.05, 1.0, 2.5, 4.0, 6.5)


def section_download_state_info(ctx):
    """GetDownloadStateInfo(handle, structure) DURING a StartDownload type-1 transfer (40000
    bytes, 1 KiB blocks every 0.15 s, end 21) at several moments, with exact-size buffers ending
    on a guard page (PAGE_NOACCESS right after the last byte), dwSize 0..260 (step 4) and 512..4096,
    plus 140 with a 1024-byte buffer; after StopDownload; the 140-byte call on every StartDownload
    type; an unknown handle. Recorded: result, error, which bytes the SDK wrote and their value."""
    import tempfile
    import fn_maintenance_sdk_capture as fm
    k32 = C.WinDLL('kernel32', use_last_error=True)
    k32.VirtualAlloc.restype = C.c_void_p; k32.VirtualAlloc.argtypes = [C.c_void_p, C.c_size_t, C.c_uint32, C.c_uint32]
    k32.VirtualProtect.argtypes = [C.c_void_p, C.c_size_t, C.c_uint32, C.POINTER(C.c_uint32)]
    page = 4096; base = k32.VirtualAlloc(None, 2 * page, 0x3000, 0x04); old = C.c_uint32()
    assert k32.VirtualProtect(base + page, page, 0x01, C.byref(old))
    info = C.CFUNCTYPE(oracle.I32, oracle.I32, C.c_void_p)(C.cast(ctx.sdk.lib.NET_DVR_GetDownloadStateInfo, C.c_void_p).value)

    def call(handle, size, dword, buffer_size=None):
        buffer_size = buffer_size or size; pointer = base + page - buffer_size
        C.memset(base, 0xEE, page); struct.pack_into('<I', (C.c_char * buffer_size).from_address(pointer), 0, dword)
        before = C.string_at(pointer, buffer_size)
        try:
            ok = info(handle, pointer)
        except OSError as failure:
            return {'violation': str(failure)[:40]}
        after = C.string_at(pointer, buffer_size)
        written = [i for i in range(buffer_size) if before[i] != after[i]]
        return {'ret': ok, 'err': ctx.sdk.last_error(), 'written': [min(written), max(written) + 1] if written else None,
                'written_values': sorted({after[i] for i in written})}
    data = bytes((index * 13 + 7) & 255 for index in range(40000))
    script = [oracle.frame(1, 1, struct.pack('!I', len(data)))]
    for start in range(0, len(data), 1024):
        script += [oracle.block(20, data[start:start + 1024]), .15]
    script += [oracle.block(21), 3.0]
    out = {'points': []}
    device = fm.RawDevice({0x11628b: lambda packet, dev: list(script)})
    with device, ctx.sdk.login(device) as uid:
        download = ctx.sdk.fn('NET_DVR_StartDownload', [oracle.I32, oracle.U32, C.c_void_p, oracle.U32, C.c_char_p], oracle.I32)
        state = ctx.sdk.fn('NET_DVR_GetDownloadState', [oracle.I32, C.POINTER(oracle.U32)], oracle.I32)
        handle = download(uid, 1, None, 0, os.path.join(tempfile.mkdtemp(prefix='dlinfo-'), 'f.bin').encode('mbcs'))
        out['handle_ok'] = handle >= 0; started = time.monotonic()
        for when in DOWNLOAD_INFO_POINTS:
            while time.monotonic() - started < when:
                time.sleep(.01)
            value = oracle.U32(0xAA); result = state(handle, C.byref(value))
            rows = {str(size): call(handle, size, size) for size in list(range(4, 264, 4)) + [512, 1024, 2048, 4096]}
            rows['140_in_1024'] = call(handle, 140, 140, 1024); rows['140_dword_0'] = call(handle, 140, 0)
            out['points'].append({'download_state': [result, value.value], 'rows': rows})
        ctx.sdk.fn('NET_DVR_StopDownload', [oracle.I32], oracle.I32)(handle)
        out['after_stop'] = call(handle, 140, 140)
        from localcamhub_app.cameras.hikvision.camera_native_fn_layouts import DOWNLOAD_TYPES
        types = {}
        for download_type, (command, _form) in sorted(DOWNLOAD_TYPES.items()):
            device.handlers.clear(); device.handlers[command] = lambda packet, dev: [oracle.frame(1, 1, struct.pack('!I', 4096)), oracle.block(20, bytes(1024)), 2.0]
            argument = ctx.buf(64, data=struct.pack('<I', 7))
            typed = download(uid, download_type, ctx.addr(argument), 4, os.path.join(tempfile.mkdtemp(prefix='dlinfo-'), 't.bin').encode('mbcs'))
            time.sleep(.3)
            types[str(download_type)] = {'handle_ok': typed >= 0, 'call': call(typed, 140, 140)}
            ctx.sdk.fn('NET_DVR_StopDownload', [oracle.I32], oracle.I32)(typed)
        out['types'] = types
        out['unknown_handle'] = call(77, 140, 140)
    return out


STOP_UPGRADE_REPLIES = ('ack', 'none', 's0', 's13')


def section_stop_upgrade_transfer(ctx):
    """StopUpgrade(lUserID, 56-byte structure) while an Upgrade_V40 type-1 transfer of a synthetic
    8 MiB file is in progress (the fake device reads the stream slowly; nothing is a real
    firmware and no device is upgraded), per reply to the 0x1119cb request and DWORD at 4 (0, 1):
    result, error (primed to 17 before), the request tail, whether the transfer went on after
    the call (stream bytes received later), GetUpgradeState / Progress after, and what
    CloseUpgradeHandle did to the transfer connection."""
    import random as _random
    import tempfile
    import fn_maintenance_sdk_capture as fm
    path = os.path.join(tempfile.mkdtemp(prefix='stopupgrade-'), 'synthetic.bin')
    with open(path, 'wb') as handle:
        handle.write(_random.Random('synthetic-upgrade').randbytes(8 * 1024 * 1024))
    stop = ctx.sdk.fn('NET_DVR_StopUpgrade', [oracle.I32, C.c_void_p], oracle.I32)
    out = {}
    for reply in STOP_UPGRADE_REPLIES:
        for dword in (0, 1):
            progress = {'got': 0, 'end': None}

            def slow(conn, progress=progress):
                conn.sendall(ACK); conn.settimeout(.3); idle = 0
                while idle < 10:
                    try:
                        chunk = conn.recv(4096)
                    except socket.timeout:
                        idle += 1; continue
                    except OSError:
                        progress['end'] = ('reset', time.monotonic()); return {}
                    if not chunk:
                        progress['end'] = ('eof', time.monotonic()); return {}
                    progress['got'] += len(chunk); idle = 0; time.sleep(.01)
                progress['end'] = ('idle', time.monotonic()); return {}
            answer = {'ack': ACK, 'none': [], 's0': frame_reply('s0'), 's13': frame_reply('s13')}[reply]
            device = fm.RawDevice({0x111163: lambda p, d: ACK, 0x30b01: lambda p, d: fm.Dialog(slow, timeout=15, linger=.3),
                                   0x1119cb: lambda p, d, a=answer: a})
            with device, ctx.sdk.login(device) as uid:
                upgrade = ctx.sdk.fn('NET_DVR_Upgrade_V40', [oracle.I32, oracle.U32, C.c_char_p, C.c_void_p, oracle.U32], oracle.I32)
                state = ctx.sdk.fn('NET_DVR_GetUpgradeState', [oracle.I32], oracle.I32)
                percent = ctx.sdk.fn('NET_DVR_GetUpgradeProgress', [oracle.I32], oracle.I32)
                handle = upgrade(uid, 1, path.encode('mbcs'), None, 0); time.sleep(1.2)
                before = [state(handle), percent(handle)]
                stop(uid, ctx.buf(64))  # dwSize 0: refused locally with 17 (primes the last error)
                got_at_call = progress['got']
                result = stop(uid, ctx.buf(64, data=struct.pack('<II', 56, dword) + bytes(48))); error = ctx.sdk.last_error()
                time.sleep(1.0)
                row = {'transfer_handle_ok': handle >= 0, 'before': before, 'result': result, 'error': error,
                       'transfer_went_on': progress['got'] > got_at_call and progress['end'] is None,
                       'after': [state(handle), percent(handle)]}
                closed_at = time.monotonic()
                row['close_upgrade_handle'] = ctx.sdk.fn('NET_DVR_CloseUpgradeHandle', [oracle.I32], oracle.I32)(handle); time.sleep(.6)
                end = progress['end'] or ('open', time.monotonic())
                row['transfer_end_after_close'] = end[0] if end[1] >= closed_at else 'before close: ' + end[0]
                row['stop_tails'] = [p[32:].hex() for p in device.take(0x1119cb)]
            out['%s/%d' % (reply, dword)] = row
    os.remove(path)
    return out


SUBSCRIBE_STATUSES = tuple(range(0, 1200)) + (1500, 4095, 4096, 65535, 65536, 0x7FFFFFFF, 0x80000000, 0xFFFFFFFF, 0x33333333)
SUBSCRIBE_LENGTHS = (12, 20, 24, 27, 28, 29, 64, 200)


def section_alarm_subscribe_status(ctx):
    """Get/SetAlarmSubscribe on a SetupAlarmChan_V41 handle of a fake device whose login sets the
    capability bit (login-info byte 102 bit 0x10): each call sends 0x117000 / 0x117001 on the
    armed connection and the fake device answers with ONE alarm-channel block of kind 166 whose
    payload is the BE32 status at offset 8 inside a payload of a given length (zero filled, then
    a synthetic SubscribeEvent XML). Recorded: per status 0..1199 and large values (64-byte
    payload) the Get result / error, the Set (length 0) error for a subset, and per payload
    length the error for statuses 7 / 13 (the SDK keeps waiting, error 10 after its receive
    timeout, when the payload is too short or the status is 1)."""
    import fn_maintenance_sdk_capture as fm

    class Setup(C.Structure):
        _fields_ = [('dwSize', oracle.U32), ('byLevel', C.c_ubyte), ('byAlarmInfoType', C.c_ubyte), ('byRetAlarmTypeV40', C.c_ubyte),
                    ('byRetDevInfoVersion', C.c_ubyte), ('byRetVQDAlarmType', C.c_ubyte), ('byFaceAlarmDetection', C.c_ubyte), ('bySupport', C.c_ubyte),
                    ('byBrokenNetHttp', C.c_ubyte), ('wTaskNo', C.c_uint16), ('byDeployType', C.c_ubyte), ('bySubScription', C.c_ubyte),
                    ('byRes1', C.c_ubyte * 2), ('byAlarmTypeURL', C.c_ubyte), ('byCustomCtrl', C.c_ubyte)]
    setup = ctx.sdk.fn('NET_DVR_SetupAlarmChan_V41', [oracle.I32, C.POINTER(Setup)], oracle.I32)
    close = ctx.sdk.fn('NET_DVR_CloseAlarmChan_V30', [oracle.I32], oracle.I32)
    get = ctx.sdk.fn('NET_DVR_GetAlarmSubscribe', [oracle.I32, C.c_void_p, oracle.U32], oracle.I32)
    put = ctx.sdk.fn('NET_DVR_SetAlarmSubscribe', [oracle.I32, C.c_void_p, oracle.U32], oracle.I32)
    queue = []; requests = []; ready = threading.Event()

    def script(conn):
        conn.sendall(ACK); conn.settimeout(.2)
        while not ready.is_set():
            try:
                head = oracle.exact(conn, 16)
            except socket.timeout:
                continue
            except OSError:
                return True
            if head is None:
                return True
            packet = head + (oracle.exact(conn, struct.unpack_from('!I', head)[0] - 16) or b'')
            requests.append(struct.unpack_from('!I', packet, 12)[0])
            if queue:
                conn.sendall(queue.pop(0))
        return True

    def payload(status, length):
        return (struct.pack('!3I', 0, 0, status) + fm.SUBSCRIBE_XML * 2)[:length]
    device = fm.RawDevice(login=fm.CapabilityLogin({102: 0x10}))
    device.handlers[0x111020] = lambda p, d: fm.Dialog(script, timeout=3600, linger=.2)
    out = {'get': {}, 'set': {}, 'lengths': {}}
    with device, ctx.sdk.login(device) as uid:
        s = Setup(); s.dwSize = C.sizeof(Setup); s.bySubScription = 1
        handle = setup(uid, C.byref(s)); time.sleep(.3)
        out['handle_ok'] = handle >= 0
        buffer = ctx.buf(8192, fill=0xEE)

        def run(api, status, length):
            queue.append(oracle.block(166, payload(status, length))); del requests[:]
            started = time.monotonic()
            ok = get(handle, ctx.addr(buffer), 8192) if api == 'get' else put(handle, ctx.addr(ctx.buf(64)), 0)
            error = ctx.sdk.last_error(); del queue[:]
            return [ok, error, round(time.monotonic() - started) >= 2, requests[:1]]
        for status in SUBSCRIBE_STATUSES:
            if status == 1:
                continue  # status 1: the SDK keeps waiting (measured in 'lengths')
            out['get'][str(status)] = run('get', status, 64)
        for status in (0, 2, 3, 7, 13, 23, 39, 71, 100, 955, 1199, 65536, 0xFFFFFFFF):
            out['set'][str(status)] = run('set', status, 64)
        for length in SUBSCRIBE_LENGTHS:
            out['lengths'][str(length)] = {str(status): run('get', status, length) for status in (1, 7, 13)}
        ready.set(); close(handle)
    return out


def stream_attach_info_cases():
    """label -> (status, reply body): synthetic."""
    rng = random.Random(20261203); out = {'status13': (13, b''), 'status0': (0, b''), 'empty': (1, b'')}
    for n in (1, 2, 3, 4, 5, 6, 8, 9, 16, 64, 132, 136, 299, 1024):
        out['len_%d' % n] = (1, bytes([0x5A]) + rng.randbytes(n - 1))
    for value in (0, 1, 2, 0x7F, 0x80, 0xFF):
        out['byte0_%d' % value] = (1, bytes([value]) + bytes(range(1, 8)))
        out['byte4_%d' % value] = (1, bytes([1, 0, 0, 0, value, 0, 0, 0]))
    for seed in range(12):
        size = rng.randrange(1, 400)
        out['random_%d' % seed] = (1, rng.randbytes(size))
    for word in (0, 0x80, 0xFF, 131, 132, 133, 0x7FFF, 0x8000, 0xFFFF):
        out['word_%d' % word] = (1, struct.pack('!H', word) + bytes([0x11, 0x22, 0x33, 0x44, 0x55]))
    return out


def section_stream_attach_info(ctx):
    """GetDVRConfig(user, NET_DVR_GET_STREAM_ATTACHINFO_CFG 5042, channel, out 0xEE-filled, 132,
    &returned) against a loopback fake device answering each stream_attach_info_cases reply;
    recorded: result, error, returned size, the 140 output bytes (8 past the structure) and the
    request (command, family, header channel, tail) for channels 1, 2 and 13."""
    import fn_preview_alarm_sdk_capture as raw
    get = ctx.sdk.fn('NET_DVR_GetDVRConfig', [oracle.I32, oracle.U32, oracle.I32, C.c_void_p, oracle.U32, C.POINTER(oracle.U32)], oracle.I32)
    state = {}

    def answer(conn, packet, device):
        status, body = state['reply']
        conn.sendall(oracle.frame(1, status, body))
    out = {'cases': {}, 'requests': {}}
    with raw.Device({0x115096: answer}) as device, ctx.sdk.login(device) as uid:
        for label, reply in stream_attach_info_cases().items():
            state['reply'] = reply; buffer = ctx.buf(4096, fill=0xEE); returned = oracle.U32(0xAAAA)
            ok = get(uid, 5042, 1, ctx.addr(buffer), 132, C.byref(returned)); error = ctx.sdk.last_error()
            out['cases'][label] = {'ok': ok, 'error': None if ok else error, 'returned': returned.value, 'out_hex': buffer.raw[:140].hex()}
        state['reply'] = (1, bytes(range(1, 9)))
        for channel in (1, 2, 13):
            device.take()
            get(uid, 5042, channel, ctx.addr(ctx.buf(4096)), 132, C.byref(oracle.U32()))
            packets = [p for p in device.take() if struct.unpack_from('!I', p, 12)[0] == 0x115096]
            out['requests'][str(channel)] = [{'size': len(p), 'family': struct.unpack_from('!I', p, 4)[0], 'bytes30_32': p[30:32].hex(),
                                              'tail_hex': p[32:].hex()} for p in packets]
    return out


START_VIDEOAUDIO_SIZES = (44, 45, 47, 48, 51, 52, 55, 56, 57, 60, 64, 100, 128, 1024, 4096)
START_VIDEOAUDIO_REPLIES = ('ack', 's0', 's2', 's13', 's23', 'body8', 'close', 'none')


def start_video_audio_cases():
    """label -> (input structure, reply): synthetic. Sizes below 44 are not called (the SDK crashed)."""
    rng = random.Random(20261204); out = {}
    for size in START_VIDEOAUDIO_SIZES:
        out['size_%d' % size] = (rng.randbytes(size), 'ack')
    for seed in range(6):
        out['random_%d' % seed] = (rng.randbytes(rng.choice((44, 64, 100))), 'ack')
    out['dwsize_zero'] = (bytes(4) + rng.randbytes(60), 'ack')
    for reply in START_VIDEOAUDIO_REPLIES:
        out['reply_%s' % reply] = (rng.randbytes(64), reply)
    return out


def section_start_video_audio(ctx):
    """SetDVRConfig(user, NET_DVR_SET_START_VIDEOAUDIO 4411, channel 1, structure, size) against a
    loopback fake device answering 0x400002 as the case says: result, error and the request
    (size, family, header bytes 30:32, tail) per start_video_audio_cases input. (The raw-handler
    fake device of fn_preview_alarm_sdk_capture corrupted the SDK heap in this sequence; the
    plain oracle.FakeDevice does not.)"""
    replies = {'ack': ACK, 's0': STATUS['s0'], 's2': STATUS['s2'], 's13': STATUS['s13'], 's23': struct.pack('!4I', 16, 1, 23, 0),
               'body8': oracle.frame(1, 1, bytes(8)), 'close': None, 'none': []}
    put = ctx.sdk.fn('NET_DVR_SetDVRConfig', [oracle.I32, oracle.U32, oracle.I32, C.c_void_p, oracle.U32], oracle.I32)
    state = {}
    out = {}
    device = oracle.FakeDevice({0x400002: lambda packet, dev: replies[state['reply']]})
    with device, ctx.sdk.login(device) as uid:
        for label, (structure, reply) in start_video_audio_cases().items():
            state['reply'] = reply; device.take()
            ok = put(uid, 4411, 1, ctx.addr(ctx.buf(len(structure) + 64, data=structure)), len(structure)); error = ctx.sdk.last_error()
            packets = [p for p in device.take() if struct.unpack_from('!I', p, 12)[0] == 0x400002]
            out[label] = {'ok': ok, 'error': None if ok else error,
                          'requests': [{'size': len(p), 'family': struct.unpack_from('!I', p, 4)[0], 'bytes30_32': p[30:32].hex(),
                                        'tail_sha256': hashlib.sha256(p[32:]).hexdigest(), 'tail_head_hex': p[32:80].hex()} for p in packets]}
    return {'cases': out}


SECTIONS = {'prototypes': section_prototypes, 'transparent': section_transparent, 'voice': section_voice,
            'transparent_callback': section_transparent_callback, 'backup_progress': section_backup_progress,
            'locdisplay': section_locdisplay, 'response_callbacks': section_response_callbacks,
            'passive_requests': section_passive_requests, 'rtsp_data_plane': section_rtsp_data_plane,
            'client_render_windowless': section_client_render_windowless, 'handle_calls': section_handle_calls,
            'resolve_server': section_resolve_server, 't1_test': section_t1_test, 'pic_upload': section_pic_upload,
            'picture_file': section_picture_file, 'picture_model': section_picture_model, 'db_progress': section_db_progress,
            'vcalib_upgrade': section_vcalib_upgrade, 'link_addr': section_link_addr, 'record_label': section_record_label,
            'file_by_name_v50': section_file_by_name_v50, 'realplay_legacy': section_realplay_legacy,
            'legacy_entry_points': section_legacy_entry_points, 'message_callback_v30': section_message_callback_v30,
            'file_outputs': section_file_outputs, 'position_rule': section_position_rule,
            'position_rule_get': section_position_rule_get, 'smart_picture': section_smart_picture,
            'snap_picture': section_snap_picture, 'detect_image': section_detect_image,
            'sms_list': section_sms_list, 'face_pictures': section_face_pictures,
            'dial_param_set': section_dial_param_set, 'picture_v50': section_picture_v50,
            'addr_info': section_addr_info, 'background_pic': section_background_pic,
            'face_match_alarm': section_face_match_alarm,
            'verify_calibration': section_verify_calibration,
            'naked_data': section_naked_data,
            'register_server': section_register_server, 'es_callback': section_es_callback,
            'rtsp_special': section_rtsp_special, 'ps_mux': section_ps_mux,
            'close_upload_handle': section_close_upload_handle, 'download_state_info': section_download_state_info,
            'stop_upgrade_transfer': section_stop_upgrade_transfer, 'alarm_subscribe_status': section_alarm_subscribe_status,
            'stream_attach_info': section_stream_attach_info, 'start_video_audio': section_start_video_audio}


# ------------------------------------------------------------------ driver
# Sections after which NET_DVR_Cleanup corrupted the SDK heap (0xC0000374) on the bench; the
# section child ends with os._exit right after its result anyway.
NO_CLEANUP = frozenset(('start_video_audio',))


def one(args):
    try:
        sdk = oracle.Sdk.load(args.sdk_dir, recv_timeout_ms=1500, log_dir=getattr(args, 'sdk_log_dir', None))
        try:
            with oracle.FakeDevice() as device, sdk.login(device):
                pass
            result = {'section': SECTIONS[args.section](Ctx(sdk)), 'DLL_sha256': sdk.dll_sha256}
        finally:
            if args.section not in NO_CLEANUP:
                sdk.cleanup()
    except oracle.LoginUnavailable as error:
        result = {'login_unavailable': str(error)}
    sys.stdout.write('\nRESULT ' + json.dumps(result, default=str) + '\n'); sys.stdout.flush()
    os._exit(0)  # skip SDK teardown races after the result is out


def _child(args, section):
    command = [sys.executable, str(Path(__file__).resolve()), 'one', '--sdk-dir', args.sdk_dir, '--section', section]
    if getattr(args, 'sdk_log_dir', None):
        command += ['--sdk-log-dir', args.sdk_log_dir]
    try:
        done = subprocess.run(command, capture_output=True, text=True, timeout=1800)
    except subprocess.TimeoutExpired:
        return {'error': 'timeout'}
    marker = [line for line in done.stdout.splitlines() if line.startswith('RESULT ')]
    if not marker:
        return {'error': 'sdk_crashed', 'exit_code': done.returncode & 0xFFFFFFFF}
    return json.loads(marker[-1][7:])


def write_fixture(path, data):
    """Replace ``path`` only with complete data: temporary file in the same folder, then rename."""
    path = Path(path); temporary = path.with_name(path.name + '.partial')
    with open(temporary, 'w', encoding='utf-8', newline='\n') as handle:
        handle.write(json.dumps(data, indent=1, sort_keys=True) + '\n')
    os.replace(temporary, path)


def capture(args):
    only = [name for name in (args.only.split(',') if args.only else SECTIONS)]
    unknown = set(only) - set(SECTIONS)
    if unknown:
        raise SystemExit('Unknown sections: %s' % ', '.join(sorted(unknown)))
    path = Path(args.out)
    data = json.loads(path.read_text(encoding='utf-8')) if args.only and path.is_file() else {}
    sections = dict(data.get('sections', {})); dll = data.get('DLL_sha256')
    for name in only:
        result = _child(args, name)
        if 'login_unavailable' in result:
            print('NOT CAPTURED:', result['login_unavailable']); return 2
        if 'error' in result:
            print('Section %s failed (%s): fixture left unchanged.' % (name, result)); return 1
        sections[name] = result['section']; dll = result['DLL_sha256']
        print('captured', name, flush=True)
    write_fixture(path, {'reference_sdk': 'HCNetSDK V6.1.9.4', 'DLL_sha256': dll, 'loopback_peer_only': True, 'synthetic_only': True,
                         'no_camera_contacted': True, 'captured': time.strftime('%Y-%m-%d'),
                         'compare_limits': 'auth word and header bytes 24:30 (client MAC) are not recorded', 'sections': sections})
    print('Written', path.name)
    return 0


# ------------------------------------------------------------------ priority-1 coverage
P1_COVERAGE = ROOT / 'docs' / 'coverage' / 'fn_p1_rest.json'
P1_SRC = (' (tools/rest_functions_sdk_capture.py section %s, test_rest_functions_sdk_fixtures.json, compared in '
          'test_native_p1_rest.py, loopback bench, synthetic data, 2026-11-28)')
P1_ENTRIES = {
    'NET_DVR_InsertRecordLabel': ('record_label', 'camera_native_playback_rest.insert_record_label',
        'On a PlayBackByTime_V40 handle the SDK sends 0x111156 (GUID v4 token, Windows byte order, + RECORD_LABEL fields) and '
        '0x111154 (token + 20 zero bytes) back to back on the playback connection and returns TRUE at once whatever the device '
        'answers to either (ACK, status 0/2/13/23, bodies of 16..200 bytes, silence, a closed connection: 21 cases); it zeroes '
        'the first 64 bytes of NET_DVR_LABEL_IDENTIFY. Native: the same two tails for the same token (compared), nothing read '
        'back, TRUE and 64 zero bytes; behind _allow_write.',
        'Whether the device stored the label is not visible to the SDK (no reply is read); how replies arriving later on the '
        'media connection are handled by the native playback reader was not measured.'),
    'NET_DVR_GetFileByName_V50': ('file_by_name_v50', 'camera_native_playback_rest.get_file_by_name_v50',
        'Input shape found black-box: pointers to the device file name (offset 0) and the local file (offset 8); either NULL '
        '-> 17; a nonzero byte 16 -> 7 with nothing sent; bytes 17.. ignored (0x01 / 0xFF fills, same request). The SDK then '
        'sends the OPEN 0x30101 of GetFileByName byte for byte (names of 1, 13, 32 and 33 bytes; a 100-byte name cut to 99), the '
        'busy reply gives 5 for both forms, and a whole download (PLAYSTART, GetDownloadPos 0 -> 100, StopGetFile) wrote the '
        'same file (header + media, same SHA-256) as GetFileByName. Native: get_file_by_name with the V50 checks.',
        'Names over 32 bytes are refused natively like GetFileByName (catalog limit); the form selected by byte 16 is not '
        'measured; a NULL structure crashed the SDK.'),
}


LEGACY_TEXT = ('NET_DVR_CLIENTINFO {lChannel, lLinkMode, hPlayWnd NULL, sMultiCastIP NULL}: with transport 0 (TCP) the SDK '
               'sends OPEN 0x30000 with the tail channel BE32, stream type BE32 (1 when bit 31 of lLinkMode is set, 0 otherwise), '
               '00 00 00 01, 0 BE32 - byte for byte the native open_tail(legacy_link(channel, mode)) for channels 1, 2, 3, 64 and '
               'both stream bits; the stream then follows the SDK-compared RealPlay_V40 path. Transports 1 / 3 (UDP / RTP: 0x30001), '
               '2 (multicast: 0x30002 + 0x110000) and 4 (RTSP: 0x20c04) are refused natively before sending.')
P1_ENTRIES.update({
    'NET_DVR_RealPlay': ('realplay_legacy', 'camera_native_preview.real_play_v30', 'NET_DVR_RealPlay(user, CLIENTINFO): ' + LEGACY_TEXT,
                         'Only TCP is offered natively for the legacy entry points (the SDK returned a handle at once for the other '
                         'transports too; RealPlay_V40 UDP is in camera_native_preview_ext).'),
    'NET_DVR_RealPlay_V30': ('realplay_legacy', 'camera_native_preview.real_play_v30',
                             'NET_DVR_RealPlay_V30(user, CLIENTINFO, callback, user, blocked=1): ' + LEGACY_TEXT +
                             ' In blocked mode the other transports failed with 9 / 6 / 7 on the bench ACK.',
                             'Only TCP is offered natively; the callback and user arguments follow the native RealPlay callback.'),
})
P1_ENTRIES.update({
    'NET_DVR_SetRealDataCallBackEx': ('legacy_entry_points', 'camera_native_preview.RealPlay.set_data_callback',
        'Called next to the SDK-compared SetRealDataCallBack on the same TCP preview stream (IMKH + 8 PS packs): TRUE, the '
        'same 9 calls with data type 2, the same bytes (SHA-256 equal) and the user DWORD 0x55 passed back - the native '
        'set_data_callback compared for SetRealDataCallBack serves both.', ''),
    'NET_DVR_SetPlayDataCallBack': ('legacy_entry_points', 'camera_native_playback_session.Transfer(on_data=...)',
        'Called next to the SDK-compared SetPlayDataCallBack_V40 on the same playback-by-time stream: TRUE, the same 4 calls '
        '(type 1 header, then type 2 data), the same bytes (SHA-256 equal); the legacy form passes the user DWORD (0x55) where '
        'V40 passes the user pointer.', 'The native on_data callback has no user argument (Python closures carry it).'),
    'NET_DVR_PlayBackControl': ('legacy_entry_points', 'camera_native_playback_session.Transfer.control',
        'PlayBackControl(handle, code, DWORD in, DWORD* out) next to the SDK-compared PlayBackControl_V40 on the same playback '
        'stream for PLAYSTART, PLAYPAUSE, PLAYRESTART, PLAYSETPOS 50, PLAYFAST, PLAYSLOW, PLAYNORMAL, PLAYGETPOS: the same '
        'results, the same output DWORD (0 for start, 50 for the position) and the same wire requests (0x30103, 0x30107, '
        '0x30108 with a zero BE32 tail; none for the others).', ''),
})
P1_ENTRIES['NET_DVR_SetDVRMessageCallBack_V30'] = (
    'message_callback_v30', 'camera_native_alarm.MessageCallbacks.set_v30',
    'SetDVRMessageCallBack_V30 (void callback) set instead of the SDK-compared V31 on the alarm bench (SetupAlarmChan_V41, '
    'the same synthetic pushes: V1 / V30 / alarm-host frames, three V40 types, a heartbeat): TRUE; for each push the same '
    'command (0x1100, 0x4000, 0x1105, 0x4007), the same length, the same buffer bytes and the same user pointer as V31, the '
    'alarmer differing only in the login id (byte 8) and the device port (LE16 at 102) of each run, the V40 buffer only in '
    'its pAlarmData pointer (152..159); no call for the heartbeat - the native V31 slot serves V30 (void return).', '')
P1_ENTRIES.update({
    'NET_DVR_PlayBackSaveData': ('file_outputs', 'camera_native_playback_session.Transfer.save',
        'On a PlayBackByTime handle, PlayBackSaveData before PLAYSTART then StopPlayBackSave: the SDK file is the system header '
        'followed by the whole media as sent (6184 bytes); the native Transfer.save on the same header + media writes the same '
        'file (SHA-256 equal). Saving after the stream had passed gave the 40-byte header only (header first, as native); an '
        'unknown handle -> 12.', ''),
    'NET_DVR_StopPlayBackSave': ('file_outputs', 'camera_native_playback_session.Transfer.stop_save',
        'After PlayBackSaveData: TRUE and the file closed and kept (the saved file compared through PlayBackSaveData); a second '
        'stop and a stop without any save -> FALSE with error 12, as the native stop_save (SaveNotActive, sdk_error 12).', ''),
    'NET_DVR_CaptureJPEGPicture': ('file_outputs', 'camera_native_preview.capture_jpeg_file',
        'CaptureJPEGPicture(user, channel, JPEGPARA 0xFF/0, file): the same 0x30009 request as the native capture (compared); '
        'for a JPEG reply the SDK file and the native file are byte-identical; status 0 / 2 / 13 / closed -> 9 / 2 / 23 / 9 for '
        'both with no file written (an existing file left alone by the SDK); missing folder -> 34.',
        'Deliberate native protections: the SDK writes any body verbatim (a non-JPEG text, an empty ACK -> empty file) and '
        'overwrites an existing file, where the native side requires a decodable JPEG and a new file. Status 13 -> 23 for '
        'both (also for CaptureJPEGPicture_NEW, with or without a body).'),
})
P1_ENTRIES['NET_DVR_SetESCallBack'] = (
    'es_callback', 'camera_native_preview_ext.EsDelivery',
    'Set on a RealPlaySpecial handle (2026-12-01, loopback RTSP fake under tools/loopback_netguard.py: DESCRIBE with an SDP '
    'a=Media_header IMKH of system format 2 / H.264, SETUP interleaved=0-1, PLAY, then one MPEG-PS pack per $-interleaved RTP '
    'packet): TRUE, and the callback (handle, type, buffer, size, user 0x1234) received exactly what EsDelivery returns for '
    'the same packs in 22 streams, 316 callbacks with the same type, size and SHA-256: 8 random streams of 20 packs (video '
    'with 1..4 PES, SEI / SPS / PPS / AUD prefixes, slice types 0..12 and 30 on NAL 1 / 5, system header / PSM before, '
    'between or after the PES, stuffing 0..3, PTS present or not; audio packs) and fixed streams for each rule: type 0 '
    'with the 40-byte IMKH on registration; packs before registration dropped; pack i delivered when pack i+1 arrives, the '
    'last held (also after TEARDOWN / stop); a video pack as one callback holding, for every start-code unit, the payloads '
    'of the PES at or after it (1 PES twice, with a PSM three times, 5 PES measured); type 1 for slice_type 2/7, 3 for 0/5, '
    '2 otherwise or without a slice (NAL types 0..31); an audio pack twice as type 0x0A, from byte 252 when its PES has no '
    'PTS (nothing at 252 bytes or less).',
    'Native scope is the measured shapes only: complete packs (a pack split over two RTP packets made the SDK deliver '
    'nothing; refused natively), PES headers 80 00 00 / 80 80 05, the measured system header and PSM bytes, 4-byte start '
    'codes, single-PES audio packs; anything else raises EsShapeError and the session delivers nothing more. The RTSP '
    'session itself is RealPlaySpecialSession (sdk_compared too). On RealPlay_V40 TCP / UDP preview handles the SDK returned TRUE but '
    'never called it (FALSE / 12 on playback and unknown handles; section handle_calls and test_stream_sdk_fixtures.json).')
P1_ENTRIES['NET_DVR_RealPlaySpecial'] = (
    'rtsp_special', 'camera_native_preview_ext.real_play_special',
    'Native RTSP session SDK-compared on the loopback RTSP fake (2026-12-01, tools/loopback_netguard.py), 20 cases: link 0 and '
    '4, no auth, Basic, Digest with and without qop / opaque, credentials in the URL, explicit and default port, trailing '
    'slash, absolute control, two tracks, Session with and without timeout, heartbeats, a closed 0x20c04 reply, DESCRIBE '
    '404, refused Basic / Digest, SETUP / PLAY 454, no server: RealPlaySpecialSession sends the same DESCRIBE, SETUP, PLAY, '
    'HEARTBEAT (every 5 s) and TEARDOWN texts byte for byte (Digest responses included), ends with the same SDK error (401, '
    '404, 427, 436, 7) and feeds SetESCallBack the same callbacks; the 0x20c04 query goes out with the measured tail, its '
    'reply ignored as by the SDK. The data callback (section ps_mux, 16 streams of which 6 random with SPS, I / P / B '
    'frames, NAL pieces of 5120 bytes, audio, PSM / system headers, PTS not multiple of 90) receives from PsMux the same '
    'blocks as from the SDK, same type, size and SHA-256: IMKH 0301, pack header with SCR = PTS in ms and frame counter, '
    'the SDK PSM on I frames (wall-clock time, SPS picture size, IMKH audio fields), one PES per NAL with the measured '
    'stuffing flags.',
    'The PSM time is the local wall clock of the PC in whole seconds at the first I frame (the comparison injects the '
    "SDK's own value). Unmeasured shapes raise EsShapeError / PsMuxShapeError and stop the delivery: slice types 3/4/8/9 "
    'or above 9, frames without a slice, a PSM after a PES before the start, packs over 18100 bytes (a 20000-byte NAL '
    'stopped the SDK delivery), RTP channels other than 0, other SDP / IMKH / SPS forms.')
P1_LIMITS = {
    'NET_DVR_SaveRealData': 'Not comparable on the bench: SaveRealData returned FALSE (error 0) on TCP preview handles with and without a '
                            'hidden play window, before and after the IMKH header, leaving an empty file; an existing file was truncated '
                            'to 0 bytes and the call failed with 34 (section file_outputs). There is no SDK file to compare the native raw '
                            'save with (it needs the SDK renderer).',
    'NET_DVR_SaveRealData_V30': 'As SaveRealData: FALSE (error 0) and an empty file for trans types 0..3 with a hidden window (section file_outputs).',
    'NET_DVR_StopSaveRealData': 'After the failed SaveRealData the SDK stop returned FALSE / 12 (also twice): no SDK save to stop (section file_outputs).',
    'NET_DVR_ClientAudioStart': 'Local microphone capture with no network packet: nothing on the wire or in a file to compare; its only consumer '
                                '(AddDVR/DelDVR broadcast) belongs to the nvr_storage family.',
    'NET_DVR_ClientAudioStart_V30': 'The SDK callback buffers (13..576 bytes, ~200/s) are not plain PCM and their format was not identified; the native '
                                    'callback delivers PCM, so the payloads cannot be compared.',
    'NET_DVR_ClientAudioStop': 'Only the return codes exist (TRUE after a start, 12 before) and they are reproduced; no wire or file output to compare.',
    'NET_DVR_EncodeG722Frame': 'Needs the external G.722.1 (Siren 7) codec, not installed: bit-exactness against the SDK capture cannot be run here.',
    'NET_DVR_InitG722Decoder': 'As EncodeG722Frame: the external G.722.1 codec is not installed.',
    'NET_DVR_InitG722Encoder': 'As EncodeG722Frame: the external G.722.1 codec is not installed.',
    'NET_DVR_ReleaseG722Decoder': 'As EncodeG722Frame: the external G.722.1 codec is not installed.',
    'NET_DVR_ReleaseG722Encoder': 'As EncodeG722Frame: the external G.722.1 codec is not installed.',
    'NET_DVR_InitG711Decoder': 'Returns only a NULL handle: no data to compare (the G.711 decode itself carries the comparison).',
    'NET_DVR_InitG711Encoder': 'Returns only a NULL handle and the 640-byte frame size: no data to compare beyond that (encode carries it).',
    'NET_DVR_ReleaseG711Decoder': 'Releases the NULL handle: no output to compare.',
    'NET_DVR_ReleaseG711Encoder': 'Releases the NULL handle: no output to compare.',
    'NET_DVR_InitG726Decoder': 'Returns the module pointer only: no data to compare (the G.726 decode carries the comparison).',
    'NET_DVR_InitG726Encoder': 'Returns the module pointer only: no data to compare (the G.726 encode carries the comparison).',
    'NET_DVR_ReleaseG726Decoder': 'No output to compare (native objects need no release).',
    'NET_DVR_ReleaseG726Encoder': 'No output to compare (native objects need no release).',
    'NET_DVR_GetNPQStat': 'The SDK returns FALSE with error 0 and sends nothing on every bench preview handle (NPQ transport not opened): '
                          'only that FALSE exists to compare; the statistics structure is never written.',
    'NET_DVR_SetNPQNotifyParam': 'As GetNPQStat: FALSE, error 0, nothing sent on the bench handles.',
    'NET_DVR_PlaybackGetNPQStat': 'On a playback handle 0 with error 0 and the structure untouched: no statistics to compare.',
    'NET_DVR_PlaybackSetNPQNotifyParam': 'On a playback handle 0/17 for any structure: no accepted form to compare.',
    'NET_DVR_GetPlayBackPos': 'No device request (PLAYGETPOS sent nothing); the SDK value comes from its own player (50 right after '
                              'PLAYSETPOS 50 in section legacy_entry_points), the native value from the received bytes: not comparable.',
    'NET_DVR_PlayBackCaptureFile': 'Needs the SDK renderer: error 12 without a play window, nothing sent; no SDK file to compare.',
    'NET_DVR_SetAlarmSetupResponseCallBack': 'The SDK returned TRUE for any argument and never called it; prototype not found publicly: nothing to compare.',
    'NET_DVR_SetESRealPlayCallBack': 'The SDK accepted it but never delivered an ES packet on the bench (stream bench, with and without a window), so '
                                     'the native PS demux has no SDK output to compare with.',
    'NET_DVR_SetPlayBackESCallBack': 'TRUE and nothing sent; no ES packet was delivered by the SDK on the bench: nothing to compare.',
    'NET_DVR_SetPlayBackSecretKey': 'Without a play window the SDK returned 0 with error 0 for every key form; the key only feeds its renderer: '
                                    'nothing on the wire to compare.',
    'NET_DVR_SetRealPlaySecretKey': 'As SetPlayBackSecretKey on preview handles: renderer-only, nothing on the wire.',
    'NET_DVR_SetStandardDataCallBack': 'FALSE/12 on bench handles without a window and never called (also on RTSP handles): no standard data to compare.',
    'NET_DVR_SetStandardDataCallBackEx': 'As SetStandardDataCallBack.',
    'NET_DVR_SetPlaybackResponseCallBack': 'TRUE for any arguments, nothing sent, never called: nothing to compare.',
    'NET_DVR_SetPreviewResponseCallBack': 'TRUE for any argument, nothing sent, never called: nothing to compare.',
    'NET_DVR_SetVoiceResponseCallBack': 'TRUE for any arguments, never called after a VoiceRequest: nothing to compare.',
    'NET_DVR_SetVoiceComClientVolume': 'On MR_V30 callback handles FALSE / 0 and nothing sent (reproduced); with SDK-played audio it acts on the PC '
                                       'sound card, which the native side does not drive.',
    'NET_DVR_StartListen': 'Start/stop result codes compared; the device push form in listen mode was not found (the SDK reset the '
                           'connection for the arming-frame and control-header forms), so delivered alarms cannot be compared.',
    'NET_DVR_StopListen': 'As StartListen: result codes compared, push form not found.',
    'NET_DVR_StopListen_V30': 'As StartListen: result codes compared, push form not found.',
    'NET_DVR_StartVoiceCom': 'Start requests and the send stream compared; the legacy receive form is unexplained (the legacy callback got '
                             'block[4:164]), so received audio cannot be compared.',
    'NET_DVR_StartVoiceCom_MR': 'Start and G.711 send stream compared; receive not implemented (legacy block[4:164] unexplained).',
}
STREAM_BENCH = (' (test_stream_sdk_fixtures.json, tools/stream_sdk_capture.py, and test_rest_functions_sdk_fixtures.json sections '
                'handle_calls / rtsp_data_plane, loopback bench, 2026-11-27/28)')
P1_OPEN = {}


def p1_coverage(args):
    sections = json.loads(Path(args.fixtures).read_text(encoding='utf-8'))['sections']
    out = []
    for name, (section, module, evidence, blocker) in sorted(P1_ENTRIES.items()):
        if section not in sections:
            raise SystemExit('Section %s missing from the fixture.' % section)
        out.append({'name': name, 'kind': 'function', 'status': 'sdk_compared', 'module': module,
                    'evidence': evidence + P1_SRC % section, 'blocker': blocker})
    inventory = {item['name']: item for item in json.loads((ROOT / 'docs' / 'sdk-api-inventory.json').read_text(encoding='utf-8'))['functions']}
    for name, limit in sorted(P1_LIMITS.items()):
        item = inventory[name]
        if item.get('coverage') != 'implemented':  # only the implemented-but-not-compared entries get a limit
            continue
        out.append({'name': name, 'kind': 'function', 'status': item['status'], 'module': item.get('module', ''),
                    'evidence': item.get('evidence', ''), 'blocker': 'Not SDK-compared: ' + limit})
    for name, (module, evidence, blocker) in sorted(P1_OPEN.items()):
        out.append({'name': name, 'kind': 'function', 'status': 'not_done', 'module': module, 'evidence': evidence, 'blocker': blocker})
    P1_COVERAGE.write_text(json.dumps(out, indent=1) + chr(10), encoding='utf-8', newline=chr(10))
    print('Written', P1_COVERAGE.name, len(out))
    return 0

def build_parser():
    """Loopback-only parser: no relay / real-camera login option exists."""
    parser = argparse.ArgumentParser(description=__doc__.split('\n')[0])
    sub = parser.add_subparsers(dest='mode', required=True)
    run = sub.add_parser('capture')
    run.add_argument('--sdk-dir', required=True, help='SDK copy outside the repository')
    run.add_argument('--sdk-log-dir', help='optional SDK log folder outside the repository (passed to the SDK)')
    run.add_argument('--out', default=str(FIXTURE))
    run.add_argument('--only', help='comma-separated sections to re-run into the existing fixture')
    run = sub.add_parser('coverage'); run.add_argument('--fixtures', default=str(FIXTURE))
    run = sub.add_parser('one')
    run.add_argument('--sdk-dir', required=True); run.add_argument('--sdk-log-dir'); run.add_argument('--section', required=True, choices=sorted(SECTIONS))
    return parser


def main(argv=None):
    args = build_parser().parse_args(argv)
    return {'capture': capture, 'one': one, 'coverage': p1_coverage}[args.mode](args)


if __name__ == '__main__':
    raise SystemExit(main())
