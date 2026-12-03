# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Owner-run capture of the original SDK serial family against a loopback fake device.

NOT part of the runtime package. The SDK logs in only to 127.0.0.1:<ephemeral port>
(sdk_oracle.SyntheticLogin); no camera or serial device is involved and all data is
synthetic. Records NET_DVR_SerialStart/_V40 requests, the bytes NET_DVR_SerialSend writes
on the transparent connection, what NET_DVR_SerialStop sends, NET_DVR_SendTo232Port and
NET_DVR_SendToSerialPort requests, reply-status outcomes and whether candidate device
pushes reach the serial callback.

    python tools/serial_sdk_capture.py --sdk-dir <folder with HCNetSDK.dll>

Writes test_serial_sdk_fixtures.json (compared by test_native_serial). Exit code 2 and
"not captured" when the SDK refuses the bench login.
"""
from __future__ import annotations
import argparse
import ctypes as C
import json
from pathlib import Path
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
import alarm_sdk_capture as base  # noqa: E402

FIXTURE = ROOT / 'tests' / 'fixtures' / 'test_serial_sdk_fixtures.json'
START, DIRECT = 0x30600, 0x30601
PUSHES = [('mirror_channel1', struct.pack('!2I', 11, 1) + b'abc'), ('mirror_channel0', struct.pack('!2I', 11, 0) + b'def'),
          ('control_header', struct.pack('!4I', 19, 0, 1, 0) + b'ghi'), ('raw', b'RAWBYTES')]


class SerialDevice(base.Device):
    """Adds raw capture of the transparent connection after 0x30600."""
    def __init__(self):
        super().__init__(); self.start_status = 1; self.raw = []; self.serial_open = threading.Event(); self.push = []

    def _serve(self, conn):
        step = 0
        try:
            while True:
                head = oracle.exact(conn, 16)
                if head is None:
                    return
                size = struct.unpack_from('!I', head)[0]
                packet = head + (oracle.exact(conn, size - 16) or b'')
                command = struct.unpack_from('!I', packet, 12)[0]
                with self.lock:
                    self.requests.append((time.monotonic(), command, packet, id(conn)))
                if command == oracle.LOGIN:
                    conn.sendall(self.login.reply(step, packet)); step += 1; continue
                status = self.start_status if command in (START, DIRECT) else 1
                conn.sendall(struct.pack('!4I', 16, 1, status, 0))
                if command == START and status == 1:
                    self._transparent(conn); return
        except OSError:
            return

    def _transparent(self, conn):
        self.serial_open.set(); conn.settimeout(.2); end = time.monotonic() + 8
        for _, data in self.push:
            time.sleep(.3); conn.sendall(data)
        while time.monotonic() < end:
            try:
                chunk = conn.recv(65536)
            except socket.timeout:
                continue
            except OSError:
                self.raw.append('reset'); return
            if not chunk:
                self.raw.append('eof'); return
            self.raw.append(chunk.hex())


def frames(raw):
    data = bytes.fromhex(''.join(x for x in raw if x not in ('eof', 'reset'))); out = []; i = 0
    while i + 8 <= len(data):
        size, channel = struct.unpack_from('!Ii', data, i); out.append({'size': size, 'channel': channel, 'data': data[i + 8:i + size].hex()}); i += size
    return out, len(data) - i


def build_parser():
    parser = argparse.ArgumentParser(description=__doc__.split('\n')[0])
    parser.add_argument('--sdk-dir', required=True)
    parser.add_argument('--output', default=str(FIXTURE))
    return parser


def main(argv=None):
    args = build_parser().parse_args(argv)
    bench = base.Bench(args.sdk_dir); sdk = bench.sdk; device = SerialDevice(); result = {}
    try:
        try:
            uid = bench.login(device)
        except oracle.LoginUnavailable as error:
            return cio.login_failed(error)
        device.take()
        V1CB = C.WINFUNCTYPE(None, oracle.I32, C.c_void_p, oracle.U32, oracle.U32)
        V40CB = C.WINFUNCTYPE(None, oracle.I32, oracle.I32, C.c_void_p, oracle.U32, C.c_void_p)
        events = []
        v1cb = V1CB(lambda h, b, n, u: events.append({'shape': 'v1', 'data': C.string_at(b, n).hex(), 'user': u}))
        v40cb = V40CB(lambda h, ch, b, n, u: events.append({'shape': 'v40', 'channel': ch, 'data': C.string_at(b, n).hex()}))
        start = sdk.fn('NET_DVR_SerialStart', [oracle.I32, oracle.I32, V1CB, oracle.U32], oracle.I32)
        start40 = sdk.fn('NET_DVR_SerialStart_V40', [oracle.I32, C.c_void_p, oracle.I32, V40CB, C.c_void_p], oracle.I32)
        send = sdk.fn('NET_DVR_SerialSend', [oracle.I32, oracle.I32, C.c_char_p, oracle.U32], oracle.I32)
        stop = sdk.fn('NET_DVR_SerialStop', [oracle.I32], oracle.I32)
        to232 = sdk.fn('NET_DVR_SendTo232Port', [oracle.I32, C.c_char_p, oracle.U32], oracle.I32)
        toport = sdk.fn('NET_DVR_SendToSerialPort', [oracle.I32, oracle.U32, oracle.U32, C.c_char_p, oracle.U32], oracle.I32)
        sessions = []
        cases = [('v1_rs232', 'v1', 1, 0, 1), ('v1_rs485', 'v1', 2, 0, 2), ('v40_rs232', 'v40', 1, 0, 1), ('v40_rs485', 'v40', 2, 0, 3),
                 ('v40_rs232_number2', 'v40', 1, 2, 1)]
        sends = [(None, b'\x10\x20hello'), (0, b'Q'), (None, bytes(range(256)) * 3 + bytes(range(248))), (None, bytes(1017))]
        for name, shape, kind, number, channel in cases:
            device.raw = []; device.push = list(PUSHES) if name == 'v40_rs485' or name == 'v1_rs232' else []; device.serial_open.clear(); events.clear()
            if shape == 'v1':
                handle = start(uid, kind, v1cb, 0x55)
            else:
                abi = bytearray(264); struct.pack_into('<IIB', abi, 0, 264, kind, number)
                handle = start40(uid, C.create_string_buffer(bytes(abi), 264), 264, v40cb, None)
            error = sdk.last_error(); device.serial_open.wait(3); time.sleep(.3 * len(device.push) + .3)
            request = [base.fields(p) for _, n, p, _ in device.take()]
            sent = []
            for ch, data in sends:
                sent.append({'channel': channel if ch is None else ch, 'data': data.hex(), 'ok': send(handle, channel if ch is None else ch, data, len(data)), 'error': sdk.last_error()})
            time.sleep(.6); before_stop = list(device.raw)
            stopped = [stop(handle), sdk.last_error()]; time.sleep(.6); after = device.raw[len(before_stop):]
            again = [stop(handle), sdk.last_error()]
            parsed, leftover = frames(before_stop)
            sessions.append({'name': name, 'shape': shape, 'serial_type': kind, 'serial_number': number, 'start_ok': handle >= 0, 'start_error': error,
                             'start_requests': request, 'sends': sent, 'frames': parsed, 'leftover': leftover, 'stop': stopped,
                             'after_stop': after, 'stop_again': again, 'pushes': [n for n, _ in device.push], 'callbacks': list(events)})
        result['sessions'] = sessions
        direct = []
        for name, call, args_ in (('to232', to232, (b'\x7f\x00XYZ',)), ('to232_1016', to232, (bytes(range(256)) * 3 + bytes(range(248)),)),
                                  ('to232_1017', to232, (bytes(1017),)), ('port_rs232_1', toport, (1, 1, b'\x01pq')),
                                  ('port_rs485_2', toport, (2, 2, b'\x02rs')), ('port_rs485_0', toport, (2, 0, b'\x02rs')),
                                  ('port_type7', toport, (7, 1, b'\x03tu'))):
            data = args_[-1]
            ok = call(uid, *args_, len(data)); error = sdk.last_error()
            direct.append({'name': name, 'args': [a.hex() if isinstance(a, bytes) else a for a in args_], 'ok': ok, 'error': error,
                           'requests': [base.fields(p) for _, n, p, _ in device.take()]})
        result['direct'] = direct
        statuses = {}
        for status in (0, 2, 13):
            device.start_status = status
            h = start(uid, 1, v1cb, 0); e1 = sdk.last_error()
            ok = to232(uid, b'x', 1); e2 = sdk.last_error()
            statuses[status] = {'serial_start': [h >= 0, e1], 'send_to_232': [ok, e2]}
            if h >= 0:
                stop(h)
        device.start_status = 1; result['status'] = statuses
        result['bad_user'] = {'serial_start': [start(77, 1, v1cb, 0), sdk.last_error()], 'send_to_232': [to232(77, b'x', 1), sdk.last_error()]}
        sdk.fn('NET_DVR_Logout', [oracle.I32], oracle.I32)(uid)
        result.update({'reference_sdk': 'HCNetSDK V6.1.9.4 build20220412 Windows x64', 'dll_sha256': sdk.dll_sha256,
                       'bench': 'loopback fake device, sdk_oracle.SyntheticLogin; synthetic inputs only'})
    finally:
        device.close(); time.sleep(.2); sdk.cleanup()
    cio.write_json_atomic(args.output, result, indent=1, sort_keys=True)
    print('captured:', args.output)
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
