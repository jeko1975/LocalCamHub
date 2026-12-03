# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Owner-run original-SDK capture of GET1067 / SET1068 for every lens channel.

NOT part of the runtime package and never imported by it.

    python tools/ccdparam_channel_capture.py --sdk-dir <SDK copy outside the repo>

Loopback fake peer of tools/sdk_oracle.py, synthetic login and data only, no camera.
For lChannel 1, 2, 3, 4, 13 and 33 it records the request the SDK sends for
NET_DVR_GetDVRConfig(1067) and NET_DVR_SetDVRConfig(1068) (command, family, size, the
channel word at bytes 30:32 and the tail digest; bytes 16:30 carry the client address,
the session and a local adapter address and are not part of the comparison), and the
structure the SDK returns for the same synthetic 152-byte reply on every channel.
Writes test_ccdparamcfg_channel_sdk_fixtures.json.
"""
import argparse
import ctypes as C
import hashlib
import json
from pathlib import Path
import random
import struct
import sys
import time

ROOT = Path(__file__).resolve().parents[1]
for _path in (ROOT, ROOT / 'tools'):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))
import sdk_oracle as oracle  # noqa: E402

FIXTURE = ROOT / 'tests' / 'fixtures' / 'test_ccdparamcfg_channel_sdk_fixtures.json'
SDK_GET, SDK_SET, SIZE = 1067, 1068, 152
CHANNELS = (1, 2, 3, 4, 13, 33)
I32, U32 = oracle.I32, oracle.U32


def synthetic_reply(seed):
    """152-byte GET1067 wire body: BE32 size first, then deterministic bytes."""
    body = bytearray(random.Random('ccdchannel:%d' % seed).randbytes(SIZE))
    struct.pack_into('!I', body, 0, SIZE)
    return bytes(body)


def synthetic_structure(seed):
    """152-byte SET1068 structure: LE32 dwSize first, then deterministic bytes."""
    abi = bytearray(random.Random('ccdchannelset:%d' % seed).randbytes(SIZE))
    struct.pack_into('<I', abi, 0, SIZE)
    return bytes(abi)


def fields(packet):
    return {'size': struct.unpack_from('!I', packet, 0)[0], 'family': struct.unpack_from('!I', packet, 4)[0],
            'command': struct.unpack_from('!I', packet, 12)[0], 'channel_be16': struct.unpack_from('!H', packet, 30)[0],
            'tail_sha256': hashlib.sha256(packet[32:]).hexdigest(), 'tail_len': len(packet) - 32}


def capture(args):
    rows = {'reference_sdk': 'HCNetSDK V6.1.9.4', 'loopback_peer_only': True, 'synthetic_only': True,
            'no_camera_contacted': True, 'date': time.strftime('%Y-%m-%d'), 'channels': {}}
    with oracle.bench(args) as (sdk, device, uid):
        rows['DLL_sha256'] = sdk.dll_sha256
        get = sdk.fn('NET_DVR_GetDVRConfig', [I32, U32, I32, C.c_void_p, U32, C.POINTER(U32)], I32)
        put = sdk.fn('NET_DVR_SetDVRConfig', [I32, U32, I32, C.c_void_p, U32], I32)
        reply = synthetic_reply(1)
        abi = synthetic_structure(1)
        for channel in CHANNELS:
            device.handlers.clear(); device.take()
            device.handlers[0x111096] = lambda packet, dev: oracle.frame(1, 1, reply)
            out = C.create_string_buffer(4096); returned = U32()
            ok = bool(get(uid, SDK_GET, channel, out, 4096, C.byref(returned)))
            sent_get = [p for _, n, p in device.requests if n not in (oracle.LOGIN, oracle.LOGOUT)]
            structure = C.string_at(out, returned.value) if ok else b''
            device.handlers.clear(); device.take()
            buffer = C.create_string_buffer(abi, SIZE)
            ok_set = bool(put(uid, SDK_SET, channel, buffer, SIZE))
            sent_set = [p for _, n, p in device.requests if n not in (oracle.LOGIN, oracle.LOGOUT)]
            rows['channels'][str(channel)] = {
                'get_requests': [fields(p) for p in sent_get], 'get_ok': ok,
                'get_structure_sha256': hashlib.sha256(structure).hexdigest(), 'get_structure_len': len(structure),
                'set_requests': [fields(p) for p in sent_set], 'set_ok': ok_set}
            print(channel, ok, ok_set, [hex(f['command']) for f in rows['channels'][str(channel)]['get_requests']],
                  [hex(f['command']) for f in rows['channels'][str(channel)]['set_requests']], flush=True)
            device.take()
    FIXTURE.write_text(json.dumps(rows, indent=1) + '\n', encoding='utf-8')
    print('Written', FIXTURE.name)
    return 0


def main():
    parser = argparse.ArgumentParser(description=__doc__.split('\n')[0])
    oracle.add_bench_arguments(parser)
    args = parser.parse_args()
    if getattr(args, 'relay_ini', None) or getattr(args, 'relay_camera', None):
        raise SystemExit('Relay mode is not offered by this capture.')
    return capture(args)


if __name__ == '__main__':
    raise SystemExit(main())
