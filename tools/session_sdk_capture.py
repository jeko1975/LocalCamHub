# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Owner-run capture of the original SDK session family on a loopback fake device.

NOT part of the runtime package and never imported by it. Uses tools/sdk_oracle.py
(synthetic login, 127.0.0.1 only) and records into test_session_sdk_fixtures.json:

* how NET_DVR_Login_V40 / Login_V30 / Login fill their device-info structures from
  the 252-byte second login reply: the reply body carries byte value == offset (and
  a second run 0xFF - offset), the output buffer is pre-filled with a sentinel, so
  every written byte maps back to its source offset without naming fields;
* the asynchronous Login_V40 callback arguments;
* the wire packets of Logout / Logout_V30 / TestDVRAlive and TestDVRAlive's result
  for a positive ACK, a rejected status and a closed connection;
* NET_DVR_SDKChannelToISAPI results for the synthetic channel layout;
* the first packet NET_DVR_ActivateDevice sends (synthetic password, loopback only;
  never pointed at a camera).

All values are synthetic. No camera is contacted.

    python tools/session_sdk_capture.py --sdk-dir <folder with HCNetSDK.dll>
"""
from __future__ import annotations
import argparse
import ctypes as C
import json
from pathlib import Path
import struct
import sys
import threading
import time

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / 'tools'))
import sdk_oracle as oracle  # noqa: E402
import capture_io as cio  # noqa: E402
from localcamhub_app.cameras import sd_recordings_sdk as reference  # noqa: E402

FIXTURE = ROOT / 'tests' / 'fixtures' / 'test_session_sdk_fixtures.json'
I32, U32, U16, P = C.c_int32, C.c_uint32, C.c_uint16, C.c_void_p
SENTINEL = 0xA5
OUT_SIZE = 1024
LOGIN_CALLBACK = C.WINFUNCTYPE(None, I32, U32, P, P)


def pattern(kind, offset):
    """Byte value at ``offset`` of a synthetic second-reply body."""
    if kind == 'identity':
        return offset & 0xFF
    return (255 - offset) & 0xFF if kind == 'complement' else (offset * 7 + 13) & 0xFF


class PatternLogin(oracle.SyntheticLogin):
    """Second reply body following ``pattern`` (session id fixed, ``overrides`` applied)."""
    def __init__(self, kind='complement', returned=oracle.SyntheticLogin.SECOND_RETURNED, overrides=None, zero=False):
        super().__init__(); self.kind = kind; self.returned = returned; self.overrides = dict(overrides or {}); self.zero = zero

    def body(self):
        if self.zero:
            data = bytearray(self.info_size); data[53] = 1; data[54] = 1
        else:
            data = bytearray(pattern(self.kind, i) for i in range(self.info_size))
        data[:4] = b'"3D'  # session id stays nonzero
        for offset, value in self.overrides.items():
            data[offset] = value
        return bytes(data)

    def reply(self, step, packet):
        if step == 0:
            return super().reply(step, packet)
        return oracle.frame(self.seed, 1, self.body(), self.returned)


class ActivateCfg(C.Structure):
    _fields_ = [('size', U32), ('password', C.c_char * 16), ('login_mode', C.c_uint8), ('https', C.c_uint8), ('reserved', C.c_uint8 * 106)]


def written(raw):
    """Map of output offset -> byte for every byte the SDK changed."""
    return {i: b for i, b in enumerate(raw) if b != SENTINEL}


def source_map(runs, overrides):
    """Output offset -> source body offset when both patterns agree, else the raw bytes."""
    first, second = runs
    out = {}
    for offset in sorted(set(first) | set(second)):
        a, b = first.get(offset, SENTINEL), second.get(offset, SENTINEL)
        source = 255 - a
        if 4 <= source < 252 and source not in overrides and pattern('mul', source) == b:
            out[str(offset)] = {'from': source}
        elif a == b:
            out[str(offset)] = {'const': a}
        else:
            out[str(offset)] = {'complement': a, 'mul': b}
    return out


class Capture:
    def __init__(self, sdk_dir):
        self.sdk = oracle.Sdk.load(sdk_dir)
        f = self.sdk.fn
        self.login_v40 = f('NET_DVR_Login_V40', [P, P], I32)
        self.login_v30 = f('NET_DVR_Login_V30', [C.c_char_p, U16, C.c_char_p, C.c_char_p, P], I32)
        self.login_v1 = f('NET_DVR_Login', [C.c_char_p, U16, C.c_char_p, C.c_char_p, P], I32)
        self.logout = f('NET_DVR_Logout', [I32], I32)
        self.logout_v30 = f('NET_DVR_Logout_V30', [I32], I32)
        self.alive = f('NET_DVR_TestDVRAlive', [I32], I32)

    def last(self):
        return self.sdk.last_error()

    def _login_info(self, api, kind, overrides=None):
        with oracle.FakeDevice(login=PatternLogin(kind, overrides=overrides)) as device:
            out = (C.c_ubyte * OUT_SIZE)(*([SENTINEL] * OUT_SIZE))
            if api == 'V40':
                login = reference.Login(); login.address = b'127.0.0.1'; login.port = device.port
                login.username = b'synthetic'; login.password = b'synthetic-only'
                uid = self.login_v40(C.byref(login), out)
            elif api == 'V30':
                uid = self.login_v30(b'127.0.0.1', device.port, b'synthetic', b'synthetic-only', out)
            else:
                uid = self.login_v1(b'127.0.0.1', device.port, b'synthetic', b'synthetic-only', out)
            error = self.last()
            if uid >= 0:
                self.logout(uid)
            time.sleep(.1)
            commands = sorted({hex(c) for c in device.commands()})
        return uid, error, written(bytes(out)), commands

    def _attempt(self, login):
        with oracle.FakeDevice(login=login) as device:
            info = reference.Login(); info.address = b'127.0.0.1'; info.port = device.port
            info.username = b'synthetic'; info.password = b'synthetic-only'
            uid = self.login_v40(C.byref(info), C.create_string_buffer(OUT_SIZE)); error = self.last()
            if uid >= 0:
                self.logout(uid)
        return {'login_ok': uid >= 0, 'error': error}

    def refusing_bytes(self):
        """Second-reply body offsets whose pattern value alone makes the SDK refuse the login."""
        found = {}
        for kind in ('identity', 'complement', 'mul'):
            for offset in range(4, oracle.SyntheticLogin.INFO_SIZE):
                if offset in (53, 54):
                    continue
                outcome = self._attempt(PatternLogin(zero=True, overrides={offset: pattern(kind, offset)}))
                if not outcome['login_ok']:
                    found.setdefault(str(offset), {})[str(pattern(kind, offset))] = outcome['error']
        bits = {}
        for offset in map(int, found):
            bits[str(offset)] = {str(v): self._attempt(PatternLogin(zero=True, overrides={offset: v})) for v in (1, 2, 4, 8, 16, 32, 64, 128, 255)}
        return found, bits

    def v40_bytes(self, overrides):
        with oracle.FakeDevice(login=PatternLogin(zero=True, overrides=overrides)) as device:
            info = reference.Login(); info.address = b'127.0.0.1'; info.port = device.port
            info.username = b'synthetic'; info.password = b'synthetic-only'
            out = (C.c_ubyte * OUT_SIZE)(*([SENTINEL] * OUT_SIZE))
            uid = self.login_v40(C.byref(info), out)
            if uid >= 0:
                self.logout(uid)
        return bytes(out) if uid >= 0 else None

    def derived(self, targets):
        """For output bytes not copied 1:1: which single source bit sets which output value."""
        base = self.v40_bytes({})
        result = {str(t): {'zero_body_value': base[t]} for t in targets}
        for offset in range(4, oracle.SyntheticLogin.INFO_SIZE):
            if offset in (53, 54):
                continue
            out = self.v40_bytes({offset: 0xFF})
            if out is None:
                continue
            for target in targets:
                if out[target] != base[target]:
                    bits = {}
                    for bit in range(8):
                        value = self.v40_bytes({offset: 1 << bit})
                        bits[str(1 << bit)] = value[target] if value else None
                    result[str(target)].setdefault('sources', {})[str(offset)] = {'0xff': out[target], 'bits': bits}
        return result

    def device_info(self, overrides):
        result = {}
        for api in ('V40', 'V30', 'V1'):
            uid, error, first, commands = self._login_info(api, 'complement', overrides)
            uid2, error2, second, _ = self._login_info(api, 'mul', overrides)
            result[api] = {'login_ok': uid >= 0 and uid2 >= 0, 'error': [error, error2], 'commands': commands,
                           'written_upto': (max(first) + 1) if first else 0, 'map': source_map((first, second), overrides)}
        return result

    def second_reply_words(self):
        """Which fourth header words of the second reply the SDK accepts."""
        out = {}
        for word in (0, 1, 0x01000000, 0x02000000, 0x03000000, 0x04000000, 0x05000000, 0x05000001, 0x05FFFFFF, 0x06000000, 0xFF000000):
            with oracle.FakeDevice(login=PatternLogin(zero=True, returned=word)) as device:
                login = reference.Login(); login.address = b'127.0.0.1'; login.port = device.port
                login.username = b'synthetic'; login.password = b'synthetic-only'
                out_buffer = C.create_string_buffer(OUT_SIZE)
                uid = self.login_v40(C.byref(login), out_buffer); error = self.last()
                if uid >= 0:
                    self.logout(uid)
            out[hex(word)] = {'login_ok': uid >= 0, 'error': error}
        return out

    def async_login(self):
        seen = []; done = threading.Event()

        def callback(uid, result, info, user):
            raw = C.string_at(info, 80) if info else b''
            seen.append({'uid': uid, 'result': result, 'info_serial_head': raw[:8].hex(), 'user_is_ours': user == 1234})
            done.set()
        keep = LOGIN_CALLBACK(callback)
        with oracle.FakeDevice(login=PatternLogin(zero=True)) as device:
            login = reference.Login(); login.address = b'127.0.0.1'; login.port = device.port
            login.username = b'synthetic'; login.password = b'synthetic-only'
            login.callback = C.cast(keep, P); login.user = 1234; login.asynchronous = 1
            out = C.create_string_buffer(OUT_SIZE)
            uid = self.login_v40(C.byref(login), out); error = self.last()
            done.wait(10)
            if seen and seen[0]['uid'] >= 0:
                self.logout(seen[0]['uid'])
        return {'immediate_uid': uid, 'immediate_error': error, 'callbacks': seen}

    def wire(self):
        result = {}
        handlers = {}
        with oracle.FakeDevice(handlers=handlers) as device, self.sdk.login(device) as uid:
            device.take()
            ok = self.alive(uid); error = self.last()
            time.sleep(.2); packets = device.take()
            result['TestDVRAlive_ack'] = {'result': ok, 'error': error, 'packets': [describe(p) for p in packets]}
            command = struct.unpack_from('!I', packets[0], 12)[0] if packets else None
            for label, reply in (('status2', oracle.frame(0, 2)), ('status0', oracle.frame(0, 0)), ('close', None)):
                if command is None:
                    break
                device.handlers[command] = (lambda r: (lambda packet, dev: r))(reply)
                ok = self.alive(uid); error = self.last(); time.sleep(.2); device.take()
                result['TestDVRAlive_' + label] = {'result': ok, 'error': error}
            device.handlers.clear()
            channel = self.sdk.fn('NET_DVR_SDKChannelToISAPI', [I32, I32, I32], I32)
            result['SDKChannelToISAPI'] = {'%d,%d' % (c, d): [channel(uid, c, d), self.last()] for c in (0, 1, 2, 3, 32, 33, 64) for d in (0, 1)}
        result['SDKChannelToISAPI_invalid_user'] = [self.sdk.fn('NET_DVR_SDKChannelToISAPI', [I32, I32, I32], I32)(999, 1, 1), self.last()]
        for name, fn in (('Logout', self.logout), ('Logout_V30', self.logout_v30)):
            with oracle.FakeDevice() as device:
                login = reference.Login(); login.address = b'127.0.0.1'; login.port = device.port
                login.username = b'synthetic'; login.password = b'synthetic-only'
                uid = self.login_v40(C.byref(login), C.create_string_buffer(OUT_SIZE))
                device.take()
                ok = fn(uid); error = self.last(); time.sleep(.3)
                again = fn(uid); again_error = self.last()
                result[name] = {'result': ok, 'error': error, 'packets': [describe(p) for p in device.take()],
                                'second_call': [again, again_error]}
        return result

    def activate(self):
        cfg = ActivateCfg(); cfg.size = C.sizeof(ActivateCfg); cfg.password = b'Synthetic-Only-1'[:15]
        fn = self.sdk.fn('NET_DVR_ActivateDevice', [C.c_char_p, U16, P], I32)
        result = {'struct_size': C.sizeof(ActivateCfg)}
        for label, reply in (('ack', oracle.ACK), ('status2', oracle.frame(0, 2))):
            with oracle.FakeDevice(default=reply) as device:
                ok = fn(b'127.0.0.1', device.port, C.byref(cfg)); error = self.last(); time.sleep(.2)
                packets = device.take()
            # Only sizes, family, command and the fixed prefix: the body holds key material.
            # Only sizes, command and the first 12 tail bytes: the rest is SDK key material.
            result[label] = {'result': ok, 'error': error, 'packets': [describe(p, tail_bytes=12) for p in packets]}
        return result

    def run(self):
        data = {'source': 'original HCNetSDK, loopback fake device only, synthetic values', 'dll_sha256': self.sdk.dll_sha256,
                'second_login_reply': {'body_size': oracle.SyntheticLogin.INFO_SIZE, 'session_id': '11223344'}}
        refusing, bits = self.refusing_bytes()
        data['refusing_second_reply_bytes'] = refusing; data['refusing_byte_bits'] = bits
        # Refusing offsets are pinned to zero in the mapping runs.
        data['device_info'] = self.device_info({int(offset): 0 for offset in refusing})
        derived = sorted({int(o) for api in data['device_info'].values() for o, entry in api['map'].items() if 'complement' in entry})
        data['derived_v40_bytes'] = self.derived(derived)
        data['second_reply_fourth_word'] = self.second_reply_words()
        data['async_login'] = self.async_login()
        data['wire'] = self.wire()
        data['activate'] = self.activate()
        self.sdk.cleanup()
        return data


def describe(packet, tail_bytes=256):
    fields = oracle.request_fields(packet)
    return {'size': fields['size'], 'family': hex(fields['family']), 'command': hex(fields['command']),
            # Header bytes 24:30 carry this machine's MAC with the SDK's login form: never stored.
            'session_id': fields['session_id'], 'bytes24_30_nonzero': packet[24:30] != bytes(6),
            'channel_be16': fields['channel_be16'], 'tail_hex':fields['tail'][:tail_bytes].hex() if tail_bytes else None, 'tail_len': len(fields['tail'])}


def build_parser():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument('--sdk-dir', required=True)
    parser.add_argument('--output', default=str(FIXTURE))
    return parser


def _capture_main(argv=None):
    args = build_parser().parse_args(argv)
    data = Capture(args.sdk_dir).run()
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
