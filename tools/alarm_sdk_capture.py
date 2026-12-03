# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Owner-run capture of the original SDK alarm family against a loopback fake device.

NOT part of the runtime package and never imported by it. The SDK only logs in to
127.0.0.1:<ephemeral port> served by this script (sdk_oracle.SyntheticLogin); no camera
is contacted and every input is synthetic. It records:

* the arming request of NET_DVR_SetupAlarmChan_V30/_V41/_V50 and the SDK error for each
  arming reply status; that NET_DVR_CloseAlarmChan_V30 sends nothing;
* the SDK callback arguments (lCommand, NET_DVR_ALARMER bytes, pAlarmInfo bytes, and the
  pAlarmData bytes of COMM_ALARM_V40) for synthetic pushes on the arming connection;
* which callbacks receive an alarm (V31 global and V50 indexes) and the V50 index range;
* NET_DVR_GetAlarmOut/_V30 and NET_DVR_SetAlarmOut requests and reply decoding;
* GET/SET conversions of NET_DVR_GET/SET_ALARMINCFG_V30, ALARMOUTCFG_V30, EXCEPTIONCFG_V30
  and RS232CFG_V30 (the RS232 part is used by tools/serial_sdk_capture.py tests);
* the local lifecycle of NET_DVR_StartListen_V30/StopListen_V30 (no session).

    python tools/alarm_sdk_capture.py --sdk-dir <folder with HCNetSDK.dll> [--with-idle]

It writes test_alarm_sdk_fixtures.json in tests/fixtures/; test_native_alarm_sdk_contract
then compares the native module with it. Exit code 2 and "not captured" when the SDK
refuses the bench login. Relay mode is deliberately not offered here.
"""
from __future__ import annotations
import argparse
import ctypes as C
import json
from pathlib import Path
import queue
import random
import socket
import struct
import sys
import threading
import time

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'tools'))
sys.path.insert(0, str(ROOT))
import sdk_oracle as oracle  # noqa: E402
import capture_io as cio  # noqa: E402

FIXTURE = ROOT / 'tests' / 'fixtures' / 'test_alarm_sdk_fixtures.json'
ARM = 0x111020
CONFIG = {  # SDK GET id: (wire GET word, ABI size, SET id, channel in tail)
    1024: (0x110050, 1020, 1025, True), 1026: (0x1100a0, 280, 1027, True),
    1034: (0x110120, 3204, 1035, False), 1036: (0x110060, 492, 1037, False)}
WIRE_SIZE = {1024: 876, 1026: 280, 1034: 644, 1036: 240}


class ALARMER(C.Structure):
    _fields_ = [('valid', C.c_ubyte * 8), ('lUserID', C.c_int32), ('sSerialNumber', C.c_char * 48), ('dwDeviceVersion', C.c_uint32),
                ('sDeviceName', C.c_char * 32), ('byMacAddr', C.c_ubyte * 6), ('wLinkPort', C.c_uint16), ('sDeviceIP', C.c_char * 128),
                ('sSocketIP', C.c_char * 128), ('byIpProtocol', C.c_ubyte), ('byRes2', C.c_ubyte * 11)]


MSG_V31 = C.WINFUNCTYPE(C.c_int32, C.c_int32, C.POINTER(ALARMER), C.c_void_p, C.c_uint32, C.c_void_p)
MSG = C.WINFUNCTYPE(None, C.c_int32, C.POINTER(ALARMER), C.c_void_p, C.c_uint32, C.c_void_p)


class Device:
    """Loopback fake device that hands the arming connection to the script."""
    def __init__(self, handlers=None):
        self.login = oracle.SyntheticLogin(); self.handlers = dict(handlers or {}); self.lock = threading.Lock()
        self.requests = []; self.armed = queue.Queue(); self.arm_reply = oracle.ACK; self.connections = []
        self.listener = socket.socket(); self.listener.bind((oracle.LOOPBACK, 0)); self.listener.listen(16)
        self.port = self.listener.getsockname()[1]
        threading.Thread(target=self._accept, daemon=True).start()

    def close(self):
        self.listener.close()
        for conn in self.connections:
            try:
                conn.close()
            except OSError:
                pass

    def _accept(self):
        while True:
            try:
                conn, address = self.listener.accept()
            except OSError:
                return
            if address[0] != oracle.LOOPBACK:
                conn.close(); continue
            self.connections.append(conn)
            threading.Thread(target=self._serve, args=(conn,), daemon=True).start()

    def _serve(self, conn):
        step = 0
        try:
            while True:
                head = oracle.exact(conn, 16)
                if head is None:
                    return
                size = struct.unpack_from('!I', head)[0]
                if not 16 <= size <= 1 << 20:
                    return
                packet = head + (oracle.exact(conn, size - 16) or b'')
                command = struct.unpack_from('!I', packet, 12)[0]
                with self.lock:
                    self.requests.append((time.monotonic(), command, packet, id(conn)))
                if command == oracle.LOGIN:
                    conn.sendall(self.login.reply(step, packet)); step += 1; continue
                if command == ARM:
                    reply = self.arm_reply
                    self.armed.put(conn)
                    if reply == 'close':
                        return
                    if reply == 'silent':
                        time.sleep(6); return
                    conn.sendall(reply); continue
                handler = self.handlers.get(command)
                reply = handler(packet) if handler else oracle.ACK
                if reply is None:
                    return
                conn.sendall(reply)
        except OSError:
            return

    def take(self):
        with self.lock:
            found, self.requests = self.requests, []
        return found


def fields(packet):
    f = oracle.request_fields(packet)
    return {'command': f['command'], 'size': f['size'], 'channel_be16': f['channel_be16'], 'tail': f['tail'].hex()}


class Bench:
    def __init__(self, sdk_dir):
        self.sdk = oracle.Sdk.load(sdk_dir)
        self.events = []; self.lock = threading.Lock()
        self.callbacks = {}
        self.v31 = MSG_V31(lambda *a: self._record('v31', *a) or 1)
        self.sdk.fn('NET_DVR_SetDVRMessageCallBack_V31', [MSG_V31, C.c_void_p], oracle.I32)(self.v31, None)

    def _record(self, origin, command, alarmer, info, length, user):
        a = alarmer.contents
        raw = C.string_at(info, length) if info and length else b''
        extra = b''
        if command & 0xffffffff == 0x4007 and length >= 160:
            pointer = struct.unpack_from('<Q', raw, 152)[0]
            extra_len = getattr(self, 'expect_extra', 0)
            if pointer and extra_len:
                extra = C.string_at(pointer, extra_len)
        with self.lock:
            self.events.append({'origin': origin, 'command': command & 0xffffffff, 'alarmer': bytes(C.string_at(C.addressof(a), C.sizeof(ALARMER))).hex(),
                                'length': length, 'buffer': raw.hex(), 'alarm_data': extra.hex(), 'user': user})

    def login(self, device):
        from localcamhub_app.cameras import sd_recordings_sdk as reference
        login = reference.Login(); login.address = oracle.LOOPBACK.encode('ascii'); login.port = device.port
        login.username = b'synthetic'; login.password = b'synthetic-only'
        info = C.create_string_buffer(1024)
        uid = self.sdk.fn('NET_DVR_Login_V40', [C.POINTER(reference.Login), C.c_void_p], oracle.I32)(C.byref(login), info)
        if uid < 0:
            raise oracle.LoginUnavailable('Bench login refused by the original SDK (error %d).' % self.sdk.last_error())
        return uid

    def take_events(self, wait=.3, count=1):
        deadline = time.monotonic() + wait
        while time.monotonic() < deadline:
            with self.lock:
                if len(self.events) >= count:
                    break
            time.sleep(.005)
        time.sleep(.02)
        with self.lock:
            found, self.events = self.events, []
        return found


def setup_param(size, level=1, info=0, v40=0, dev=0, vqd=0, face=0, support=0, broken=0, task=0, deploy=0, url=0, custom=0):
    raw = bytearray(size); struct.pack_into('<I8BHB3xBB', raw, 0, size, level, info, v40, dev, vqd, face, support, broken, task, deploy, url, custom)
    return bytes(raw)


def capture_arming(bench, device, uid, with_idle):
    sdk = bench.sdk; out = {'requests': {}, 'reply_status': {}, 'close_requests': {}}
    v30 = sdk.fn('NET_DVR_SetupAlarmChan_V30', [oracle.I32], oracle.I32)
    v41 = sdk.fn('NET_DVR_SetupAlarmChan_V41', [oracle.I32, C.c_void_p], oracle.I32)
    v50 = sdk.fn('NET_DVR_SetupAlarmChan_V50', [oracle.I32, C.c_void_p, C.c_char_p, oracle.U32], oracle.I32)
    close = sdk.fn('NET_DVR_CloseAlarmChan_V30', [oracle.I32], oracle.I32)
    v1 = sdk.fn('NET_DVR_SetupAlarmChan', [oracle.I32], oracle.I32)
    close_v1 = sdk.fn('NET_DVR_CloseAlarmChan', [oracle.I32], oracle.I32)
    xml = b'<SubscribeEvent version="2.0" xmlns="http://www.isapi.org/ver20/XMLSchema"><eventMode>all</eventMode></SubscribeEvent>'
    calls = {
        'V1': lambda: v1(uid),
        'V30': lambda: v30(uid),
        'V41_null': lambda: v41(uid, None),
        'V41_default': lambda: v41(uid, C.create_string_buffer(setup_param(20), 20)),
        'V41_all_fields': lambda: v41(uid, C.create_string_buffer(setup_param(20, 2, 1, 1, 1, 1, 1, 3, 63, 0x1234, 1, 7, 1), 20)),
        'V50_no_subscription': lambda: v50(uid, C.create_string_buffer(setup_param(148, v40=1), 148), None, 0),
        'V50_subscription': lambda: v50(uid, C.create_string_buffer(setup_param(148, v40=1), 148), xml, len(xml)),
    }
    for name, call in calls.items():
        device.take(); handle = call(); error = sdk.last_error(); time.sleep(.2)
        out['requests'][name] = {'handle_ok': handle >= 0, 'error': error, 'packets': [fields(p) for _, n, p, _ in device.take()]}
        while not device.armed.empty():
            device.armed.get_nowait()
        ok = (close_v1 if name == 'V1' else close)(handle); time.sleep(.2)
        out['close_requests'][name] = {'ok': ok, 'error': sdk.last_error(), 'packets': [fields(p) for _, n, p, _ in device.take()]}
    for label, reply in (('1', oracle.ACK), ('0', struct.pack('!4I', 16, 1, 0, 0)), ('2', struct.pack('!4I', 16, 1, 2, 0)),
                         ('13', struct.pack('!4I', 16, 1, 13, 0)), ('1_family0', struct.pack('!4I', 16, 0, 1, 0)),
                         ('1_size24', struct.pack('!4I', 24, 1, 1, 0) + bytes(8)), ('closed', 'close'), ('silent', 'silent')):
        device.arm_reply = reply; handle = v41(uid, None); error = sdk.last_error()
        out['reply_status'][label] = {'handle_ok': handle >= 0, 'error': error}
        if handle >= 0:
            close(handle)
        while not device.armed.empty():
            device.armed.get_nowait()
    device.arm_reply = oracle.ACK; device.take()
    if with_idle:
        while not device.armed.empty():
            device.armed.get_nowait()
        handle = v41(uid, None); conn = device.armed.get(timeout=5); start = time.monotonic(); seen = []
        while time.monotonic() - start < 45:
            time.sleep(1)
            seen += [(round(t - start, 1), n, cid == id(conn)) for t, n, _, cid in device.take()]
        rearm = [t for t, n, same in seen if n == ARM and not same]
        out['idle'] = {'silence_seconds': 45, 'rearm_after_seconds': rearm[:1]}
        close(handle)
    return out


def push_cases():
    """Synthetic pushes: (name, wire type, payload, V40 alarm data length)."""
    rng = random.Random(20261127); cases = []
    def rnd(n):
        return bytes(rng.randrange(256) for _ in range(n))
    t = struct.pack('!H6B', 2026, 11, 27, 10, 30, 45, 0)
    for i in range(6):
        cases.append(('v1_random_%d' % i, 20, rnd(24 + 8 * (i % 2)), 0))
        cases.append(('v30_random_%d' % i, 104, rnd(100 + 16 * (i % 2)), 0))
        cases.append(('alarmhost_random_%d' % i, 130, rnd(132), 0))
    for name, size in (('v1_short', 23), ('v30_short', 99), ('alarmhost_short', 131), ('v40_short', 395)):
        cases.append((name, {'v1': 20, 'v30': 104, 'alarmhost': 130, 'v40': 147}[name.split('_')[0]], rnd(size), 0))
    def v40(kind, union, tail, extra=b'\0\0\0', name=None, size=396, data=0):
        b = bytearray(rnd(size)); b[0:4] = struct.pack('!I', kind); b[4:12] = t; b[12:140] = bytes(128); b[12:12 + len(union)] = union
        b[140:143] = extra
        cases.append((name or 'v40_type%d' % kind, 147, bytes(b) + tail, data))
    v40(0, struct.pack('!3I', 5, 2, 1), struct.pack('!3I', 1, 2, 3), b'\x01\x02\x1e', 'v40_io', data=12)
    v40(23, struct.pack('!3I', 9, 1, 0), struct.pack('!I', 4), data=4)
    v40(3, struct.pack('!2I2B', 2, 0, 1, 1), struct.pack('!2I', 0x11, 0x12), name='v40_motion', data=8)
    v40(3, struct.pack('!2I2B', 2, 4, 1, 1), struct.pack('!2I', 0x11, 0x12) + b'PICT', name='v40_motion_picture', data=12)
    v40(2, struct.pack('!I', 1), struct.pack('!I', 1), data=4)
    v40(6, struct.pack('!I', 1), struct.pack('!I', 2), data=4)
    v40(1, struct.pack('!I', 2), struct.pack('!2I', 3, 4), data=8)
    v40(17, struct.pack('!B3x', 1) + t, b'')
    for kind in (7, 8, 12, 26, 99):
        v40(kind, b'', b'')
    v40(0, struct.pack('!3I', 5, 2, 1), struct.pack('!2I', 1, 2), name='v40_io_short_tail')
    v40(0, struct.pack('!3I', 5, 1, 1), struct.pack('!3I', 1, 2, 3), name='v40_io_long_tail', data=8)
    cases.append(('heartbeat', 2, b'', 0))
    cases.append(('heartbeat_payload', 2, rnd(12), 0))
    cases.append(('unknown_type_5', 5, rnd(40), 0))
    return cases


def v40_type_classes(bench, conn):
    """Which V40 alarm types consume pAlarmData: counts at union words 0..2 all set to 1."""
    out = {}
    for kind in range(0, 41):
        b = bytearray(396); b[0:4] = struct.pack('!I', kind); b[12:24] = struct.pack('!3I', 1, 1, 1)
        conn.sendall(struct.pack('!2I', 8 + len(b), 147) + bytes(b))
        events = bench.take_events()
        if not events:
            out[kind] = 'none'; continue
        e = events[0]
        if e['command'] == 0x4007:
            out[kind] = 'no_data'
        else:
            text = bytes.fromhex(e['buffer'])[8:].split(b'\0', 1)[0].decode(errors='replace')
            out[kind] = 'needs:' + text.split('[', 1)[1].split(']', 1)[0] if '[' in text else 'error'
    return out


def capture_pushes(bench, device, uid):
    sdk = bench.sdk
    v41 = sdk.fn('NET_DVR_SetupAlarmChan_V41', [oracle.I32, C.c_void_p], oracle.I32)
    close = sdk.fn('NET_DVR_CloseAlarmChan_V30', [oracle.I32], oracle.I32)
    while not device.armed.empty():
        device.armed.get_nowait()
    handle = v41(uid, None); conn = device.armed.get(timeout=5); bench.take_events(.2)
    results = []
    for name, kind, payload, extra in push_cases():
        bench.expect_extra = extra
        conn.sendall(struct.pack('!2I', 8 + len(payload), kind) + payload)
        events = bench.take_events(.3 if kind not in (2, 5) else .4)
        results.append({'name': name, 'wire_type': kind, 'payload': payload.hex(), 'events': events})
    bench.expect_extra = 0
    classes = v40_type_classes(bench, conn)
    # V31 global callback plus V50 indexes 0 and 3: who receives one alarm?
    v50 = sdk.fn('NET_DVR_SetDVRMessageCallBack_V50', [C.c_int, MSG, C.c_void_p], oracle.I32)
    keep = [MSG(lambda c, a, i, n, u, k=k: bench._record('v50_%d' % k, c, a, i, n, u)) for k in (0, 3)]
    index_results = {}
    for index in (-1, 0, 3, 15, 16):
        ok = v50(index, keep[0] if index != 3 else keep[1], C.c_void_p(0x77))
        index_results[index] = [ok, sdk.last_error()]
    v50(15, MSG(0), None)
    conn.sendall(struct.pack('!2I', 108, 104) + bytes(100))
    fanout = sorted(e['origin'] for e in bench.take_events(.5, 3))
    close(handle)
    return results, classes, {'v50_index': index_results, 'fanout_one_alarm': fanout}


def capture_alarm_out(bench, device, uid):
    sdk = bench.sdk; state = {'body': b'', 'status': 1}
    def reply(packet):
        return struct.pack('!4I', 16 + len(state['body']), 0x77, state['status'], 0) + state['body']
    device.handlers.update({0x111010: reply, 0x30402: reply, 0x30401: reply})
    g30 = sdk.fn('NET_DVR_GetAlarmOut_V30', [oracle.I32, C.c_void_p], oracle.I32)
    g1 = sdk.fn('NET_DVR_GetAlarmOut', [oracle.I32, C.c_void_p], oracle.I32)
    put = sdk.fn('NET_DVR_SetAlarmOut', [oracle.I32, oracle.I32, oracle.I32], oracle.I32)
    rng = random.Random(7); out = {'get_v30': [], 'get_v1': [], 'set': [], 'status': {}}
    for fn, size, key, lengths in ((g30, 96, 'get_v30', (0, 4, 12, 16, 17, 24)), (g1, 4, 'get_v1', (0, 1, 4, 5, 8))):
        for length in lengths:
            state['body'] = bytes(rng.randrange(256) for _ in range(length)); buf = C.create_string_buffer(b'\xee' * size, size)
            device.take(); ok = fn(uid, buf); error = sdk.last_error()
            out[key].append({'reply_body': state['body'].hex(), 'ok': ok, 'error': error, 'output': buf.raw.hex(), 'packets': [fields(p) for _, n, p, _ in device.take()]})
    state['body'] = b''
    for port, value in ((0, 1), (1, 0), (0xff, 1), (0xff00, 1), (95, 1), (-1, 1), (0, 2)):
        device.take(); ok = put(uid, port, value); error = sdk.last_error()
        out['set'].append({'port': port, 'state': value, 'ok': ok, 'error': error, 'packets': [fields(p) for _, n, p, _ in device.take()]})
    for status in (0, 2, 13):
        state['status'] = status; buf = C.create_string_buffer(96)
        out['status'][status] = {'get_v30': [g30(uid, buf), sdk.last_error()], 'set': [put(uid, 0, 1), sdk.last_error()]}
    state['status'] = 1
    return out


def capture_config(bench, device, uid):
    sdk = bench.sdk; state = {'body': b''}
    get = sdk.fn('NET_DVR_GetDVRConfig', [oracle.I32, oracle.U32, oracle.I32, C.c_void_p, oracle.U32, C.POINTER(oracle.U32)], oracle.I32)
    put = sdk.fn('NET_DVR_SetDVRConfig', [oracle.I32, oracle.U32, oracle.I32, C.c_void_p, oracle.U32], oracle.I32)
    rng = random.Random(1024); out = {}
    for sdk_get, (word, abi, sdk_set, has_channel) in CONFIG.items():
        wire = WIRE_SIZE[sdk_get]
        device.handlers[word] = lambda packet: struct.pack('!4I', 16 + len(state['body']), 0x77, 1, 0) + state['body']
        entry = {'wire_get': word, 'abi_size': abi, 'wire_size': wire, 'get': [], 'set': []}
        for channel in (1, 2):
            for trial in range(4):
                body = bytearray(rng.randrange(256) for _ in range(wire)); struct.pack_into('!I', body, 0, wire)
                if trial == 3:
                    body = bytearray(wire); struct.pack_into('!I', body, 0, wire)
                state['body'] = bytes(body); buf = C.create_string_buffer(abi); ret = oracle.U32(0); device.take()
                ok = get(uid, sdk_get, channel, buf, abi, C.byref(ret)); error = sdk.last_error()
                entry['get'].append({'channel': channel, 'wire': bytes(body).hex(), 'ok': ok, 'error': error, 'returned': ret.value,
                                     'abi': buf.raw.hex(), 'packets': [fields(p) for _, n, p, _ in device.take()]})
                raw = bytearray(rng.randrange(256) for _ in range(abi)); struct.pack_into('<I', raw, 0, abi)
                if trial == 1:  # valid 0/1 values everywhere (bitmaps included)
                    raw = bytearray(rng.randrange(2) for _ in range(abi)); struct.pack_into('<I', raw, 0, abi)
                device.take(); ok = put(uid, sdk_set, channel, C.create_string_buffer(bytes(raw), abi), abi); error = sdk.last_error()
                entry['set'].append({'channel': channel, 'abi': bytes(raw).hex(), 'ok': ok, 'error': error,
                                     'packets': [fields(p) for _, n, p, _ in device.take()]})
        out[str(sdk_get)] = entry
    return out


# GET identifiers of the alarm and serial families (docs/sdk-api-inventory.json). 2058 and 9316
# make NET_DVR_GetDVRConfig dereference a null input (they need an input structure): not called.
GET_IDS = (114, 116, 126, 132, 1183, 1185, 1189, 1195, 1201, 1224, 1226, 1282, 1759, 2074, 2212, 2216, 2217, 2222, 2227, 2230,
           2234, 2237, 2500, 2705, 2708, 3146, 3148, 3253, 3403, 3501, 3587, 3744, 3773, 3975, 4150, 4157, 4183, 4185, 4186, 4193,
           5074, 5220, 5241, 6100, 6101, 6102, 6177, 6181, 6740, 6753, 6754, 9115, 9116, 9271, 11011, 12007,
           112, 1742, 1757, 1760, 3703, 10001, 10301, 20010)


def capture_get_words(bench, device, uid):
    """Which wire word each GET identifier uses (reply: bare ACK, so the SDK reports an error)."""
    get = bench.sdk.fn('NET_DVR_GetDVRConfig', [oracle.I32, oracle.U32, oracle.I32, C.c_void_p, oracle.U32, C.POINTER(oracle.U32)], oracle.I32)
    out = {}
    for sdk_id in GET_IDS:
        buf = C.create_string_buffer(65536); ret = oracle.U32(0); device.take()
        ok = get(uid, sdk_id, 1, buf, 65536, C.byref(ret)); error = bench.sdk.last_error(); time.sleep(.05)
        out[str(sdk_id)] = {'ok': ok, 'error': error, 'packets': [fields(p) for _, n, p, _ in device.take()]}
    return out


def capture_listen(bench):
    sdk = bench.sdk
    keep = MSG(lambda c, a, i, n, u: bench._record('listen', c, a, i, n, u))
    start = sdk.fn('NET_DVR_StartListen_V30', [C.c_char_p, oracle.U16, MSG, C.c_void_p], oracle.I32)
    stop = sdk.fn('NET_DVR_StopListen_V30', [oracle.I32], oracle.I32)
    probe = socket.socket(); probe.bind((oracle.LOOPBACK, 0)); port = probe.getsockname()[1]; probe.close()
    out = {}
    handle = start(oracle.LOOPBACK.encode(), port, keep, None); out['start'] = [handle >= 0, sdk.last_error()]
    other = start(oracle.LOOPBACK.encode(), port, keep, None); out['start_same_port'] = [other >= 0, sdk.last_error()]
    out['stop_unknown_handle'] = [stop(handle + 55), sdk.last_error()]
    push = struct.pack('!2I', 108, 104) + bytes(100)
    replies = {}
    for name, data in (('arming_frame', push), ('control_header_frame', struct.pack('!4I', 116, 0, 1, 0x4000) + bytes(100))):
        conn = socket.create_connection((oracle.LOOPBACK, port), timeout=3); conn.sendall(data); conn.settimeout(1); got = 'timeout'
        try:
            got = conn.recv(4096).hex() or 'eof'
        except socket.timeout:
            pass
        except OSError as error:
            got = 'reset' if getattr(error, 'winerror', None) == 10054 else 'oserror'
        conn.close(); replies[name] = {'reply': got, 'callbacks': len(bench.take_events(.3))}
    out['pushes'] = replies
    out['stop'] = [stop(handle), sdk.last_error()]
    out['stop_again'] = [stop(handle), sdk.last_error()]
    start_v1 = sdk.fn('NET_DVR_StartListen', [C.c_char_p, oracle.U16], oracle.I32)
    stop_v1 = sdk.fn('NET_DVR_StopListen', [], oracle.I32)
    out['v1_start'] = [start_v1(oracle.LOOPBACK.encode(), port), sdk.last_error()]
    out['v1_start_again'] = [start_v1(oracle.LOOPBACK.encode(), port), sdk.last_error()]
    out['v1_stop'] = [stop_v1(), sdk.last_error()]
    out['v1_stop_again'] = [stop_v1(), sdk.last_error()]
    return out


def build_parser():
    parser = argparse.ArgumentParser(description=__doc__.split('\n')[0])
    parser.add_argument('--sdk-dir', required=True, help='SDK copy outside the repository')
    parser.add_argument('--with-idle', action='store_true', help='also measure the 45 s silent arming connection')
    parser.add_argument('--output', default=str(FIXTURE))
    return parser


def main(argv=None):
    args = build_parser().parse_args(argv)
    bench = Bench(args.sdk_dir); device = Device()
    try:
        try:
            uid = bench.login(device)
        except oracle.LoginUnavailable as error:
            return cio.login_failed(error)
        result = {'reference_sdk': 'HCNetSDK V6.1.9.4 build20220412 Windows x64', 'dll_sha256': bench.sdk.dll_sha256,
                  'bench': 'loopback fake device, sdk_oracle.SyntheticLogin; synthetic inputs only',
                  'device_port': device.port, 'login_serial': oracle.SyntheticLogin().serial.decode()}
        result['arming'] = capture_arming(bench, device, uid, args.with_idle)
        result['pushes'], result['v40_type_classes'], result['callbacks'] = capture_pushes(bench, device, uid)
        result['alarm_out'] = capture_alarm_out(bench, device, uid)
        result['config'] = capture_config(bench, device, uid)
        result['get_words'] = capture_get_words(bench, device, uid)
        bench.sdk.fn('NET_DVR_Logout', [oracle.I32], oracle.I32)(uid)
        result['listen'] = capture_listen(bench)
    finally:
        device.close(); time.sleep(.2); bench.sdk.cleanup()
    cio.write_json_atomic(args.output, result, indent=1, sort_keys=True)
    print('captured:', args.output)
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
