# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Owner-run capture of NET_DVR_GetDeviceAbility / NET_DVR_GetSTDAbility on a loopback fake.

NOT part of the runtime package and never imported by it. The original SDK logs in
to tools/sdk_oracle.FakeDevice (synthetic login, 127.0.0.1 only) and this script
records into test_ability_sdk_fixtures.json:

* for every ability type in the swept ranges: whether the SDK sends a request, the
  wire command and tail (synthetic input XML only), or the local error;
* how the SDK copies the reply into the output buffer for several reply shapes
  (XML, binary prefix, NUL padding, empty body, error statuses, small buffer);
* which GetSTDAbility types reach the wire and with which command/tail.

No camera is contacted.

    python tools/ability_sdk_capture.py --sdk-dir <folder with HCNetSDK.dll>
"""
from __future__ import annotations
import argparse
import ctypes as C
import json
from pathlib import Path
import struct
import sys
import time

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / 'tools'))
import sdk_oracle as oracle  # noqa: E402
import capture_io as cio  # noqa: E402

FIXTURE = ROOT / 'tests' / 'fixtures' / 'test_ability_sdk_fixtures.json'
I32, U32, P = C.c_int32, C.c_uint32, C.c_void_p
ABILITY = 0x11000
SENTINEL = 0xA5
INPUT = b'<Synthetic version="2.0"><channelNO>1</channelNO></Synthetic>'
# Kept small on purpose: every call opens a loopback connection and a long sweep
# exhausted the SDK (access violation after ~1000 connections, measured).
SWEEP = list(range(0, 0x20)) + list(range(0x100, 0x110)) + list(range(0x200, 0x210)) + [
    base + i for base in (0x300, 0x400, 0x500, 0x600, 0x700, 0x800) for i in range(6)] + list(range(0x1000, 0x1004))
NULL_INPUT_SWEEP = frozenset(range(0, 0x20))
# Types that crash HCNetSDK V6.1.9.4 inside GetDeviceAbility with this bench (measured).
CRASHING_TYPES = frozenset()
REPLY_SHAPES = {
    'xml': oracle.frame(0x4d2, 1, b'<R version="2.0"><a>1</a></R>'),
    'xml_nul_padded': oracle.frame(0x4d2, 1, b'<R version="2.0"><a>1</a></R>' + b'\0' * 7),
    'binary_prefix_xml': oracle.frame(0x4d2, 1, b'\x00\x00\x00\x2a<R version="2.0"/>'),
    'binary': oracle.frame(0x4d2, 1, bytes(range(1, 41))),
    'empty': oracle.frame(0x4d2, 1),
    'status13': oracle.frame(0, 13), 'status23': oracle.frame(0, 23), 'status1000': oracle.frame(0, 1000),
    'status2': oracle.frame(0, 2), 'returned_nonzero': oracle.frame(0, 1, b'<R/>', 5),
}


class StdAbility(C.Structure):
    _fields_ = [('cond', P), ('cond_size', U32), ('out', P), ('out_size', U32), ('status', P), ('status_size', U32),
                ('ret_size', U32), ('reserved', C.c_ubyte * 32)]


def describe(packet):
    fields = oracle.request_fields(packet)
    out = {'command': hex(fields['command']), 'family': hex(fields['family']), 'channel_be16': fields['channel_be16'],
           'tail_len': len(fields['tail'])}
    if fields['command'] == ABILITY:
        out['tail_hex'] = fields['tail'].hex()
    # Other commands reinterpret the synthetic XML as a binary structure and carry
    # SDK heap bytes (pointers): only the command and the length are kept.
    return out


def build_parser():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    oracle.add_bench_arguments(parser)
    parser.add_argument('--output', default=str(FIXTURE))
    parser.add_argument('--trace', action='store_true')
    return parser


def _capture_main(argv=None):
    args = build_parser().parse_args(argv)
    reply = {'value': REPLY_SHAPES['xml']}
    handlers = {ABILITY: lambda packet, device: reply['value']}
    data = {'source': 'original HCNetSDK, loopback fake device only, synthetic values', 'input_xml': INPUT.decode()}
    with oracle.bench(args, handlers) as (sdk, device, uid):
        data['dll_sha256'] = sdk.dll_sha256
        ability = sdk.fn('NET_DVR_GetDeviceAbility', [I32, U32, P, U32, P, U32], I32)
        sweep = {}
        for code in SWEEP:
            if code in CRASHING_TYPES:
                continue
            for label, payload in (('null', None), ('xml', INPUT)):
                if label == 'null' and code not in NULL_INPUT_SWEEP:
                    continue
                if args.trace:
                    print(hex(code), label, file=sys.stderr, flush=True)
                out = (C.c_ubyte * 4096)(*([SENTINEL] * 4096))
                device.take()
                buffer = C.create_string_buffer(payload) if payload else None
                ok = ability(uid, code, buffer, len(payload) if payload else 0, out, 4096)
                error = sdk.last_error(); time.sleep(.05)
                packets = [describe(p) for p in device.take() if struct.unpack_from('!I', p, 12)[0] != oracle.LOGIN]
                sweep.setdefault(hex(code), {})[label] = {'result': ok, 'error': error, 'packets': packets}
        data['type_sweep'] = sweep
        data['skipped_crashing_types'] = sorted(hex(c) for c in CRASHING_TYPES)
        shapes = {}
        for name, value in REPLY_SHAPES.items():
            reply['value'] = value
            for size in (4096, 8):
                out = (C.c_ubyte * 4096)(*([SENTINEL] * 4096))
                ok = ability(uid, 9, C.create_string_buffer(INPUT), len(INPUT), out, size)
                raw = bytes(out); end = len(raw)
                while end and raw[end - 1] == SENTINEL:
                    end -= 1
                shapes['%s/out%d' % (name, size)] = {'result': ok, 'error': sdk.last_error(), 'written_upto': end,
                                                      'data_hex': raw[:end].rstrip(b'\0').hex()}
        data['reply_shapes'] = shapes
        reply['value'] = REPLY_SHAPES['xml']
        std = sdk.fn('NET_DVR_GetSTDAbility', [I32, U32, P], I32)
        std_sweep = {}
        for code in list(range(0, 64)) + list(range(3000, 3100)):
            cond = C.create_string_buffer(struct.pack('<I', 1)); out = C.create_string_buffer(4096); status = C.create_string_buffer(1024)
            block = StdAbility(C.cast(cond, P), 4, C.cast(out, P), 4096, C.cast(status, P), 1024, 0)
            device.take()
            ok = std(uid, code, C.byref(block)); error = sdk.last_error(); time.sleep(.01)
            packets = [describe(p) for p in device.take() if struct.unpack_from('!I', p, 12)[0] != oracle.LOGIN]
            if ok or packets or error not in (17, 23):
                std_sweep[str(code)] = {'result': ok, 'error': error, 'packets': packets, 'ret_size': block.ret_size,
                                        'out_head': out.raw[:48].rstrip(b'\0').hex()}
            else:
                std_sweep.setdefault('local_error_%d' % error, []).append(code)
        data['std_sweep'] = std_sweep
    cio.write_json_atomic(args.output, data, indent=1, sort_keys=True)
    print('written', args.output)
    return 0



def main(argv=None):
    try:
        return _capture_main(argv)
    except oracle.LoginUnavailable as error:  # nothing has been written yet
        return cio.login_failed(error)


if __name__ == '__main__':
    raise SystemExit(main())
