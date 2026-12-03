# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Owner-run loopback bench: how the original SDK keeps a session alive, against SessionV2.

NOT part of the runtime package and never imported by it. Uses tools/sdk_oracle.py
(synthetic login, 127.0.0.1 only; no camera, no network device) and records into
test_session_lifetime_sdk_fixtures.json:

* ``idle``: every packet the SDK sends while a logged-in session stays idle;
* ``formula``: the SDK's control auth word against camera_native_auth_sdk.sdk_auth_word
  over challenges, first-reply words, session ids, commands and delays (residual counts;
  stored samples use the null session id so that the client MAC never enters a value);
* ``identity``: camera_native_session_v2.SessionV2 packets against the SDK's on the same
  fake device (login prefix, proof packet, control headers, MAC at 24:30, auth word);
* ``relogin``: request/login sequences of the SDK and of SessionV2 when the fake device
  answers 151, 30 or 34, including TestDVRAlive and logout.

The client MAC (this machine's) is never printed or written: only equality flags.

    python tools/session_lifetime_bench.py --sdk-dir <folder with HCNetSDK.dll> [--idle 75]
"""
from __future__ import annotations
import argparse
import ctypes as C
import json
from pathlib import Path
import socket
import struct
import sys
import time
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / 'tools'))
import sdk_oracle as oracle  # noqa: E402
import capture_io as cio  # noqa: E402
from localcamhub_app.cameras.hikvision import camera_native as native  # noqa: E402
from localcamhub_app.cameras.hikvision import camera_native_auth_sdk as auth_sdk  # noqa: E402
from localcamhub_app.cameras.hikvision import camera_native_session_v2 as v2  # noqa: E402

FIXTURE = ROOT / 'tests' / 'fixtures' / 'test_session_lifetime_sdk_fixtures.json'
I32, U32 = C.c_int32, C.c_uint32
SYNTHETIC_HOST = '192.0.2.77'
TIME_GET, ALIVE, LOGOUT, LOGIN = 0x20500, 0x10200, 0x10100, 0x10000
# GetDVRConfig identifiers used only to make the SDK emit control requests (wire word in reply).
CONFIGS = (118, 100, 1040, 1002, 3203)
_CONNECT = socket.create_connection


class TimedLogin(oracle.SyntheticLogin):
    """Synthetic login: 64-character salt, tick second of the second reply, optional rotating ids.

    The salt is 64 non-NUL characters: with a shorter or NUL-padded salt the SDK sends a
    different second proof value than camera_native (measured; both log in to real
    cameras, so their salts give the same proof)."""
    SALT = b'5a' * 32

    def __init__(self, rotate=False, **kwargs):
        super().__init__(**kwargs); self.rotate = rotate; self.logins = 0; self.tick = None

    def reply(self, step, packet):
        if step == 0:
            return super().reply(step, packet)[:16 + 128] + self.SALT
        self.logins += 1
        if self.rotate:
            self.session_id = bytes((0x10, 0x20, 0x30, self.logins))
        data = super().reply(step, packet); self.tick = v2.tick_seconds(); return data


class Bench:
    def __init__(self, sdk_dir):
        self.sdk = oracle.Sdk.load(sdk_dir)
        self.get = self.sdk.fn('NET_DVR_GetDVRConfig', [I32, U32, I32, C.c_void_p, U32, C.POINTER(U32)], I32)
        self.alive = self.sdk.fn('NET_DVR_TestDVRAlive', [I32], I32)

    def sdk_get(self, uid, config=118):
        buffer = C.create_string_buffer(65536); returned = U32()
        ok = self.get(uid, config, 1, buffer, 65536, C.byref(returned))
        return bool(ok), self.sdk.last_error()

    # -- idle ---------------------------------------------------------------------
    def idle(self, seconds):
        """Requests the SDK sends by itself while the caller stays idle (times from login)."""
        with oracle.FakeDevice() as device:
            with self.sdk.login(device) as uid:
                start = time.monotonic(); device.take(); time.sleep(seconds)
                with device.lock:
                    seen = [(round(t - start), c) for t, c, _ in device.requests]
            time.sleep(.3); after = device.commands()[len(seen):]
        return {'idle_seconds': seconds, 'commands_while_idle': [hex(c) for _, c in seen],
                'seconds_after_login': [t for t, _ in seen], 'after_logout_call': [hex(c) for c in after]}

    # -- formula ------------------------------------------------------------------
    def _formula_run(self, challenge, base, session_id, delays, alive_words):
        login = TimedLogin(challenge=challenge, first_word=base, session_id=session_id)
        words = list(alive_words); sent = []

        def alive_reply(packet, device):
            word = words.pop(0) if words else 0; sent.append(word); return oracle.frame(word, 1)
        rows = []
        with oracle.FakeDevice(handlers={ALIVE: alive_reply}, login=login, default=oracle.frame(0, 23)) as device:
            with self.sdk.login(device) as uid:
                start = time.monotonic()
                for delay in delays:
                    while time.monotonic() - start < delay:
                        time.sleep(.01)
                    before = v2.tick_seconds()
                    for config in CONFIGS:
                        self.sdk_get(uid, config)
                    self.alive(uid); self.sdk_get(uid, 118); after = v2.tick_seconds()
                    for packet in device.take():
                        if struct.unpack_from('!I', packet, 12)[0] != LOGIN:
                            rows.append((packet, before - login.tick, after - login.tick))
            time.sleep(.2)
            for packet in device.take(LOGOUT):
                rows.append((packet, None, None))
        return rows, sent

    def formula(self):
        """Residual of sdk_auth_word over every request; the seed follows the alive replies sent."""
        cases = [(b'0123456789abcdef', 0x5A5A0001, b'\1\2\3\4', (0, 1.2), (1, 2)),
                 (b'fedcba9876543210', 0, b'\0\0\0\0', (0, 2.5), (0x3039, 0)),
                 (b'ABCDEFGHIJKLMNOPQRSTUVWX', 0xFFFFFFFF, b'\x9a\xbc\xde\xf0', (0,), (0x80000000,)),
                 (b'0123456789abcdef', 0x12345678, b'\0\0\0\0', (0, 1.5), (0x5A5A0001, 200)),
                 (b'0123456789abcdef', 7, b'\x81\x02\x03\x04', (0,), (0,)),
                 (b'fedcba9876543210', 0x5A5A0001, b'\xff\xff\xff\xff', (0,), (5,))]
        matched = mismatched = 0; samples = []; families = set(); commands = set()
        for challenge, base, session_id, delays, alive_words in cases:
            rows, sent = self._formula_run(challenge, base, session_id, delays, alive_words)
            seed = 0; alive_index = 0
            for packet, low, high in rows:
                command = struct.unpack_from('!I', packet, 12)[0]; auth = struct.unpack_from('!I', packet, 8)[0]
                mac = packet[24:30]; families.add(hex(struct.unpack_from('!I', packet, 4)[0])); commands.add(hex(command))
                window = range(max(0, low), high + 1) if low is not None else range(0, 30)
                hit = next((e for e in window if auth_sdk.sdk_auth_word(packet[20:24], command, challenge, mac, base, e, seed) == auth), None)
                if hit is None:
                    mismatched += 1
                else:
                    matched += 1
                    if packet[20:24] == b'\0\0\0\0':
                        samples.append({'challenge': challenge.hex(), 'base': base, 'session_id': '00000000', 'command': command,
                                        'elapsed': hit, 'seed': seed, 'auth': auth})
                if command == ALIVE:
                    seed = sent[alive_index]; alive_index += 1
        return {'matched': matched, 'mismatched': mismatched, 'families': sorted(families), 'commands': sorted(commands),
                'samples_null_session': samples}

    # -- SessionV2 on the same fake device ----------------------------------------------
    @staticmethod
    def _redirect(device):
        def connect(address, timeout=None, *args, **kwargs):
            if tuple(address) != (SYNTHETIC_HOST, 8000):
                raise AssertionError('Only the synthetic host is redirected to the bench.')
            return _CONNECT((oracle.LOOPBACK, device.port), timeout)
        return patch.object(native.socket, 'create_connection', connect)

    @staticmethod
    def _v2(**kwargs):
        session = v2.SessionV2({'host': SYNTHETIC_HOST, 'username': 'synthetic', 'password': 'synthetic-only'}, **kwargs)
        return session

    def identity(self):
        result = {}
        for attempt in range(4):
            login = TimedLogin()
            with oracle.FakeDevice(login=login, default=oracle.ACK) as device, self._redirect(device):
                with self.sdk.login(device) as uid:
                    session = self._v2(); session.login(); session.deadline = float('inf')
                    logins = device.take(LOGIN); device.take(); self.sdk_get(uid, 118); self.alive(uid)
                    sdk_get, sdk_alive = device.take(TIME_GET)[0], device.take(ALIVE)[0]
                    mine_get = session.command(TIME_GET, sdk_get[32:]); mine_alive = session.command(ALIVE)
                    with session.wire() as wire:
                        wire.send(mine_alive); wire.frame()
                    # Both alive replies carried word 1 (the ACK): the next requests use seed 1.
                    self.sdk_get(uid, 118); sdk_seeded = device.take(TIME_GET)[0]
                    mine_seeded = session.command(TIME_GET, sdk_seeded[32:]); seeded_with = session.auth_seed
                session.close(); time.sleep(.3)
                logouts = device.take(LOGOUT)
            sdk_login, mine_login = logins[0:2], logins[2:4]
            if len(logins) != 4 or len(logouts) != 2:
                result['error'] = 'unexpected packet count'; break
            same = {
                'login1_except_rsa_key': sdk_login[0][:84] == mine_login[0][:84] and len(sdk_login[0]) == len(mine_login[0]),
                'login1_prefix_0101': sdk_login[0][16:24].hex() == '05013d4b00000101',
                'login2_proof': sdk_login[1] == mine_login[1],
                'mac_login_equals_header_24_30': sdk_login[0][28:34] == sdk_get[24:30],
                'mac_selected_like_sdk': session.mac == sdk_get[24:30],
                'time_get_packet': sdk_get == mine_get, 'alive_packet': sdk_alive == mine_alive,
                'time_get_after_alive_seed': sdk_seeded == mine_seeded and seeded_with == 1,
                'logout_packet': logouts[0][:8] == logouts[1][:8] and logouts[0][12:] == logouts[1][12:],
                'logout_auth_within_one_second': abs(struct.unpack_from('!I', logouts[0], 8)[0] - struct.unpack_from('!I', logouts[1], 8)[0]) <= 1}
            result = same
            if all(same.values()):
                break  # a tick boundary between the two logins can shift one auth word by one: retry
        result['attempts'] = attempt + 1
        return result

    # -- relogin -----------------------------------------------------------------------
    @staticmethod
    def _handler(status, mode):
        state = {'n': 0}

        def handle(packet, device):
            state['n'] += 1
            if mode == 'always' or state['n'] == 1:
                return oracle.frame(0, status)
            return oracle.frame(0, 1, struct.pack('!6I', 2026, 11, 27, 10, 0, 0))
        return handle

    @staticmethod
    def _sequence(device):
        out = []
        for packet in device.take():
            command = struct.unpack_from('!I', packet, 12)[0]
            out.append('login' if command == LOGIN else '%#x@%s' % (command, packet[20:24].hex()))
        return [item for index, item in enumerate(out) if not (item == 'login' and index and out[index - 1] == 'login')]

    def relogin(self):
        result = {}
        for status in (151, 30, 34):
            for mode in ('once', 'always'):
                outcome = {}
                with oracle.FakeDevice(handlers={TIME_GET: self._handler(status, mode)}, login=TimedLogin(rotate=True)) as device:
                    with self.sdk.login(device) as uid:
                        ok, error = self.sdk_get(uid)
                    time.sleep(.3); outcome['sdk'] = {'ok': ok, 'error': error, 'sequence': self._sequence(device)}
                with oracle.FakeDevice(handlers={TIME_GET: self._handler(status, mode)}, login=TimedLogin(rotate=True)) as device, self._redirect(device):
                    session = self._v2(); session.login(); session.deadline = float('inf')
                    try:
                        with session.wire() as wire:
                            wire.send(session.command(TIME_GET, b'\0\0\0\1')); reply_status = wire.frame()[1]
                    except native.NativeError as error:
                        reply_status = type(error).__name__
                    session.close(); time.sleep(.3)
                    outcome['native'] = {'status': reply_status, 'sequence': self._sequence(device)}
                outcome['same_sequence'] = [s.split('@')[0] for s in outcome['sdk']['sequence']] == [s.split('@')[0] for s in outcome['native']['sequence']] \
                    and [s.split('@')[-1] for s in outcome['sdk']['sequence']] == [s.split('@')[-1] for s in outcome['native']['sequence']]
                result['%d_%s' % (status, mode)] = outcome
        for status in (151, 2):
            with oracle.FakeDevice(handlers={ALIVE: lambda p, d, s=status: oracle.frame(0, s)}, login=TimedLogin(rotate=True)) as device:
                with self.sdk.login(device) as uid:
                    device.take(); ok = bool(self.alive(uid)); error = self.sdk.last_error(); time.sleep(.2)
                    sequence = self._sequence(device)
            with oracle.FakeDevice(handlers={ALIVE: lambda p, d, s=status: oracle.frame(0, s)}, login=TimedLogin(rotate=True)) as device, self._redirect(device):
                session = self._v2(); session.login(); session.deadline = float('inf'); device.take()
                with session.wire() as wire:
                    wire.send(session.command(ALIVE)); reply_status = wire.frame()[1]
                time.sleep(.2); native_sequence = self._sequence(device); session.close()
            result['alive_%d' % status] = {'sdk': {'ok': ok, 'error': error, 'sequence': sequence},
                                           'native': {'status': reply_status, 'sequence': native_sequence},
                                           'same_sequence': sequence == native_sequence and ok == (reply_status == 1)}
        with oracle.FakeDevice(handlers={LOGOUT: lambda p, d: oracle.frame(0, 151)}, login=TimedLogin(rotate=True)) as device:
            with self.sdk.login(device):
                device.take()
            time.sleep(.3); result['logout_151'] = {'sdk': {'sequence': self._sequence(device)}}
        return result

    def run(self, idle_seconds):
        data = {'source': 'original HCNetSDK, loopback fake device only, synthetic values; client MAC never stored',
                'dll_sha256': self.sdk.dll_sha256, 'captured_utc': time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())}
        data['idle'] = self.idle(idle_seconds)
        data['formula'] = self.formula()
        data['identity'] = self.identity()
        data['relogin'] = self.relogin()
        self.sdk.cleanup()
        return data


def build_parser():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument('--sdk-dir', required=True)
    parser.add_argument('--idle', type=float, default=250)
    parser.add_argument('--output', default=str(FIXTURE))
    return parser


def _capture_main(argv=None):
    args = build_parser().parse_args(argv)
    data = Bench(args.sdk_dir).run(args.idle)
    cio.write_json_atomic(args.output, data, indent=1, sort_keys=True)
    print(json.dumps({k: data[k] for k in ('idle', 'identity')}, indent=1))
    print('formula', data['formula']['matched'], 'matched', data['formula']['mismatched'], 'mismatched')
    print('relogin same sequence', {k: v.get('same_sequence') for k, v in data['relogin'].items()})
    print('written', args.output)
    return 0



def main(argv=None):
    try:
        return _capture_main(argv)
    except oracle.LoginUnavailable as error:  # nothing has been written yet
        return cio.login_failed(error)


if __name__ == '__main__':
    raise SystemExit(main())
