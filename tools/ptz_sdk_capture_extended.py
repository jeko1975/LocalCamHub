# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Second PTZ capture: preview-handle variants, undocumented structures, STD call shapes.

NOT part of the runtime package and never imported by it. The original HCNetSDK talks
only to the loopback fake device of tools/sdk_oracle.py (127.0.0.1, ephemeral port,
synthetic login); every input is synthetic; motion commands reach only that fake.
Black-box only: the SDK is called through its exported functions, nothing else.

    python tools/ptz_sdk_capture_extended.py capture  --sdk-dir <folder with HCNetSDK.dll>
    python tools/ptz_sdk_capture_extended.py generate     # writes camera_native_ptz_layouts.py

``capture`` runs every item in its own child process (an SDK crash costs one item) and
writes test_ptz_sdk_extended_fixtures.json:

* ``handles``: NET_DVR_RealPlay_V40 on the fake (OPEN 0x30000 answered, synthetic bytes
  streamed), then every handle-based PTZ function; each request is recorded with the
  socket it used ('stream' = the preview socket, 'new' = a new connection); _EX calls
  are repeated with no reply, a status-0 reply and a closed stream; then the handle is
  stopped and used again.
* ``layouts``: for each GET identifier the accepted output-buffer size, the request
  (channel 1 and 2), the accepted reply shape and the byte/bit map from reply bytes to
  the structure the SDK returns, learned on random bodies and checked on fresh random
  bodies, all-0xFF and all-zero bodies; for each SET the map from structure bytes to
  the request tail, checked the same way. GetDeviceConfig/SetDeviceConfig identifiers
  include their condition structure in the map.
* ``std``: the request NET_DVR_GetSTDConfig/SetSTDConfig sends (an ISAPI request over
  0x117000/0x117001), channel 1 and 2.

Recorded per request: command word, size, family word, header bytes 30:32 and tail.
Never recorded: the auth word and bytes 24:30 (client MAC), nor login material.
``generate`` writes the verified maps into camera_native_ptz_layouts.py.
"""
from __future__ import annotations
import argparse
import ctypes as C
import json
from pathlib import Path
import random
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
import capture_io as cio  # noqa: E402

OUT = ROOT / 'tests' / 'fixtures' / 'test_ptz_sdk_extended_fixtures.json'
LAYOUT_MODULE = ROOT / 'localcamhub_app/cameras/hikvision/camera_native_ptz_layouts.py'
I32, U32, U16, U8 = oracle.I32, oracle.U32, oracle.U16, oracle.U8
P = C.c_void_p
OTHER = frozenset((oracle.LOGIN, oracle.LOGOUT))
OPEN_TCP, HEARTBEAT = 0x30000, 0x30006
ACK = struct.pack('!4I', 16, 1, 1, 0)
PS_PACK = b'\0\0\1\xba' + bytes((0x44, 0, 4, 0, 4, 1, 0, 0, 3, 0xF8))


def fields(packet):
    size, family, _, command = struct.unpack_from('!4I', packet)
    return {'command': command, 'size': size, 'family': family, 'channel_30': struct.unpack_from('!H', packet, 30)[0],
            'tail_hex': packet[32:].hex()}


# ------------------------------------------------------------------ preview handles

class PREVIEWINFO(C.Structure):
    """NET_DVR_PREVIEWINFO as documented publicly (x64 default alignment)."""
    _fields_ = [('lChannel', C.c_int32), ('dwStreamType', C.c_uint32), ('dwLinkMode', C.c_uint32), ('hPlayWnd', C.c_void_p),
                ('bBlocked', C.c_uint32), ('bPassbackRecord', C.c_uint32), ('byPreviewMode', C.c_uint8),
                ('byStreamID', C.c_uint8 * 32), ('byProtoType', C.c_uint8), ('byRes1', C.c_uint8),
                ('byVideoCodingType', C.c_uint8), ('dwDisplayBufNum', C.c_uint32), ('byNPQMode', C.c_uint8),
                ('byRecvMetaData', C.c_uint8), ('byDataType', C.c_uint8), ('byRes', C.c_uint8 * 213)]


REALDATA = C.CFUNCTYPE(None, C.c_int32, C.c_uint32, C.POINTER(C.c_uint8), C.c_uint32, C.c_void_p)


class StreamDevice(oracle.FakeDevice):
    """Fake device that answers OPEN, streams synthetic bytes and keeps reading the
    stream socket; requests are tagged 'stream' (preview socket) or 'new'."""
    def __init__(self, *, stream_reply=ACK, **options):
        super().__init__(**options); self.stream_reply = stream_reply; self.tagged = []; self.streams = []

    def _serve(self, conn):
        state = {'login_step': 0, 'stream': False}; conn.settimeout(15)
        try:
            while True:
                head = oracle.exact(conn, 16)
                if head is None:
                    return
                size = struct.unpack_from('!I', head)[0]
                if not 16 <= size <= 1024 ** 2:
                    return
                packet = head + (oracle.exact(conn, size - 16) or b'')
                command = struct.unpack_from('!I', packet, 12)[0]
                with self.lock:
                    self.requests.append((time.monotonic(), command, packet))
                    if command not in OTHER:
                        self.tagged.append(('stream' if state['stream'] else 'new', packet))
                if command == oracle.LOGIN:
                    conn.sendall(self.login.reply(state['login_step'], packet)); state['login_step'] += 1; continue
                if command == OPEN_TCP:
                    conn.sendall(ACK); state['stream'] = True; self.streams.append(conn)
                    threading.Thread(target=self._pump, args=(conn,), daemon=True).start(); continue
                if command == HEARTBEAT:
                    continue
                reply = (self.stream_reply if state['stream'] else ACK)
                if reply is None:
                    return
                if reply:
                    conn.sendall(reply)
        except OSError:
            return
        finally:
            try:
                conn.close()
            except OSError:
                pass

    @staticmethod
    def _pump(conn):
        try:
            for _ in range(600):
                time.sleep(.05); conn.sendall(PS_PACK)
        except OSError:
            pass

    def take_tagged(self):
        with self.lock:
            found = list(self.tagged); self.tagged.clear()
        return [dict(fields(p), socket=tag) for tag, p in found if struct.unpack_from('!I', p, 12)[0] not in (OPEN_TCP, HEARTBEAT)]


HANDLE_CALLS = (
    ('NET_DVR_PTZControl', [U32, U32], [23, 0]), ('NET_DVR_PTZControl', [U32, U32], [23, 1]),
    ('NET_DVR_PTZControl_EX', [U32, U32], [23, 0]), ('NET_DVR_PTZControl_EX', [U32, U32], [23, 1]),
    ('NET_DVR_PTZControlWithSpeed', [U32, U32, U32], [21, 0, 7]), ('NET_DVR_PTZControlWithSpeed', [U32, U32, U32], [21, 1, 7]),
    ('NET_DVR_PTZControlWithSpeed_EX', [U32, U32, U32], [21, 0, 7]), ('NET_DVR_PTZControlWithSpeed_EX', [U32, U32, U32], [21, 1, 7]),
    ('NET_DVR_PTZPreset', [U32, U32], [39, 2]), ('NET_DVR_PTZPreset_EX', [U32, U32], [39, 2]),
    ('NET_DVR_PTZPreset', [U32, U32], [8, 300]), ('NET_DVR_PTZPreset_EX', [U32, U32], [8, 300]),
    ('NET_DVR_PTZCruise', [U32, U8, U8, U16], [30, 1, 2, 3]), ('NET_DVR_PTZCruise_EX', [U32, U8, U8, U16], [30, 1, 2, 3]),
    ('NET_DVR_PTZCruise', [U32, U8, U8, U16], [37, 1, 0, 0]), ('NET_DVR_PTZCruise_EX', [U32, U8, U8, U16], [37, 1, 0, 0]),
    ('NET_DVR_PTZCruise', [U32, U8, U8, U16], [38, 1, 0, 0]), ('NET_DVR_PTZCruise_EX', [U32, U8, U8, U16], [38, 1, 0, 0]),
    ('NET_DVR_PTZTrack', [U32], [36]), ('NET_DVR_PTZTrack_EX', [U32], [36]),
    ('NET_DVR_PTZTrack', [U32], [44]), ('NET_DVR_PTZTrack_EX', [U32], [44]),
    ('NET_DVR_TransPTZ', [C.c_char_p, U32], ['e7eee7', 3]), ('NET_DVR_TransPTZ_EX', [C.c_char_p, U32], ['e7eee7', 3]),
    ('NET_DVR_GetPTZCtrl', [], []),
    ('NET_DVR_PTZSelZoomIn', [P], ['frame']),
)
FRAME = struct.pack('<5i', 10, 20, 100, 120, 0)


def _handle_args(args):
    out = []
    for value in args:
        if value == 'frame':
            out.append(C.create_string_buffer(FRAME, len(FRAME)))
        elif isinstance(value, str):
            out.append(bytes.fromhex(value))
        else:
            out.append(value)
    return out


def capture_handles(args):
    sdk = oracle.Sdk.load(args.sdk_dir, recv_timeout_ms=1500, log_dir=getattr(args, 'sdk_log_dir', None))
    real_play = sdk.fn('NET_DVR_RealPlay_V40', [I32, C.POINTER(PREVIEWINFO), REALDATA, P], I32)
    stop = sdk.fn('NET_DVR_StopRealPlay', [I32], I32)
    rows = []

    def info(channel, stream):
        item = PREVIEWINFO(); item.lChannel = channel; item.dwStreamType = stream; item.bBlocked = 1
        return item
    seen = []

    @REALDATA
    def collect(handle, kind, buffer, size, user):
        seen.append(C.string_at(buffer, size))
    try:
        for channel, stream in ((1, 0), (2, 1)):
            with StreamDevice() as device, sdk.login(device) as uid:
                handle = real_play(uid, C.byref(info(channel, stream)), REALDATA(0), None)
                if handle < 0:
                    rows.append({'preview_channel': channel, 'stream_type': stream, 'realplay_error': sdk.last_error()}); continue
                time.sleep(.3); device.take_tagged()
                for name, types, values in HANDLE_CALLS:
                    function = sdk.fn(name, [I32] + types, I32)
                    ok = function(handle, *_handle_args(values)); error = 0 if ok else sdk.last_error()
                    time.sleep(.15)
                    rows.append({'preview_channel': channel, 'stream_type': stream, 'api': name, 'args': values, 'ok': int(ok),
                                 'error': error, 'requests': device.take_tagged()})
                stop(handle); time.sleep(.3)
                for name, types, values in HANDLE_CALLS[:4] + HANDLE_CALLS[-2:]:
                    function = sdk.fn(name, [I32] + types, I32)
                    ok = function(handle, *_handle_args(values)); error = 0 if ok else sdk.last_error()
                    time.sleep(.05)
                    rows.append({'preview_channel': channel, 'stream_type': stream, 'api': name, 'args': values, 'after_stop': True,
                                 'ok': int(ok), 'error': error, 'requests': device.take_tagged()})
        # _EX replies on the stream socket: none, status 0, closed socket.
        for label, reply in (('no_reply', b''), ('status0', struct.pack('!4I', 16, 1, 0, 0)), ('close', None)):
            with StreamDevice(stream_reply=reply) as device, sdk.login(device) as uid:
                seen.clear()
                handle = real_play(uid, C.byref(info(1, 0)), collect, None)
                time.sleep(.3); device.take_tagged()
                function = sdk.fn('NET_DVR_PTZControl_EX', [I32, U32, U32], I32)
                started = time.monotonic(); ok = function(handle, 23, 1); spent = time.monotonic() - started
                error = 0 if ok else sdk.last_error(); time.sleep(.4)
                data = b''.join(seen)
                rows.append({'api': 'NET_DVR_PTZControl_EX', 'args': [23, 1], 'stream_reply': label, 'ok': int(ok), 'error': error,
                             'returned_within_s': round(spent, 2) if spent < .05 else 'slow',
                             'reply_in_stream_callback': bool(reply) and reply in data, 'requests': device.take_tagged()})
                stop(handle)
    finally:
        sdk.cleanup()
    return rows


# ------------------------------------------------------------------ layouts

def body_header(form, size):
    return {'dword': struct.pack('!I', size), 'word': struct.pack('!HH', size, 0), 'none': b''}[form]


# GET items: (sdk_id, call, out_size, reply)
#   call 'dvr': GetDVRConfig(channel); 'device': GetDeviceConfig(count 1, condition)
#   reply ('dvr', form, size) or ('item', struct_wire_size): BE32 size + body + BE32 status
GETS = {
    'NET_DVR_GET_DECODERCFG': (110, 'dvr', 400, ('dvr', 'dword', 64)),
    'NET_DVR_GET_DECODERCFG_V30': (1042, 'dvr', 784, ('dvr', 'dword', 112)),
    'NET_DVR_GET_DECODERCFG_V40': (6328, 'dvr', 1040, ('dvr', 'dword', 112)),
    'NET_DVR_GET_PTZ_CTRL_INFO': (1715, 'dvr', 72, ('dvr', 'dword', 72)),
    'NET_DVR_GET_PRESET_NUM': (3226, 'dvr', 20, ('dvr', 'dword', 20)),
    'NET_DVR_GET_PTZCRUISE_NUM': (3227, 'dvr', 20, ('dvr', 'dword', 20)),
    'NET_DVR_GET_PTZ_POINT': (3245, 'dvr', 8, ('dvr', 'none', 4)),
    'NET_DVR_GET_PTZOSDCFG': (3272, 'dvr', 132, ('dvr', 'dword', 132)),
    'NET_DVR_GET_POWEROFFMEMCFG': (3274, 'dvr', 132, ('dvr', 'dword', 132)),
    'NET_DVR_GET_PTZLOCKCFG': (3287, 'dvr', 128, ('dvr', 'dword', 128)),
    'NET_DVR_GET_AUDIO_LIMIT_ALARM_CFG': (11009, 'dvr', 136, ('dvr', 'word', 56)),
    'NET_DVR_GET_PTZ_STATUS': (1716, ('device', 4), 80, ('item', 80)),
    'NET_DVR_GET_PRESETCFG': (3224, ('device', 20), 48, ('item', 44)),
    'NET_DVR_GET_PTZCRUISECFG': (3225, ('device', 20), 1576, ('item', 1448)),
    'NET_DVR_GET_LIMITCFG': (3276, ('device', 72), 128, ('item', 128)),
}
# SET items: (sdk_id, call, abi_size); 'device' SETs carry (condition size).
SETS = {
    'NET_DVR_SET_DECODERCFG': (111, 'dvr', 400), 'NET_DVR_SET_DECODERCFG_V30': (1043, 'dvr', 784),
    'NET_DVR_SET_DECODERCFG_V40': (6329, 'dvr', 1040), 'NET_DVR_SET_PTZ_CTRL_INFO': (1714, 'dvr', 72),
    'NET_DVR_SET_PTZ_POINT': (3246, 'dvr', 8), 'NET_DVR_SET_PTZOSDCFG': (3273, 'dvr', 132),
    'NET_DVR_SET_POWEROFFMEMCFG': (3275, 'dvr', 132), 'NET_DVR_SET_PTZLOCKCFG': (3288, 'dvr', 128),
    'NET_DVR_SET_AUDIO_LIMIT_ALARM_CFG': (11010, 'dvr', 136), 'NET_DVR_SET_LIMITCFG': (3277, ('device', 72), 128),
}
FLOAT_ITEMS = {'NET_DVR_GET_PTZ_POINT', 'NET_DVR_SET_PTZ_POINT'}
SAMPLES = 40  # bit maps: a wrong bit survives 40 random bodies with probability 2**-40


def condition(size, channel, rest=b''):
    """Condition structure: dwSize (when larger than 4) and the channel, as the SDK accepted."""
    if size == 4:
        return struct.pack('<I', channel)
    return (struct.pack('<II', size, channel) + rest).ljust(size, b'\0')[:size]


class LayoutBench:
    def __init__(self, sdk, device, uid):
        self.sdk, self.device, self.uid = sdk, device, uid
        self.get = sdk.fn('NET_DVR_GetDVRConfig', [I32, U32, I32, P, U32, C.POINTER(U32)], I32)
        self.put = sdk.fn('NET_DVR_SetDVRConfig', [I32, U32, I32, P, U32], I32)
        self.gdc = sdk.fn('NET_DVR_GetDeviceConfig', [I32, U32, U32, P, U32, P, P, U32], I32)
        self.sdc = sdk.fn('NET_DVR_SetDeviceConfig', [I32, U32, U32, P, U32, P, P, U32], I32)

    def requests(self):
        time.sleep(.01)
        return [p for p in self.device.take() if struct.unpack_from('!I', p, 12)[0] not in OTHER]

    def read(self, spec, channel, reply=None, wire=None, fill=0xEE, cond=None):
        sdk_id, call, out_size, _ = spec
        self.device.handlers.clear()
        if reply is not None:
            self.device.handlers[wire] = lambda packet, device, body=reply: oracle.frame(1, 1, body)
        out = C.create_string_buffer(bytes((fill,)) * out_size, out_size); self.device.take()
        if call == 'dvr':
            ok = self.get(self.uid, sdk_id, channel, out, out_size, C.byref(U32()))
        else:
            raw = cond if cond is not None else condition(call[1], channel)
            ok = self.gdc(self.uid, sdk_id, 1, C.create_string_buffer(raw, len(raw)), len(raw), C.create_string_buffer(64), out, out_size)
        error = 0 if ok else self.sdk.last_error()
        return bool(ok), error, out.raw if ok else None, self.requests()

    def write(self, spec, channel, abi, cond=None):
        sdk_id, call, size = spec
        self.device.handlers.clear(); self.device.take()
        buffer = C.create_string_buffer(abi, len(abi))
        if call == 'dvr':
            ok = self.put(self.uid, sdk_id, channel, buffer, len(abi))
        else:
            raw = cond if cond is not None else condition(call[1], channel)
            ok = self.sdc(self.uid, sdk_id, 1, C.create_string_buffer(raw, len(raw)), len(raw), C.create_string_buffer(64), buffer, len(abi))
        return bool(ok), 0 if ok else self.sdk.last_error(), self.requests()


def reply_body(reply, payload):
    """Fake reply body around ``payload`` (the structure bytes after any size header)."""
    if reply[0] == 'dvr':
        _, form, size = reply
        head = body_header(form, size)
        return head + payload[:size - len(head)]
    size = reply[1]
    return struct.pack('!I', size) + payload[:size - 4] + struct.pack('!I', 1)


def payload_size(reply):
    if reply[0] == 'dvr':
        return reply[2] - len(body_header(reply[1], reply[2]))
    return reply[1] - 4


def _bits_run(cells):
    """Compress cells into segments (start, length, kind, origin, step)."""
    segments = []
    for i, cell in enumerate(cells):
        kind = cell[0]
        if kind == 'skip':
            continue
        if kind == 'f1000':
            if segments and segments[-1][2] == 'f1000' and segments[-1][0] + 4 * segments[-1][1] == i and \
                    cell[1] == segments[-1][3] + 2 * segments[-1][1]:
                segments[-1][1] += 1
            else:
                segments.append([i, 1, 'f1000', cell[1], 1])
            continue
        if segments:
            start, length, last, origin, step = segments[-1]
            if start + length == i:
                if kind == last == 'c' and cell[1] == origin:
                    segments[-1][1] += 1; continue
                if kind == last == 'w' and (length == 1 and cell[1] in (origin + 1, origin - 1) or length > 1 and cell[1] == origin + step * length):
                    if length == 1:
                        segments[-1][4] = cell[1] - origin
                    segments[-1][1] += 1; continue
                if kind == last == 'bits' and cell[1] == origin + length:
                    segments[-1][1] += 1; continue
                if kind == last == 'pack' and cell[1] == origin + 8 * length:
                    segments[-1][1] += 1; continue
        segments.append([i, 1, kind, cell[1], 1])
    return [tuple(s) for s in segments]


def learn_get(inputs, outputs):
    """Output byte <- constant, copy of input byte k, or bit (k*8+b) of the input."""
    cells = []; size = len(outputs[0])
    for i in range(size):
        column = [o[i] for o in outputs]
        if len(set(column)) == 1:
            cells.append(('c', column[0])); continue
        k = next((k for k in range(len(inputs[0])) if all(x[k] == v for x, v in zip(inputs, column))), None)
        if k is not None:
            cells.append(('w', k)); continue
        bit = next((k * 8 + b for k in range(len(inputs[0])) for b in range(8)
                    if all((x[k] >> b) & 1 == v for x, v in zip(inputs, column))), None)
        cells.append(('bits', bit) if bit is not None else ('x', 0))
    # float32 = BE16 / 1000 (seen in PTZ_POINT and PRESETCFG): four unexplained bytes.
    for i in range(0, size - 3):
        if any(cells[i + j][0] not in ('x', 'c') for j in range(4)) or cells[i][0] != 'x':
            continue
        k = next((k for k in range(len(inputs[0]) - 1)
                  if all(o[i:i + 4] == struct.pack('<f', struct.unpack_from('!H', x, k)[0] / 1000) for x, o in zip(inputs, outputs))), None)
        if k is not None:
            cells[i] = ('f1000', k); cells[i + 1:i + 4] = [('skip', 0)] * 3
    return _bits_run(cells)


def learn_set(inputs, outputs):
    """Output byte <- constant, copy, or OR of (input[o + b] << b) & 0xFF for b in 0..7."""
    cells = []; size = len(outputs[0])
    for i in range(size):
        column = [o[i] for o in outputs]
        if len(set(column)) == 1:
            cells.append(('c', column[0])); continue
        k = next((k for k in range(len(inputs[0])) if all(x[k] == v for x, v in zip(inputs, column))), None)
        if k is not None:
            cells.append(('w', k)); continue
        origin = next((o for o in range(len(inputs[0]) - 7)
                       if all(_pack_byte(x, o) == v for x, v in zip(inputs, column))), None)
        cells.append(('pack', origin) if origin is not None else ('x', 0))
    return _bits_run(cells)


def _pack_byte(data, origin):
    value = 0
    for bit in range(8):
        value |= (data[origin + bit] << bit) & 0xFF
    return value


def apply(segments, source, size):
    """Same rule as camera_native_ptz_layouts.apply (kept here so the tool has no runtime import)."""
    out = bytearray(size)
    for start, length, kind, origin, step in segments:
        if kind == 'c':
            out[start:start + length] = bytes((origin,)) * length
        elif kind == 'w':
            out[start:start + length] = bytes(source[origin + step * k] for k in range(length))
        elif kind == 'bits':
            for k in range(length):
                index = origin + k
                out[start + k] = (source[index // 8] >> (index % 8)) & 1
        elif kind == 'pack':
            for k in range(length):
                out[start + k] = _pack_byte(source, origin + 8 * k)
        elif kind == 'f1000':
            for k in range(length):
                value = struct.unpack_from('!H', source, origin + 2 * k)[0]
                struct.pack_into('<f', out, start + 4 * k, value / 1000)
        elif kind == 'i1000':
            for k in range(length):
                struct.pack_into('!H', out, start + 2 * k, thousandths(struct.unpack_from('<f', source, origin + 4 * k)[0]))
        else:
            raise ValueError(kind)
    return bytes(out)


def thousandths(value):
    """SET_PTZ_POINT conversion as measured (single precision): rounded below 6.5536, truncated above."""
    import numpy as np
    single = np.float32(value)
    tenth = int(single * np.float32(10000))
    if tenth <= 0xFFFF:
        return ((tenth + 5) // 10) & 0xFFFF
    return int(single * np.float32(1000)) & 0xFFFF


def request_form(first, second):
    """Where the SDK puts the channel, from fields of requests made for channel 1 and 2."""
    a, b = bytes.fromhex(first['tail_hex']), bytes.fromhex(second['tail_hex'])
    header = (first['channel_30'], second['channel_30']) == (1, 2)
    if header and first['family'] == second['family'] == 0x63000002 or first['channel_30'] == second['channel_30'] == 0:
        return {'command': first['command'], 'family': first['family'], 'ch30': header, 'tail_ch1_hex': a.hex(), 'tail_ch2_hex': b.hex()}
    return None


def survey_get(bench, name):
    spec = GETS[name]; reply = spec[3]
    row = {'name': name, 'sdk': spec[0], 'call': spec[1], 'abi_size': spec[2], 'reply': list(reply)}
    sizes = []
    for out_size in range(0, spec[2] + 9):
        probe = (spec[0], spec[1], out_size, reply)
        ok, error, _, sent = bench.read(probe, 1)
        sizes.append(out_size) if sent else None
    row['out_sizes_sending'] = [min(sizes), max(sizes)] if sizes else []
    _, error1, _, sent1 = bench.read(spec, 1); _, _, _, sent2 = bench.read(spec, 2)
    row['ack_only_error'] = error1
    if len(sent1) != 1 or len(sent2) != 1:
        row['result'] = 'no_single_request'; return row
    row['request'] = request_form(fields(sent1[0]), fields(sent2[0]))
    if row['request'] is None:
        row['result'] = 'request_form_unclear'; return row
    wire = row['request']['command']; size = payload_size(reply); rng = random.Random('ptz-get:%s' % name)
    if name in FLOAT_ITEMS:
        # Every wire value is too many connections for one bench run (TIME_WAIT); exploration
        # covered all 65536 values once, the fixture keeps edges plus 4000 random values.
        values = [0, 1, 999, 1000, 6553, 6554, 32767, 32768, 65534, 65535] + [rng.randrange(65536) for _ in range(4000)]
        bodies = [struct.pack('!HH', values[k], values[k + 1]) for k in range(0, len(values) - 1, 2)]
        segments = [(0, 2, 'f1000', 0, 1)]
    else:
        bodies = [rng.randbytes(size) for _ in range(SAMPLES)]
        outputs = []
        for body in bodies:
            ok, error, abi, _ = bench.read(spec, 1, reply_body(reply, body), wire)
            if not ok:
                row['result'] = 'pattern_rejected'; row['error'] = error; return row
            outputs.append(abi)
        segments = learn_get(bodies, outputs)
        if any(s[2] == 'x' for s in segments):
            row.update(result='view_unmapped', view=segments); return row
        # Bytes the SDK leaves as the caller had them (detected with a second fill byte).
        ok, _, other, _ = bench.read(spec, 1, reply_body(reply, bodies[0]), wire, fill=0x11)
        if other != outputs[0]:
            row.update(result='view_depends_on_caller_bytes', view=segments); return row
        bodies = [rng.randbytes(size) for _ in range(4)] + [b'\xff' * size, bytes(size)]
    checks = []; mismatches = 0
    for body in bodies:
        ok, error, abi, _ = bench.read(spec, 1, reply_body(reply, body), wire)
        equal = ok and abi == apply(segments, body, spec[2])
        mismatches += not equal
        if len(checks) < 6:
            checks.append({'payload_hex': body.hex(), 'sdk_ok': ok, 'sdk_abi_hex': abi.hex() if ok else None, 'native_equal': equal})
    row.update(view=segments, checks=checks, checked=len(bodies), mismatches=mismatches)
    if spec[1] != 'dvr':
        # Condition bytes -> request tail (dwSize kept; channel and the rest random).
        csize = spec[1][1]; conds = []; tails = []
        for _ in range(SAMPLES):
            cond = condition(csize, rng.randrange(1, 65), rng.randbytes(max(0, csize - 8)))
            ok, error, _, sent = bench.read(spec, 1, cond=cond)
            if len(sent) != 1:
                row['result'] = 'condition_rejected'; return row
            conds.append(cond); tails.append(sent[0][32:])
        row['condition_map'] = learn_set(conds, tails)
        row['condition_checks'] = []
        for channel in (1, 2, 64):
            cond = condition(csize, channel); _, _, _, sent = bench.read(spec, channel, cond=cond)
            row['condition_checks'].append({'condition_hex': cond.hex(), 'request': fields(sent[0]),
                                            'native_equal': sent[0][32:] == apply(row['condition_map'], cond, len(sent[0]) - 32)})
        if any(not c['native_equal'] for c in row['condition_checks']) or any(s[2] == 'x' for s in row['condition_map']):
            row['result'] = 'condition_mismatch'; return row
    row['result'] = 'verified' if mismatches == 0 else 'view_mismatch'
    return row


def survey_set(bench, name):
    spec = SETS[name]; sdk_id, call, size = spec
    row = {'name': name, 'sdk': sdk_id, 'call': call, 'abi_size': size}
    keep = struct.pack('<I', size); rng = random.Random('ptz-set:%s' % name)
    first = keep + bytes(size - 4)
    sent = {}
    for channel in (1, 2):
        ok, error, packets = bench.write(spec, channel, first)
        sent[channel] = (ok, error, [fields(p) for p in packets])
    if len(sent[1][2]) != 1 or len(sent[2][2]) != 1:
        row.update(result='no_single_request', first={str(k): v for k, v in sent.items()}); return row
    row['request'] = request_form(sent[1][2][0], sent[2][2][0])
    if row['request'] is None:
        row['result'] = 'request_form_unclear'; return row
    a, b = bytes.fromhex(row['request']['tail_ch1_hex']), bytes.fromhex(row['request']['tail_ch2_hex'])
    prefix = 4 if call == 'dvr' and a[:4] == b'\0\0\0\1' and b[:4] == b'\0\0\0\2' else 0
    row['channel_prefix'] = bool(prefix)

    def run(abi, cond=None):
        ok, error, packets = bench.write(spec, 1, abi, cond)
        return packets[0][32 + prefix:] if ok and len(packets) == 1 else None
    csize = call[1] if call != 'dvr' else 0
    if name in FLOAT_ITEMS:
        import numpy as np
        values = [np.float32(k / 1000) for k in range(0, 65536, 13)] + [np.float32(k / 1000) for k in range(6540, 6570)] + \
            [np.float32(rng.uniform(0, 65.535)) for _ in range(3000)] + [np.float32(rng.uniform(0, 7)) for _ in range(1000)]
        inputs = [struct.pack('<ff', values[k], values[k + 1]) for k in range(0, len(values) - 1, 2)]
        segments = [(0, 2, 'i1000', 0, 1)]
    else:
        def sample(pool):
            data = bytearray(rng.choice(pool) for _ in range(size)); data[:4] = keep
            return bytes(data)
        pools = [range(256), (0, 1, 2, 3, 0x80, 0xFF), (0, 1)]
        inputs = [sample(pools[k % 3]) for k in range(SAMPLES * 2)]
        conds = [condition(csize, rng.randrange(1, 65), rng.randbytes(max(0, csize - 8))) if csize else b'' for _ in inputs]
        outputs = [run(x, c or None) for x, c in zip(inputs, conds)]
        if any(o is None for o in outputs):
            row['result'] = 'pattern_rejected'; return row
        segments = learn_set([c + x for c, x in zip(conds, inputs)], outputs)
        if any(s[2] == 'x' for s in segments):
            row.update(result='serialize_unmapped', serialize=segments); return row
        inputs = [sample(pools[k % 3]) for k in range(6)] + [keep + b'\xff' * (size - 4), keep + bytes(size - 4)]
    out_size = len(run(inputs[0], condition(csize, 1) if csize else None))
    checks = []; mismatches = 0
    for data in inputs:
        cond = condition(csize, 1) if csize else b''
        actual = run(data, cond or None)
        equal = actual is not None and actual == apply(segments, cond + data, out_size)
        mismatches += not equal
        if len(checks) < 8:
            checks.append({'abi_hex': data.hex(), 'condition_hex': cond.hex(), 'sdk_tail_hex': actual.hex() if actual is not None else None,
                           'native_equal': equal})
    row.update(serialize=segments, body_size=out_size, checks=checks, checked=len(inputs), mismatches=mismatches,
               result='verified' if mismatches == 0 else 'serialize_mismatch')
    return row


# ------------------------------------------------------------------ STD config

class STD_CONFIG(C.Structure):
    """NET_DVR_STD_CONFIG as documented publicly (x64 default alignment)."""
    _fields_ = [('lpCondBuffer', P), ('dwCondSize', U32), ('lpInBuffer', P), ('dwInSize', U32), ('lpOutBuffer', P), ('dwOutSize', U32),
                ('lpStatusBuffer', P), ('dwStatusSize', U32), ('lpXmlBuffer', P), ('dwXmlSize', U32), ('byDataType', U8),
                ('byRes', U8 * 23)]


STD_ITEMS = {  # name: (sdk_id, in_size or None for GET)
    'NET_DVR_GET_PTZ_CAPABILITIES': (3619, None), 'NET_DVR_GET_POSITION': (3698, None), 'NET_DVR_SET_POSITION': (3699, 132),
    'NET_DVR_GET_PTZTRACKSTATUS': (6649, None), 'NET_DVR_GET_PTZABSOLUTEEX_CAPABILITIES': (6695, None),
    'NET_DVR_GET_PTZABSOLUTEEX': (6696, None), 'NET_DVR_SET_PTZABSOLUTEEX': (6697, 160),
    'NET_DVR_GET_CRUISE_CAPABILITIES': (6698, None), 'NET_DVR_GET_CRUISE_INFO': (6699, None),
    'NET_DVR_GET_PTZ_NOTIFICATION': (8201, None), 'NET_DVR_SET_PTZ_NOTIFICATION': (8202, 13392),
}


def capture_std(sdk, device, uid):
    get = sdk.fn('NET_DVR_GetSTDConfig', [I32, U32, C.POINTER(STD_CONFIG)], I32)
    put = sdk.fn('NET_DVR_SetSTDConfig', [I32, U32, C.POINTER(STD_CONFIG)], I32)
    rows = []
    for name, (sdk_id, in_size) in STD_ITEMS.items():
        for channel in (1, 2):
            cond = C.create_string_buffer(struct.pack('<I', channel), 4); status = C.create_string_buffer(4096)
            out = C.create_string_buffer(65536); data = C.create_string_buffer(max(in_size or 0, 4))
            struct.pack_into('<I', data, 0, in_size or 0)
            item = STD_CONFIG(); item.lpCondBuffer = C.cast(cond, P); item.dwCondSize = 4
            item.lpStatusBuffer = C.cast(status, P); item.dwStatusSize = 4096
            device.handlers.clear(); device.take()
            if in_size:
                item.lpInBuffer = C.cast(data, P); item.dwInSize = in_size; ok = put(uid, sdk_id, C.byref(item))
            else:
                item.lpOutBuffer = C.cast(out, P); item.dwOutSize = 65536; ok = get(uid, sdk_id, C.byref(item))
            error = 0 if ok else sdk.last_error(); time.sleep(.01)
            rows.append({'name': name, 'sdk': sdk_id, 'channel': channel, 'in_size': in_size, 'ok': int(ok), 'error': error,
                         'requests': [fields(p) for p in device.take() if struct.unpack_from('!I', p, 12)[0] not in OTHER]})
    return rows


# ------------------------------------------------------------------ driver

def one(args):
    result = {}
    try:
        if args.item == 'handles':
            result = {'handles': capture_handles(args)}
        else:
            with oracle.bench(args) as (sdk, device, uid):
                sdk.fn('NET_DVR_SetRecvTimeOut', [U32], I32)(800)
                if args.item == 'std':
                    result = {'std': capture_std(sdk, device, uid)}
                else:
                    bench = LayoutBench(sdk, device, uid)
                    result = {'row': survey_get(bench, args.item) if args.item in GETS else survey_set(bench, args.item)}
                result['DLL_sha256'] = sdk.dll_sha256
    except oracle.LoginUnavailable as error:
        result = {'login_unavailable': str(error)}
    sys.stdout.write('\nRESULT ' + json.dumps(result) + '\n')
    return 0


def _child(args, item):
    command = [sys.executable, str(Path(__file__).resolve()), 'one', '--sdk-dir', args.sdk_dir, '--item', item]
    if getattr(args, 'sdk_log_dir', None):
        command += ['--sdk-log-dir', args.sdk_log_dir]  # honoured by every child, not only accepted
    try:
        done = subprocess.run(command, capture_output=True, text=True, timeout=1800)
    except subprocess.TimeoutExpired:
        return {'row': {'name': item, 'result': 'sdk_timeout'}}
    marker = [line for line in done.stdout.splitlines() if line.startswith('RESULT ')]
    if not marker:
        return {'row': {'name': item, 'result': 'sdk_crashed', 'exit_code': done.returncode}}
    return json.loads(marker[-1][7:])


def capture(args):
    probe = _child(args, 'std')
    if 'login_unavailable' in probe:
        return cio.login_failed(probe['login_unavailable'])
    if args.only:
        # Re-run a subset and keep every other row of the existing fixture unchanged.
        data = json.loads(Path(args.out).read_text(encoding='utf-8'))
    else:
        data = {'reference_sdk': 'HCNetSDK V6.1.9.4', 'DLL_sha256': probe.get('DLL_sha256'), 'login_mode': 'synthetic',
                'loopback_peer_only': True, 'synthetic_only': True, 'date': time.strftime('%Y-%m-%d'),
                'compared_fields': 'tail, size, command word, family word, header bytes 30:32 (not bytes 24:30 nor the auth word)',
                'std': probe.get('std', []), 'gets': {}, 'sets': {}}
        print('std', len(data['std']), 'rows', flush=True)
        handles = _child(args, 'handles')
        if 'login_unavailable' in handles:
            return cio.login_failed(handles['login_unavailable'])
        data['handles'] = handles.get('handles', [])
        print('handles', len(data['handles']), 'rows', flush=True)
    for name in list(GETS) + list(SETS):
        if args.only and name not in args.only.split(','):
            continue
        result = _child(args, name)
        if 'login_unavailable' in result:
            return cio.login_failed(result['login_unavailable'])
        row = result.get('row') or {'name': name, 'result': 'no_result'}
        (data['gets'] if name in GETS else data['sets'])[name] = row
        print('%-40s %s' % (name, row.get('result')), flush=True)
    cio.write_json_atomic(args.out, data, indent=1)
    print('Written', args.out)
    return 0


def generate(args):
    data = json.loads(Path(args.fixtures).read_text(encoding='utf-8'))
    gets = {name: {'sdk': row['sdk'], 'call': row['call'], 'abi_size': row['abi_size'], 'reply': tuple(row['reply']),
                   'request': {k: row['request'][k] for k in ('command', 'family', 'ch30')},
                   'tail': _tail_kind(row), 'tail_size': len(bytes.fromhex(row['request']['tail_ch1_hex'])),
                   'view': [tuple(s) for s in row['view']],
                   'condition_map': [tuple(s) for s in row.get('condition_map', [])]}
            for name, row in data['gets'].items() if row.get('result') == 'verified'}
    sets = {name: {'sdk': row['sdk'], 'call': row['call'], 'abi_size': row['abi_size'],
                   'request': {k: row['request'][k] for k in ('command', 'family', 'ch30')}, 'channel_prefix': row['channel_prefix'],
                   'body_size': row['body_size'], 'serialize': [tuple(s) for s in row['serialize']]}
            for name, row in data['sets'].items() if row.get('result') == 'verified'}
    for name, spec in sets.items():
        get = gets.get(name.replace('_SET_', '_GET_', 1))
        if spec['call'] != 'dvr' and get and get['reply'][0] == 'item':
            # The structure is the end of the SET body (after the count and condition):
            # where a camera that stores it would return it in the GET item.
            spec['struct_offset'] = spec['body_size'] - get['reply'][1]
    lines = ['# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception',
             '"""GENERATED by tools/ptz_sdk_capture_extended.py generate. Do not edit by hand.', '',
             'Byte maps measured black-box from the original HCNetSDK V6.1.9.4 on a loopback fake',
             'peer with synthetic data only (test_ptz_sdk_extended_fixtures.json). Segments are',
             '(start, length, kind, origin, step); see camera_native_ptz_measured.apply.', '"""', '']
    for label, table in (('GETS', gets), ('SETS', sets)):
        lines.append('%s = {' % label)
        for name in sorted(table):
            lines.append('    %r: %r,' % (name, table[name]))
        lines.extend(['}', ''])
    cio.write_text_atomic(LAYOUT_MODULE, '\n'.join(lines))
    print('Written', LAYOUT_MODULE.name, '- %d GET and %d SET layouts' % (len(gets), len(sets)))
    return 0


def _tail_kind(row):
    """GET request tail: 'channel' (BE32 channel), 'none', or 'condition' (device calls)."""
    if row['call'] != 'dvr':
        return 'condition'
    a = bytes.fromhex(row['request']['tail_ch1_hex']); b = bytes.fromhex(row['request']['tail_ch2_hex'])
    if a == struct.pack('!I', 1) and b == struct.pack('!I', 2):
        return 'channel'
    if a == b == b'':
        return 'none'
    raise SystemExit('unexpected GET tail for %s' % row['name'])


def build_parser():
    parser = argparse.ArgumentParser(description=__doc__.split('\n')[0])
    sub = parser.add_subparsers(dest='mode', required=True)
    run = sub.add_parser('capture'); oracle.add_bench_arguments(run); run.add_argument('--out', default=str(OUT))
    run.add_argument('--only', help='comma-separated layout names to capture')
    run = sub.add_parser('one'); oracle.add_bench_arguments(run); run.add_argument('--item', required=True)
    run = sub.add_parser('generate'); run.add_argument('--fixtures', default=str(OUT))
    return parser


def main(argv=None):
    args = build_parser().parse_args(argv)
    if getattr(args, 'relay_ini', None) or getattr(args, 'relay_camera', None):
        raise SystemExit('Relay mode is not offered by this capture: no camera is ever contacted.')
    return {'capture': capture, 'one': one, 'generate': generate}[args.mode](args)


if __name__ == '__main__':
    raise SystemExit(main())
