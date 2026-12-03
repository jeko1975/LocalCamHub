# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Owner-run loopback bench: the timed auth word of the native ``...0001`` session against the SDK.

NOT part of the runtime package and never imported by it. Uses tools/sdk_oracle.py
(synthetic login, 127.0.0.1 only; no camera). Two checks (R1/R2 of the pyEzvizApi
comparison, 2026-11-27):

* ``word``: the original SDK and ``camera_native.Session`` log in to the same fake device.
  The fake makes the two formulas comparable: its first login reply word (the SDK's
  ``base``) is the session id, and its second login reply word (the native ``seed``) is
  the SDK's MAC mask term for that session id. Then
  ``SDK = fold(AES4(0 + 2*cmd + mask)) + base + elapsed`` and
  ``native = fold(AES4(seed + 2*cmd)) + session + elapsed`` are equal exactly when both
  count the same elapsed seconds. GET time (0x20500) is compared at several delays,
  more than 10 s after login included.
* ``download``: an SDK download whose media stalls for ``--pause`` seconds: does the SDK
  send keepalives (0x30109) during the pause, and which elapsed second does each word
  encode?

The client MAC (this machine's) is never printed or written.

    python tools/native_timed_word_bench.py --sdk-dir <folder with HCNetSDK.dll> [--pause 18]
"""
from __future__ import annotations
import argparse
import ctypes as C
import json
from pathlib import Path
import socket
import struct
import sys
import tempfile
import time
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT)); sys.path.insert(0, str(ROOT / 'tools'))
import sdk_oracle as oracle  # noqa: E402
from localcamhub_app.cameras.hikvision import camera_native as native  # noqa: E402
from localcamhub_app.cameras.hikvision import camera_native_auth as auth  # noqa: E402
from localcamhub_app.cameras.hikvision import camera_native_auth_sdk as auth_sdk  # noqa: E402
from localcamhub_app.cameras.hikvision import camera_native_playback as playback  # noqa: E402

I32, U32 = C.c_int32, C.c_uint32
HOST = '192.0.2.77'
SESSION = b'\x5a\x01\x02\x03'
TIME_GET, KEEPALIVE, LOGIN = 0x20500, 0x30109, 0x10000
_CONNECT = socket.create_connection


class ComparableLogin(oracle.SyntheticLogin):
    """First reply word = session id; second reply word = the SDK's mask term (see docstring)."""
    def __init__(self):
        super().__init__(session_id=SESSION, first_word=int.from_bytes(SESSION, 'big'), seed=0)
        self.mac = None; self.ticks = []

    def reply(self, step, packet):
        if step == 0 and packet[16:24] == bytes.fromhex('05013d4b00000101'):
            self.mac = packet[28:34]  # SDK login prefix: IPv4 reversed + MAC
            self.seed = auth_sdk.auth_mask(int.from_bytes(SESSION, 'big'), self.mac)
        data = super().reply(step, packet)
        if step == 1:
            self.ticks.append(native.tick_seconds())
        return data


def redirect(device):
    def connect(address, timeout=None, *args, **kwargs):
        if tuple(address) != (HOST, 8000):
            raise AssertionError('Only the synthetic host is redirected to the bench.')
        return _CONNECT((oracle.LOOPBACK, device.port), timeout)
    return patch.object(native.socket, 'create_connection', connect)


def word_check(sdk, delays):
    get = sdk.fn('NET_DVR_GetDVRConfig', [I32, U32, I32, C.c_void_p, U32, C.POINTER(U32)], I32)
    for attempt in range(4):
        login = ComparableLogin(); rows = []
        with oracle.FakeDevice(login=login, default=oracle.frame(0, 23)) as device, redirect(device):
            with sdk.login(device) as uid:
                session = native.Session({'host': HOST, 'username': 'synthetic', 'password': 'synthetic-only'})
                session.login(); session.deadline = float('inf')
                same_login_second = len(set(login.ticks)) == 1
                start = time.monotonic(); device.take()
                for delay in delays:
                    while time.monotonic() - start < delay:
                        time.sleep(.05)
                    buffer = C.create_string_buffer(4096); returned = U32()
                    get(uid, 118, 1, buffer, 4096, C.byref(returned))
                    packets = device.take(TIME_GET)
                    if not packets:
                        rows.append({'delay': delay, 'error': 'no SDK request'}); continue
                    sdk_packet = packets[0]
                    mine = session.command(TIME_GET, sdk_packet[32:])
                    sdk_word = struct.unpack_from('!I', sdk_packet, 8)[0]; native_word = struct.unpack_from('!I', mine, 8)[0]
                    frozen = auth.auth_word(SESSION, login.seed, TIME_GET, oracle.CHALLENGE)
                    rows.append({'delay': delay, 'equal': sdk_word == native_word,
                                 'sdk_elapsed': auth.word_elapsed(sdk_word, SESSION, login.seed, TIME_GET, oracle.CHALLENGE),
                                 'native_elapsed': session.elapsed(), 'frozen_equal': sdk_word == frozen})
                session.close()
        if same_login_second and all(r.get('equal') for r in rows):
            break
    return {'attempts': attempt + 1, 'same_login_second': same_login_second, 'rows': rows,
            'all_equal': all(r.get('equal') for r in rows),
            'equal_after_10s': all(r.get('equal') for r in rows if r['delay'] > 10)}


def download_check(sdk, pause):
    header = struct.pack('!4I', 0, 0, 0, 40) + b'IMKH' + bytes(range(1, 37))
    media = bytes(range(256)) * 16
    def start_reply(packet, device):
        blocks = [oracle.block(19, header)] + [oracle.block(20, media[i:i + 2048]) for i in range(0, len(media), 2048)]
        return blocks[:2] + [pause] + blocks[2:] + [oracle.block(21)]
    login = ComparableLogin()
    handlers = {playback.OPEN_BY_TIME: lambda p, d: oracle.frame(0x29000000, 1), playback.START: start_reply,
                KEEPALIVE: lambda p, d: b''}
    with oracle.FakeDevice(handlers, login=login) as device, sdk.login(device) as uid, tempfile.TemporaryDirectory() as folder:
        by_v40 = sdk.fn('NET_DVR_GetFileByTime_V40', [I32, C.c_char_p, C.c_void_p], I32)
        control = sdk.fn('NET_DVR_PlayBackControl_V40', [I32, U32, C.c_void_p, U32, C.c_void_p, C.POINTER(U32)], I32)
        position = sdk.fn('NET_DVR_GetDownloadPos', [I32], I32); stop = sdk.fn('NET_DVR_StopGetFile', [I32], I32)
        import playback_sdk_capture as capture
        cond = capture.PlayCond(1); cond.start, cond.end = capture.t(capture.START), capture.t(capture.END)
        target = str(Path(folder) / 'bench.bin').encode('mbcs')
        logged_in = login.ticks[-1]; started = time.monotonic()
        handle = by_v40(uid, target, C.byref(cond))
        result = {'handle_ok': handle >= 0, 'pause_seconds': pause}
        if handle >= 0:
            control(handle, playback.PLAYSTART, None, 0, None, None)
            positions = []
            while time.monotonic() - started < pause + 15:
                value = position(handle); positions.append(value)
                if value >= 100:
                    break
                time.sleep(.25)
            stop(handle); time.sleep(.5)
            result['final_position'] = positions[-1] if positions else None
        keepalives = device.take(KEEPALIVE)
        mac = login.mac
        encoded = []
        for packet in keepalives:
            word = struct.unpack_from('!I', packet, 8)[0]
            hit = next((e for e in range(0, int(pause) + 60) if auth_sdk.sdk_auth_word(SESSION, KEEPALIVE, oracle.CHALLENGE, mac,
                                                                                    int.from_bytes(SESSION, 'big'), e, 0) == word), None)
            encoded.append(hit)
        result.update({'keepalives': len(keepalives), 'keepalive_elapsed_seconds': encoded,
                       'timed_word': len(set(e for e in encoded if e is not None)) > 1 or (encoded and encoded[0] not in (None, 0)),
                       'download_seconds': round(time.monotonic() - started, 1), 'login_tick_known': logged_in is not None})
    return result


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument('--sdk-dir', required=True)
    parser.add_argument('--delays', default='0,4,12,18')
    parser.add_argument('--pause', type=float, default=18)
    parser.add_argument('--output', help='optional JSON file outside the repository')
    args = parser.parse_args(argv)
    sdk = oracle.Sdk.load(args.sdk_dir)
    try:
        data = {'source': 'original HCNetSDK, loopback fake device only, synthetic values; client MAC never stored',
                'dll_sha256': sdk.dll_sha256, 'captured_utc': time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime()),
                'word': word_check(sdk, [float(v) for v in args.delays.split(',')]),
                'download': download_check(sdk, args.pause)}
    except oracle.LoginUnavailable as error:
        print('not captured:', error); return 2
    finally:
        sdk.cleanup()
    text = json.dumps(data, indent=1, sort_keys=True)
    print(text)
    if args.output:
        output = Path(args.output).resolve()
        if output == ROOT or ROOT in output.parents:
            raise SystemExit('Write the result outside the repository.')
        output.write_text(text + '\n', encoding='utf-8')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
