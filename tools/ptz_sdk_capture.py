# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Capture what the original HCNetSDK sends for the PTZ family, on a loopback fake device.

NOT part of the runtime package and never imported by it. Uses tools/sdk_oracle.py in
synthetic login mode only (no relay option exists here): the SDK talks exclusively to
127.0.0.1:<ephemeral port>; every input structure is synthetic. Motion commands are
sent to the fake device only and never reach a camera.

    python tools/ptz_sdk_capture.py --sdk-dir <folder with HCNetSDK.dll> [--out FILE]

Writes test_ptz_sdk_fixtures.json (tests/fixtures/ by default); the unit test
test_native_ptz_sdk_contract.py then compares the native serializers with it without
loading the SDK. For each call it records the SDK return value, GetLastError and every
request the fake device received after login (command word, size, channel BE16 at
header bytes 30:32 and tail from byte 32). The auth word and header bytes 24:30 (client
MAC) are deliberately NOT recorded: the SDK's login variant differs from the native one
accepted by real cameras, so they are not a native mismatch.

Configuration GETs run in two passes: first with a bare ACK to learn the wire command
the SDK uses, then with a synthetic big-endian reply of the documented structure, and
the ABI buffer the SDK fills is recorded so the wire hypothesis of
camera_native_ptz_struct can be checked byte for byte.
"""
import argparse
import ctypes as C
import json
from pathlib import Path
import random
import struct
import sys
import time

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT)); sys.path.insert(0, str(ROOT / 'tools'))
import sdk_oracle as oracle  # noqa: E402
import capture_io as cio  # noqa: E402
from localcamhub_app.cameras.hikvision import camera_native_ptz as ptz  # noqa: E402
from localcamhub_app.cameras.hikvision import camera_native_ptz_config as config  # noqa: E402
from localcamhub_app.cameras.hikvision import camera_native_ptz_struct as layouts  # noqa: E402

I32, U32, U16, U8 = oracle.I32, oracle.U32, oracle.U16, oracle.U8
OUT = ROOT / 'tests' / 'fixtures' / 'test_ptz_sdk_fixtures.json'
P = C.c_void_p


def fields(packet):
    size, family, _, command = struct.unpack_from('!4I', packet)
    return {'command': command, 'size': size, 'family': family, 'channel_30': struct.unpack_from('!H', packet, 30)[0] if len(packet) >= 32 else None,
            'tail_hex': packet[32:].hex()}


class Capture:
    def __init__(self, sdk, device, uid):
        self.sdk, self.device, self.uid = sdk, device, uid; self.cases = []
        self.err = sdk.fn('NET_DVR_GetLastError', [], U32)

    def call(self, group, api, argtypes, args, *, label=None, extra=None):
        fn = self.sdk.fn(api, [I32 if a is None else a for a in argtypes], I32)
        self.device.take()
        try:
            ok = fn(*args); error = 0 if ok else int(self.err())
        except OSError as exc:
            # The SDK dereferenced a pointer this generic call shape does not provide
            # (e.g. a condition structure): record it, never guess the right shape.
            ok, error = 0, 'os_error: %s' % exc
        time.sleep(.05)
        case = {'group': group, 'api': api, 'label': label, 'ok': int(ok), 'error': error,
                'requests': [fields(p) for p in self.device.take() if struct.unpack_from('!I', p, 12)[0] not in (oracle.LOGIN, oracle.LOGOUT)]}
        case.update(extra or {})
        self.cases.append(case)
        return case


def movement(cap):
    uid = cap.uid
    commands = sorted(ptz.DIRECTIONS) + [0, 1, 8, 17, 30, 99]
    for channel in (1, 2):
        for command in commands:
            for stop in (0, 1):
                cap.call('move', 'NET_DVR_PTZControl_Other', [I32, I32, U32, U32], [uid, channel, command, stop],
                         extra={'args': [channel, command, stop]})
    for speed in range(0, 9):
        for command, stop in ((21, 0), (23, 1), (11, 0)):
            cap.call('speed', 'NET_DVR_PTZControlWithSpeed_Other', [I32, I32, U32, U32, U32], [uid, 1, command, stop, speed],
                     extra={'args': [1, command, stop, speed]})
    for command in (8, 9, 39, 7, 40):
        for index in (0, 1, 2, 255, 256, 300, 301):
            cap.call('preset', 'NET_DVR_PTZPreset_Other', [I32, I32, U32, U32], [uid, 1, command, index],
                     extra={'args': [1, command, index]})
    for command, route, point, value in ((30, 1, 1, 1), (30, 32, 32, 300), (30, 1, 1, 301), (31, 2, 3, 255), (31, 2, 3, 256),
                                         (32, 4, 5, 40), (32, 4, 5, 41), (33, 1, 1, 0), (33, 1, 1, 7), (37, 1, 0, 0),
                                         (37, 1, 2, 3), (38, 1, 0, 0), (38, 1, 2, 3), (30, 0, 1, 1), (30, 33, 1, 1), (30, 1, 33, 1), (43, 1, 1, 1)):
        cap.call('cruise', 'NET_DVR_PTZCruise_Other', [I32, I32, U32, U8, U8, U16], [uid, 1, command, route, point, value],
                 extra={'args': [1, command, route, point, value]})
    for command in sorted(ptz.TRACK) + [37, 43, 47]:
        cap.call('track', 'NET_DVR_PTZTrack_Other', [I32, I32, U32], [uid, 1, command], extra={'args': [1, command]})


def handle_variants(cap):
    # No preview is opened on the fake device: record what the SDK does with an invalid handle.
    for api, argtypes, args in (('NET_DVR_PTZControl', [I32, U32, U32], [-1, 23, 0]), ('NET_DVR_PTZControl_EX', [I32, U32, U32], [-1, 23, 0]),
                                ('NET_DVR_PTZControlWithSpeed', [I32, U32, U32, U32], [-1, 23, 0, 1]),
                                ('NET_DVR_PTZControlWithSpeed_EX', [I32, U32, U32, U32], [-1, 23, 0, 1]),
                                ('NET_DVR_PTZPreset', [I32, U32, U32], [-1, 39, 1]), ('NET_DVR_PTZPreset_EX', [I32, U32, U32], [-1, 39, 1]),
                                ('NET_DVR_PTZCruise', [I32, U32, U8, U8, U16], [-1, 37, 1, 0, 0]),
                                ('NET_DVR_PTZCruise_EX', [I32, U32, U8, U8, U16], [-1, 37, 1, 0, 0]),
                                ('NET_DVR_PTZTrack', [I32, U32], [-1, 36]), ('NET_DVR_PTZTrack_EX', [I32, U32], [-1, 36]),
                                ('NET_DVR_TransPTZ', [I32, C.c_char_p, U32], [-1, b'\xff\x01', 2]),
                                ('NET_DVR_TransPTZ_EX', [I32, C.c_char_p, U32], [-1, b'\xff\x01', 2]),
                                ('NET_DVR_GetPTZCtrl', [I32], [-1])):
        cap.call('handle_invalid', api, argtypes, args, extra={'args': args[1:] if api != 'NET_DVR_TransPTZ' and api != 'NET_DVR_TransPTZ_EX' else [args[2]]})
    frame = layouts.POINT_FRAME.encode({'xTop': 10, 'yTop': 20, 'xBottom': 100, 'yBottom': 120, 'bCounter': 0})
    buf = C.create_string_buffer(frame, len(frame))
    cap.call('handle_invalid', 'NET_DVR_PTZSelZoomIn', [I32, P], [-1, buf], extra={'args': [], 'input_hex': frame.hex()})


def pattern(size, start=1):
    return bytes((start + i) % 251 for i in range(size))


def sized_body(form, size, fill):
    head = struct.pack('!HH', size, 0) if form == 'word' else struct.pack('!I', size)
    return head + fill[4:size] if form != 'none' else fill[:size]


def reply_with(cap, number, body):
    cap.device.handlers[number] = lambda packet, device, body=body: oracle.frame(0x77, 1, body)


def discover(cap, number, run, *, forms=('dword', 'word', 'none'), sizes=range(4, 4100, 4)):
    """Find the reply body sizes/forms the SDK accepts for ``number`` (synthetic pattern)."""
    hits = []
    for form in forms:
        for size in sizes:
            reply_with(cap, number, sized_body(form, size, pattern(size)))
            if run():
                hits.append([form, size])
    cap.device.handlers.pop(number, None)
    return hits


def other_functions(cap):
    uid = cap.uid; rng = random.Random(11)
    code = bytes(rng.randrange(256) for _ in range(7))
    for channel, size in ((1, 1), (1, 7), (2, 3)):
        cap.call('trans', 'NET_DVR_TransPTZ_Other', [I32, I32, C.c_char_p, U32], [uid, channel, code[:size], size],
                 extra={'args': [channel], 'input_hex': code[:size].hex()})
    for channel, values in ((1, {'xTop': 10, 'yTop': 20, 'xBottom': 100, 'yBottom': 120, 'bCounter': 0}),
                            (2, {'xTop': 200, 'yTop': 150, 'xBottom': 50, 'yBottom': 40, 'bCounter': 3}),
                            (1, {'xTop': -1, 'yTop': 0, 'xBottom': 300, 'yBottom': 255, 'bCounter': 1})):
        raw = layouts.POINT_FRAME.encode(values); buf = C.create_string_buffer(raw, len(raw))
        cap.call('selzoom', 'NET_DVR_PTZSelZoomIn_EX', [I32, I32, P], [uid, channel, buf], extra={'args': [channel], 'input_hex': raw.hex()})
    for channel in (1, 2):
        cap.call('ctrl', 'NET_DVR_GetPTZCtrl_Other', [I32, I32], [uid, channel], extra={'args': [channel]})
        cap.call('lens', 'NET_DVR_FocusOnePush', [I32, I32], [uid, channel], extra={'args': [channel]})
        cap.call('lens', 'NET_DVR_ResetLens', [I32, I32], [uid, channel], extra={'args': [channel]})
    # GetPTZCruise: request form, then the ABI produced from a synthetic 128-byte reply.
    for channel, route in ((1, 2), (2, 32), (1, 0), (1, 33)):
        reply_with(cap, 0x30210, pattern(layouts.CRUISE_RET.size, route))
        out = C.create_string_buffer(b'\xee' * layouts.CRUISE_RET.size, layouts.CRUISE_RET.size)
        case = cap.call('cruise_get', 'NET_DVR_GetPTZCruise', [I32, I32, I32, P], [uid, channel, route, out],
                        extra={'args': [channel, route], 'reply_hex': pattern(layouts.CRUISE_RET.size, route).hex()})
        case['output_hex'] = out.raw.hex()
    cap.device.handlers.pop(0x30210, None)
    # GetPTZProtocol(_Ex): request form and accepted reply sizes (structure size unknown).
    for api, argtypes, args, number in (('NET_DVR_GetPTZProtocol', [I32, P], [uid], 0x111080),
                                        ('NET_DVR_GetPTZProtocol_Ex', [I32, I32, P], [uid, 1], 0x4055d)):
        out = C.create_string_buffer(layouts.PTZCFG.size); struct.pack_into('<I', out, 0, layouts.PTZCFG.size)
        case = cap.call('protocol', api, argtypes, args + [out], extra={'args': args[1:]})
        fn = cap.sdk.fn(api, argtypes, I32)
        case['accepted_replies'] = accepted = discover(cap, number, lambda: fn(*(args + [C.create_string_buffer(layouts.PTZCFG.size)])))
        tries = accepted if len(accepted) <= 3 else [['dword', 4008], ['dword', layouts.PTZCFG.size]]
        for seed in (1, 2):
            for form, size in tries:
                body = fit(synthetic_wire(layouts.PTZCFG, seed), form, size); reply_with(cap, number, body)
                out = C.create_string_buffer(b'\xee' * layouts.PTZCFG.size, layouts.PTZCFG.size)
                got = cap.call('protocol', api, argtypes, args + [out], extra={'args': args[1:], 'reply_wire_hex': body.hex(), 'form': form, 'seed': seed})
                got['output_hex'] = out.raw.hex()
        cap.device.handlers.pop(number, None)
    # Get/SetPtzPosition: request forms and the ABI produced from a synthetic BE reply.
    for channel, position in ((1, 1), (2, 2), (1, 258)):
        wire = synthetic_wire(layouts.PTZ_POSITION, position)
        reply_with(cap, 0x100091, wire)
        out = C.create_string_buffer(layouts.PTZ_POSITION.size)
        case = cap.call('position', 'NET_DVR_GetPtzPosition', [I32, I32, I32, P], [uid, channel, position, out],
                        extra={'args': [channel, position], 'reply_wire_hex': wire.hex()})
        case['output_hex'] = out.raw.hex()
        abi = layouts.PTZ_POSITION.from_wire(synthetic_wire(layouts.PTZ_POSITION, position + 50))
        buf = C.create_string_buffer(abi, len(abi))
        cap.call('position', 'NET_DVR_SetPtzPosition', [I32, I32, I32, P], [uid, channel, position, buf],
                 extra={'args': [channel, position], 'input_hex': abi.hex()})
    cap.device.handlers.pop(0x100091, None)


def synthetic_wire(layout, seed):
    """Big-endian synthetic body of ``layout`` with dwSize and plausible small values."""
    rng = random.Random(seed); values = layouts.blank(layout)

    def fill(layout, values):
        for name, code, count in layout.fields:
            if isinstance(code, layouts.Layout):
                if count == 1:
                    fill(code, values[name])
                else:
                    for item in values[name]:
                        fill(code, item)
            elif name == 'dwSize' or name.startswith(('byRes', 'res', 'Reserve')):
                continue
            elif code == 's':
                values[name] = bytes(rng.randrange(65, 91) for _ in range(min(count, 8))).ljust(count, b'\0')
            elif name.startswith('w') and 'Pos' in name:
                values[name] = values[name] if count != 1 else layouts.to_bcd(rng.randrange(0, 3600))
            else:
                limit = {'B': 2, 'H': 300, 'I': 1000, 'i': 255}[code]
                values[name] = rng.randrange(limit) if count == 1 else tuple(rng.randrange(limit) for _ in range(count))
    fill(layout, values)
    return layout.to_wire(layout.encode(values))


def fit(wire, form, length):
    """Synthetic BE body resized to an accepted reply: size header form, truncated or zero padded."""
    body = (wire[4:] if form != 'none' else wire)[:length - (4 if form != 'none' else 0)]
    head = {'dword': struct.pack('!I', length), 'word': struct.pack('!HH', length, 0), 'none': b''}[form]
    return (head + body).ljust(length, b'\0')


GET_FN = [I32, U32, I32, P, U32, C.POINTER(U32)]
SET_FN = [I32, U32, I32, P, U32]
DEVICE_FN = [I32, U32, U32, P, U32, P, P, U32]


def configurations(cap):
    for name, spec in config.COMMANDS.items():
        size = spec.layout.size if spec.layout else 4096
        if spec.kind == 'get':
            out = C.create_string_buffer(size); returned = U32(0)
            case = cap.call('config_get_probe', 'NET_DVR_GetDVRConfig', GET_FN, [cap.uid, spec.sdk_id, 1, out, size, C.byref(returned)],
                            label=name, extra={'sdk_id': spec.sdk_id, 'out_size': size})
            seen = sorted({r['command'] for r in case['requests']})
            if not seen:
                # Not a GetDVRConfig identifier: record what GetDeviceConfig (count 1, channel condition) sends.
                cond = C.create_string_buffer(struct.pack('<I', 1), 4); status = C.create_string_buffer(4)
                out = C.create_string_buffer(4096)
                cap.call('config_get_device_probe', 'NET_DVR_GetDeviceConfig', DEVICE_FN, [cap.uid, spec.sdk_id, 1, cond, 4, status, out, 4096],
                         label=name, extra={'sdk_id': spec.sdk_id})
                continue
            if len(seen) != 1:
                continue
            number = seen[0]
            run = lambda: get_ok(cap, spec.sdk_id, size)
            case['accepted_replies'] = discover(cap, number, run, sizes=range(4, 2052, 4))
            if spec.layout is None:
                continue
            if len(case['accepted_replies']) > 3:
                continue
            for seed in (1, 2):
                for form, length in case['accepted_replies']:
                    wire = fit(synthetic_wire(spec.layout, seed), form, length)
                    reply_with(cap, number, wire)
                    out = C.create_string_buffer(size); returned = U32(0)
                    got = cap.call('config_get', 'NET_DVR_GetDVRConfig', GET_FN, [cap.uid, spec.sdk_id, 1, out, size, C.byref(returned)],
                                   label=name, extra={'sdk_id': spec.sdk_id, 'reply_wire_hex': wire.hex(), 'form': form, 'seed': seed})
                    got['output_hex'] = out.raw.hex(); got['returned'] = returned.value
            cap.device.handlers.pop(number, None)
        elif spec.layout is not None:
            for seed in (1, 2):
                abi = spec.layout.from_wire(synthetic_wire(spec.layout, seed + 10))
                buf = C.create_string_buffer(abi, len(abi))
                cap.call('config_set', 'NET_DVR_SetDVRConfig', SET_FN, [cap.uid, spec.sdk_id, 1, buf, len(abi)],
                         label=name, extra={'sdk_id': spec.sdk_id, 'input_hex': abi.hex(), 'seed': seed})
            for channel in (2,):
                abi = spec.layout.from_wire(synthetic_wire(spec.layout, 99))
                buf = C.create_string_buffer(abi, len(abi))
                cap.call('config_set', 'NET_DVR_SetDVRConfig', SET_FN, [cap.uid, spec.sdk_id, channel, buf, len(abi)],
                         label=name, extra={'sdk_id': spec.sdk_id, 'input_hex': abi.hex(), 'channel': channel})
        else:
            buf = C.create_string_buffer(4096)
            cap.call('config_set_probe', 'NET_DVR_SetDVRConfig', SET_FN, [cap.uid, spec.sdk_id, 1, buf, 4096],
                     label=name, extra={'sdk_id': spec.sdk_id})


def get_ok(cap, sdk_id, size):
    out = C.create_string_buffer(size); returned = U32(0)
    try:
        return bool(cap.sdk.fn('NET_DVR_GetDVRConfig', GET_FN, I32)(cap.uid, sdk_id, 1, out, size, C.byref(returned)))
    except OSError:
        return False


def compact(result):
    """Summarize long accepted-reply lists (the SDK accepted almost every size) to keep the fixture small."""
    for case in result['cases']:
        accepted = case.get('accepted_replies')
        if isinstance(accepted, list) and len(accepted) > 16:
            case['accepted_replies'] = {'count': len(accepted), 'first': accepted[:8], 'last': accepted[-4:]}
    return result


def build_parser():
    parser = argparse.ArgumentParser(description=__doc__.split('\n')[0])
    parser.add_argument('--sdk-dir', required=True, help='SDK copy outside the repository')
    parser.add_argument('--sdk-log-dir', help='optional SDK log folder outside the repository')
    parser.add_argument('--out', default=str(OUT))
    return parser


def main(argv=None):
    args = build_parser().parse_args(argv)
    position = struct.pack('!4H', 0, 0x1750, 0x0789, 0x1100)
    handlers = {ptz.POSITION_GET: lambda packet, device: oracle.frame(0x123, 1, position)}
    try:
        with oracle.bench(args, handlers) as (sdk, device, uid):
            sdk.fn('NET_DVR_SetRecvTimeOut', [U32], I32)(1000)
            cap = Capture(sdk, device, uid)
            movement(cap); handle_variants(cap); other_functions(cap); configurations(cap)
            result = {'sdk_dll_sha256': sdk.dll_sha256, 'login_mode': 'synthetic', 'date': time.strftime('%Y-%m-%d'),
                      'note': 'Synthetic inputs on a loopback fake device. Auth word and header bytes 24:30 not recorded.',
                      'cases': cap.cases}
    except oracle.LoginUnavailable as error:
        return cio.login_failed(error)
    cio.write_json_atomic(args.out, compact(result), indent=1)
    print('captured', len(result['cases']), 'cases ->', args.out)
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
