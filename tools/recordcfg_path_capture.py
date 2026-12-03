# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Owner-run original-SDK capture of the server's recording save path (GET1004 -> SET1005).

NOT part of the runtime package and never imported by it.

    python tools/recordcfg_path_capture.py --sdk-dir <SDK copy outside the repo>

Loopback fake peer of tools/sdk_oracle.py, synthetic login and data only, no camera.
For each camera-shaped GET1004 reply (wire bytes, built from deterministic synthetic
values) and each change the recording schema allows, the original SDK path is:
NET_DVR_GetDVRConfig(1004) on that reply -> the SDK structure -> the same change at the
same structure offset -> NET_DVR_SetDVRConfig(1005); the SET request tail and the SDK
result are recorded, with the SDK result for the measured ACK. The native path is
camera_native_recordcfg_set.prepare + encode_request (what ``apply`` sends); the test
compares the two tails. Writes test_recordcfg_path_sdk_fixtures.json.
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
from localcamhub_app.cameras.hikvision import camera_native_recordcfg_set as target  # noqa: E402

FIXTURE = ROOT / 'tests' / 'fixtures' / 'test_recordcfg_path_sdk_fixtures.json'
SDK_GET, SDK_SET, SIZE = 1004, 1005, 508
I32, U32 = oracle.I32, oracle.U32
ACK = oracle.frame(1, 1)


def camera_wire(label):
    """Camera-shaped GET1004 wire bytes (synthetic values): 'plain' uses the wire alias 9
    for the intelligent type and zero reserved bytes, as the C6N/H8c samples do;
    'reserved' also sets the reserved bytes; 'type6' sends 6 instead of 9."""
    rng = random.Random('recordpath:%s' % label)
    abi = bytearray(SIZE)
    struct.pack_into('<I', abi, 0, SIZE)
    struct.pack_into('<I', abi, 4, rng.randrange(2))
    for day in range(7):
        struct.pack_into('<H', abi, 8 + day * 4, rng.randrange(2))
        abi[10 + day * 4] = rng.choice((0, 1, 2, 3, 4, 9, 13))
    for slot in range(56):
        pos = target.SCHEDULE + slot * target.STRIDE
        start_h, end_h = sorted(rng.sample(range(24), 2))
        abi[pos:pos + 5] = bytes((start_h, rng.randrange(60), end_h, rng.randrange(60), rng.choice((0, 1, 2, 3, 4, 9, 13))))
    struct.pack_into('<I', abi, 484, rng.randrange(7)); struct.pack_into('<I', abi, 488, rng.randrange(8))
    struct.pack_into('<I', abi, 492, rng.randrange(1 << 16))
    abi[497] = rng.randrange(2); abi[498] = rng.randrange(4)
    struct.pack_into('<H', abi, 500, rng.randrange(1 << 16))
    if label == 'reserved':
        for offset in target.RESERVED_OFFSETS:
            abi[offset] = 0xA5
    if label == 'type6':
        for offset in target.TYPE_OFFSETS:
            if abi[offset] == 9:
                abi[offset] = 6
    return target.encode_payload(bytes(abi))


def change_sets(wire):
    """One change per schema field, to another allowed value, plus a schedule change."""
    abi = target.wire_to_abi(wire)
    out = []
    for key, (offset, fmt, allowed) in sorted(target.FIELDS.items()):
        current = abi[offset] if fmt == 'B' else struct.unpack_from('<' + fmt, abi, offset)[0]
        other = sorted(v for v in allowed if v != current)
        if other:
            out.append({key: other[0]})
    out.append({'schedule': [['08:00-12:30/1'] + ['00:00-00:00/0'] * 7 for _day in range(7)]})
    return out


def capture(args):
    rows = {'reference_sdk': 'HCNetSDK V6.1.9.4', 'loopback_peer_only': True, 'synthetic_only': True,
            'no_camera_contacted': True, 'date': time.strftime('%Y-%m-%d'), 'cases': []}
    with oracle.bench(args) as (sdk, device, uid):
        rows['DLL_sha256'] = sdk.dll_sha256
        get = sdk.fn('NET_DVR_GetDVRConfig', [I32, U32, I32, C.c_void_p, U32, C.POINTER(U32)], I32)
        put = sdk.fn('NET_DVR_SetDVRConfig', [I32, U32, I32, C.c_void_p, U32], I32)
        for label in ('plain', 'reserved', 'type6'):
            wire = camera_wire(label)
            for changes in change_sets(wire):
                try:
                    target_abi, _target_wire, changed = target.prepare(wire, changes)
                except Exception as error:  # schedule text outside the native parser: recorded
                    rows['cases'].append({'wire': label, 'changes': changes, 'native_error': type(error).__name__})
                    continue
                for channel in (1, 2):
                    device.handlers.clear(); device.take()
                    device.handlers[target.WIRE_GET] = lambda packet, dev, w=wire: oracle.frame(1, 1, w)
                    out = C.create_string_buffer(4096); returned = U32()
                    ok_get = bool(get(uid, SDK_GET, channel, out, 4096, C.byref(returned)))
                    sdk_abi = bytearray(C.string_at(out, returned.value)) if ok_get else None
                    record = {'wire': label, 'wire_sha256': hashlib.sha256(wire).hexdigest(), 'changes': changes,
                              'channel': channel, 'changed_keys': changed, 'SDK_get_ok': ok_get}
                    if sdk_abi is not None and len(sdk_abi) == SIZE:
                        # The same change on the SDK structure: every byte the native change
                        # touched (structure offsets), copied from the native target structure.
                        native_before = target.wire_to_abi(wire)
                        for k in range(SIZE):
                            if native_before[k] != target_abi[k]:
                                sdk_abi[k] = target_abi[k]
                        device.handlers.clear(); device.take()
                        device.handlers[target.WIRE_SET] = lambda packet, dev: ACK
                        buffer = C.create_string_buffer(bytes(sdk_abi), SIZE)
                        ok_set = bool(put(uid, SDK_SET, channel, buffer, SIZE))
                        sent = [p for _, n, p in device.requests if n == target.WIRE_SET]
                        record.update(SDK_set_ok=ok_set, SDK_set_requests=len(sent))
                        if sent:
                            record['SDK_tail_hex'] = sent[0][32:].hex()
                            record['SDK_family_command_channel'] = [struct.unpack_from('!I', sent[0], 4)[0],
                                                                    struct.unpack_from('!I', sent[0], 12)[0],
                                                                    struct.unpack_from('!H', sent[0], 30)[0]]
                    rows['cases'].append(record)
                    device.take()
        print('cases', len(rows['cases']))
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
