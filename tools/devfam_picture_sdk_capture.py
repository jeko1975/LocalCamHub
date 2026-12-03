# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Capture NET_DVR_GetPicture_V30 (device picture by file name) from the original SDK.

NOT part of the runtime package and never imported by it. Loopback bench only, by
construction: the parser offers no relay option (tools/sdk_oracle.py synthetic login,
synthetic pictures); no camera is contacted.

    python tools/devfam_picture_sdk_capture.py capture --sdk-dir <folder with HCNetSDK.dll> [--sdk-log-dir DIR]

Exit code 2 when the bench login fails (nothing written); the fixture is replaced only
after a complete capture (temporary file + rename).

The SDK is given a device file name, a caller buffer of BUFFER bytes and a DWORD for the
returned length; the fake device answers each request with one synthetic reply. The
fixture test_devfam_picture_sdk_fixtures.json records the request tail and, per reply,
the SDK result, error, returned length and the digest of the buffer bytes it wrote.
Black-box only; header bytes 8:12 and 24:30 are never compared.
"""
import argparse
import ctypes as C
import hashlib
import json
import os
from pathlib import Path
import struct
import sys
import time

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT)); sys.path.insert(0, str(ROOT / 'tools'))
import sdk_oracle as oracle  # noqa: E402

FIXTURE = ROOT / 'tests' / 'fixtures' / 'test_devfam_picture_sdk_fixtures.json'
WIRE = 0x111149
BUFFER = 8192
PICTURE = bytes(range(256)) * 4


def cases():
    """(label, device file name, reply frame) - all synthetic."""
    name = b'ch01_pic_0001.jpg'
    return [('picture_1024', name, oracle.frame(1, 1, PICTURE)),
            ('one_byte', name, oracle.frame(1, 1, b'x')),
            ('buffer_exact', name, oracle.frame(1, 1, bytes((k * 7) & 255 for k in range(BUFFER)))),
            ('buffer_plus_one', name, oracle.frame(1, 1, bytes(BUFFER + 1))),
            ('empty_ack', name, oracle.ACK),
            ('status13', name, oracle.frame(1, 13)),
            ('status0', name, oracle.frame(1, 0)),
            ('status13_with_body', name, oracle.frame(1, 13, PICTURE)),
            ('returned_word_set', name, struct.pack('!4I', 16 + len(PICTURE), 1, 1, len(PICTURE)) + PICTURE),
            ('long_name_200', b'N' * 200, oracle.frame(1, 1, PICTURE))]


def capture(args):
    rows = []
    state = {}
    try:
        with oracle.bench(args, {WIRE: lambda packet, device: state['reply']}) as (sdk, device, uid):
            function = sdk.fn('NET_DVR_GetPicture_V30', [oracle.I32, C.c_char_p, C.c_void_p, oracle.U32, C.POINTER(oracle.U32)], oracle.I32)
            device.take()
            for label, name, reply in cases():
                state['reply'] = reply
                out = C.create_string_buffer(BUFFER + 65536); returned = oracle.U32(0)
                result = function(uid, name, out, BUFFER, C.byref(returned))
                error = sdk.last_error() if not result else 0
                time.sleep(.2)
                sent = [oracle.request_fields(p) for p in device.take() if struct.unpack_from('!I', p, 12)[0] == WIRE]
                written = out.raw[:returned.value]
                rows.append({'case': label, 'name_hex': name.hex(), 'reply_hex': reply.hex() if len(reply) <= 2048 else None,
                             'reply_sha256': hashlib.sha256(reply).hexdigest(), 'SDK_return': int(result), 'SDK_error': error,
                             'returned_length': returned.value, 'written_sha256': hashlib.sha256(written).hexdigest(),
                             'requests': [{'command': f['command'], 'family': f['family'], 'size': f['size'], 'channel_be16': f['channel_be16'],
                                           'tail': f['tail'].hex()} for f in sent]})
                print('%-20s ret %d err %d len %d' % (label, result, error, returned.value), flush=True)
            dll = sdk.dll_sha256
    except oracle.LoginUnavailable as error:
        print('NOT CAPTURED:', error); return 2
    data = {'loopback_peer_only': True, 'synthetic_only': True, 'no_camera_contacted': True, 'DLL_sha256': dll,
            'captured': time.strftime('%Y-%m-%d'), 'function': 'NET_DVR_GetPicture_V30', 'buffer_bytes': BUFFER, 'cases': rows}
    write_fixture(FIXTURE, data)
    print('Written', FIXTURE.name)
    return 0


def write_fixture(path, data):
    """Replace ``path`` only with complete data: temporary file in the same folder, then rename."""
    path = Path(path); temporary = path.with_name(path.name + '.partial')
    with open(temporary, 'w', encoding='utf-8', newline='\n') as handle:
        handle.write(json.dumps(data, indent=1) + '\n')
    os.replace(temporary, path)


def build_parser():
    """Loopback-only parser: no relay / real-camera login option exists."""
    parser = argparse.ArgumentParser(description=__doc__.split('\n')[0])
    sub = parser.add_subparsers(dest='mode', required=True)
    run = sub.add_parser('capture')
    run.add_argument('--sdk-dir', required=True, help='SDK copy outside the repository')
    run.add_argument('--sdk-log-dir', help='optional SDK log folder outside the repository (passed to the SDK)')
    return parser


def main(argv=None):
    args = build_parser().parse_args(argv)
    return {'capture': capture}[args.mode](args)


if __name__ == '__main__':
    raise SystemExit(main())
