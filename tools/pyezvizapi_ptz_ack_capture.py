# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Bench check of two pyEzvizApi ideas against the original HCNetSDK (loopback only).

NOT part of the runtime package and never imported by it. Synthetic login only (no
relay option): the SDK talks exclusively to the fake device on 127.0.0.1.

1. Local PTZ (pyEzvizApi PR #457, merge f24b74191a4bfcfc7e92c09c29abe8703f53dee5):
   the four tails they recorded from a CS-C6N-R101 (channel 1, PAN_LEFT/PAN_RIGHT,
   start/stop, speed 4) plus TILT_UP/TILT_DOWN; the SDK request of
   NET_DVR_PTZControlWithSpeed_Other is recorded for each.
2. Short ACKs / header-only rejections (pyEzvizApi PR #304, commits a72e4be and
   22ddb908): the fake device answers one command with a crafted header-only (or
   short) reply and the SDK result and GetLastError are recorded, for
   PTZControlWithSpeed_Other (0x30203), GetDeviceAbility (0x11000) and
   GetDVRConfig 1040 (0x110040). The reply shapes include the one the first camera
   sent to the stop in October (word1 = status = 14) and the one pyEzvizApi treats as
   a capability rejection (word1 = status = 151).

    python tools/pyezvizapi_ptz_ack_capture.py --sdk-dir <folder with HCNetSDK.dll>

Writes test_pyezvizapi_ptz_ack_fixtures.json (tests/fixtures/ by default) only after a
complete capture. The auth word and header bytes 24:30 are not recorded.
"""
import argparse
import ctypes as C
from pathlib import Path
import struct
import sys
import time

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT)); sys.path.insert(0, str(ROOT / 'tools'))
import sdk_oracle as oracle  # noqa: E402
import capture_io as cio  # noqa: E402

I32, U32 = oracle.I32, oracle.U32
P = C.c_void_p
OUT = ROOT / 'tests' / 'fixtures' / 'test_pyezvizapi_ptz_ack_fixtures.json'
PTZ_SPEED = 0x30203
ABILITY = 0x11000
GET1040 = 0x110040
ABILITY_INPUT = b'<AudioVideoCompressInfo><VideoCompressInfo><ChannelList><ChannelEntry><ChannelNumber>1</ChannelNumber></ChannelEntry></ChannelList></VideoCompressInfo></AudioVideoCompressInfo>'
ABILITY_XML = b'<?xml version="1.0" encoding="UTF-8"?><AudioVideoCompressInfo version="2.0"></AudioVideoCompressInfo>'

# (label, raw reply bytes or None for "close without reply"); only the header words vary.
def header(size, word1, status, returned=0, body=b''):
    return struct.pack('!4I', size, word1, status, returned) + body


REPLIES = (
    ('ack_16_1_1_0', header(16, 1, 1)),
    ('size0_1_1_0', header(0, 1, 1)),
    ('size8_1_1_0', header(8, 1, 1)),
    ('size15_1_1_0', header(15, 1, 1)),
    ('ack_16_0x77_1_0', header(16, 0x77, 1)),
    ('ack_16_1_1_5', header(16, 1, 1, 5)),
    ('payload4_1_1_0', header(20, 1, 1, 0, b'\0\0\0\0')),
    ('reject_16_14_14_0', header(16, 14, 14)),
    ('reject_16_1_14_0', header(16, 1, 14)),
    ('reject_16_151_151_0', header(16, 151, 151)),
    ('reject_16_1_151_0', header(16, 1, 151)),
    ('reject_16_151_1_0', header(16, 151, 1)),
    ('reject_16_13_13_0', header(16, 13, 13)),
    ('reject_16_1_13_0', header(16, 1, 13)),
    ('reject_16_2_2_0', header(16, 2, 2)),
    ('reject_16_0_0_0', header(16, 0, 0)),
    ('reject_16_1_0_0', header(16, 1, 0)),
    ('reject_16_23_23_0', header(16, 23, 23)),
    ('reject_size0_151_151_0', header(0, 151, 151)),
    ('reject_size8_151_151_0', header(8, 151, 151)),
    ('close', None),
)

# PR #457: (channel, command, stop, speed); the first four are the recorded tails.
PTZ_CASES = ((1, 23, 0, 4), (1, 23, 1, 4), (1, 24, 0, 4), (1, 24, 1, 4),
             (1, 21, 0, 4), (1, 21, 1, 4), (1, 22, 0, 4), (1, 22, 1, 4))


STATUS_SWEEP = (0, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 13, 14, 15, 16, 17, 18, 19, 20, 21, 22, 23, 24, 25,
                30, 34, 99, 150, 151, 152, 153, 200, 1000)


def fields(packet):
    size, family, _, command = struct.unpack_from('!4I', packet)
    return {'command': command, 'size': size, 'family': family,
            'channel_30': struct.unpack_from('!H', packet, 30)[0], 'tail_hex': packet[32:].hex()}


def capture(args):
    reply = {'value': None, 'command': None}

    def answer(packet, device):
        if struct.unpack_from('!I', packet, 12)[0] == reply['command']:
            value = reply['value']
            return None if value is None else value
        return oracle.ACK

    handlers = {number: answer for number in (PTZ_SPEED, ABILITY, GET1040)}
    data = {'source': 'original HCNetSDK V6.1.9.4, loopback fake device, synthetic login and values',
            'date': time.strftime('%Y-%m-%d'),
            'pyezvizapi': {'ptz': 'PR #457 merge f24b74191a4bfcfc7e92c09c29abe8703f53dee5',
                           'short_ack': 'PR #304 commit a72e4be2da8985a918c27c8fc24906cfaa63be32'},
            'note': 'Auth word and header bytes 24:30 not recorded.'}
    with oracle.bench(args, handlers) as (sdk, device, uid):
        data['sdk_dll_sha256'] = sdk.dll_sha256
        speed = sdk.fn('NET_DVR_PTZControlWithSpeed_Other', [I32, I32, U32, U32, U32], I32)
        ability = sdk.fn('NET_DVR_GetDeviceAbility', [I32, U32, P, U32, P, U32], I32)
        get = sdk.fn('NET_DVR_GetDVRConfig', [I32, U32, I32, P, U32, C.POINTER(U32)], I32)

        def run(fn, *call):
            device.take()
            ok = fn(*call); error = 0 if ok else sdk.last_error(); time.sleep(.05)
            packets = [p for p in device.take() if struct.unpack_from('!I', p, 12)[0] not in (oracle.LOGIN, oracle.LOGOUT)]
            return int(ok), error, packets

        reply.update(command=PTZ_SPEED, value=oracle.ACK)
        data['ptz_requests'] = []
        for channel, command, stop, value in PTZ_CASES:
            ok, error, packets = run(speed, uid, channel, command, stop, value)
            data['ptz_requests'].append({'args': [channel, command, stop, value], 'ok': ok, 'error': error,
                                         'requests': [fields(p) for p in packets]})
        outcomes = {}
        for label, raw in REPLIES:
            row = {}
            reply.update(command=PTZ_SPEED, value=raw)
            for name, stop in (('ptz_start', 0), ('ptz_stop', 1)):
                ok, error, packets = run(speed, uid, 1, 23, stop, 4)
                row[name] = {'ok': ok, 'error': error, 'sent': len(packets)}
            reply.update(command=ABILITY, value=raw if raw is None or not raw.startswith(header(16, 1, 1)) or len(raw) != 16
                         else header(16 + len(ABILITY_XML), 1, 1, 0, ABILITY_XML))
            out = C.create_string_buffer(4096); inp = C.create_string_buffer(ABILITY_INPUT)
            ok, error, packets = run(ability, uid, 8, inp, len(ABILITY_INPUT), out, 4096)
            row['ability_8'] = {'ok': ok, 'error': error, 'sent': len(packets),
                                'xml_copied': out.raw.startswith(ABILITY_XML)}
            reply.update(command=GET1040, value=raw)
            buf = C.create_string_buffer(116); ret = U32(0)
            ok, error, packets = run(get, uid, 1040, 1, buf, 116, C.byref(ret))
            row['get1040'] = {'ok': ok, 'error': error, 'sent': len(packets)}
            outcomes[label] = {'reply_hex': None if raw is None else raw.hex(), **row}
        data['reply_outcomes'] = outcomes
        # Header-only status sweep (word1 1, size 16, fourth word 0) for the three commands.
        sweep = {}
        for status in STATUS_SWEEP:
            raw = header(16, 1, status)
            row = {}
            reply.update(command=PTZ_SPEED, value=raw)
            ok, error, packets = run(speed, uid, 1, 23, 1, 4)
            row['ptz_stop'] = {'ok': ok, 'error': error, 'sent': len(packets)}
            reply.update(command=ABILITY, value=raw)
            out = C.create_string_buffer(4096); inp = C.create_string_buffer(ABILITY_INPUT)
            ok, error, packets = run(ability, uid, 8, inp, len(ABILITY_INPUT), out, 4096)
            row['ability_8'] = {'ok': ok, 'error': error, 'sent': len(packets)}
            reply.update(command=GET1040, value=raw)
            buf = C.create_string_buffer(116); ret = U32(0)
            ok, error, packets = run(get, uid, 1040, 1, buf, 116, C.byref(ret))
            row['get1040'] = {'ok': ok, 'error': error, 'sent': len(packets)}
            sweep[str(status)] = row
        data['status_sweep'] = sweep
    return data


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument('--sdk-dir', required=True, help='SDK copy outside the repository')
    parser.add_argument('--out', default=str(OUT))
    args = parser.parse_args(argv)
    try:
        data = capture(args)
    except oracle.LoginUnavailable as error:
        print('NOT CAPTURED:', error); return cio.LOGIN_FAILED
    cio.write_json_atomic(args.out, data, indent=1)
    print('written', args.out)
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
