# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Owner-run capture of the original SDK's local runtime behaviour (no device involved).

NOT part of the runtime package and never imported by it. It loads the licensed
HCNetSDK from a folder OUTSIDE the repository and records, into
test_runtime_sdk_fixtures.json (tests/fixtures/):

* version words (GetSDKVersion / GetSDKBuildVersion);
* NET_DVR_GetErrorMsg text for every error code the SDK can be driven to report;
  the error is produced by a loopback fake device (tools/sdk_oracle.FakeDevice)
  answering the first login packet with a chosen status word, so the capture also
  records the SDK's device-status -> NET_DVR_GetLastError mapping for login;
* GetLastError after calls with invalid handles / parameters, before and after
  Cleanup;
* return value and error of the setters for boundary inputs;
* written size and default bytes of GetSDKLocalCfg / GetSDKLocalConfig (buffer
  pre-filled with a sentinel), GetSDKState / GetSDKAbility counters.

Local IP addresses, CPU flags and paths are machine specific: only their shape is
kept (counts, sizes), never the values. No camera is contacted: the SDK only
connects to 127.0.0.1 served by FakeDevice.

    python tools/runtime_sdk_capture.py --sdk-dir <folder with HCNetSDK.dll> [--max-status 1100]
"""
from __future__ import annotations
import argparse
import ctypes as C
import hashlib
import json
from pathlib import Path
import struct
import sys
import tempfile
import time

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / 'tools'))
import sdk_oracle as oracle  # noqa: E402
import capture_io as cio  # noqa: E402

FIXTURE = ROOT / 'tests' / 'fixtures' / 'test_runtime_sdk_fixtures.json'
I32, U32, P = C.c_int32, C.c_uint32, C.c_void_p
SENTINEL = 0xA5
# Status ranges tried on the first login reply. Every code below the first bound and
# the listed higher ranges (documented NET_DVR / NET_ERR blocks) are swept.
EXTRA_RANGES = ((1100, 1200), (1500, 1600), (2000, 2100), (3000, 3100), (3500, 3600), (4000, 4100),
                (5000, 5100), (6000, 6100), (7000, 7100), (8000, 8100), (9000, 9100), (10000, 10100),
                (11000, 11100), (12000, 12100), (13000, 13100), (14000, 14100), (15000, 15100),
                (17000, 17100), (20000, 20100), (21000, 21100), (23000, 23100), (25000, 25100))

# First-reply status words that crash HCNetSDK V6.1.9.4 inside NET_DVR_Login_V40
# (access violation, measured 2026-11-27); never sent again.
CRASHING_STATUSES = frozenset({39})


class _Silent(oracle.SyntheticLogin):
    def reply(self, step, packet):
        time.sleep(6); return b''


class _Close:
    def reply(self, step, packet):
        raise ConnectionAbortedError('fake peer closes')


class _NullSession(oracle.SyntheticLogin):
    def reply(self, step, packet):
        data = super().reply(step, packet)
        return data if step == 0 else data[:16] + bytes(4) + data[20:]


class StatusLogin(oracle.SyntheticLogin):
    """First login reply (and any repeated first packet) carries ``status``."""
    def __init__(self, status):
        super().__init__(); self.status = status

    def reply(self, step, packet):
        if len(packet) > 200:  # first packet: carries the client RSA public key
            reply = super().reply(0, packet)
            return reply[:8] + struct.pack('!I', self.status) + reply[12:]
        return super().reply(1, packet)


UNKNOWN = 'Unknown Error'


def ranges(values):
    out = []
    for value in values:
        if out and out[-1][1] == value - 1:
            out[-1][1] = value
        else:
            out.append([value, value])
    return out


def written(buffer, size):
    raw = bytes(buffer)[:size]
    end = len(raw)
    while end and raw[end - 1] == SENTINEL:
        end -= 1
    return raw[:end]


class Capture:
    def __init__(self, sdk_dir):
        self.sdk = oracle.Sdk.load(sdk_dir)
        f = self.sdk.fn
        self.last = f('NET_DVR_GetLastError', [], U32)
        self.msg = f('NET_DVR_GetErrorMsg', [C.POINTER(C.c_long)], C.c_char_p)
        self.login = f('NET_DVR_Login_V40', [P, P], I32)
        self.logout = f('NET_DVR_Logout', [I32], I32)

    def message(self):
        number = C.c_long(-1)
        text = self.msg(C.byref(number))
        return number.value, (text or b'').decode('latin-1')

    def status_login(self, status):
        from localcamhub_app.cameras import sd_recordings_sdk as reference
        with oracle.FakeDevice(login=StatusLogin(status)) as device:
            login = reference.Login(); login.address = b'127.0.0.1'; login.port = device.port
            login.username = b'synthetic'; login.password = b'synthetic-only'
            info = C.create_string_buffer(1024)
            uid = self.login(C.byref(login), info)
            error = int(self.last()); number, text = self.message()
            if uid >= 0:
                self.logout(uid)
        return uid, error, number, text

    def sweep(self, max_status):
        mapping, messages, accepted = {}, {}, []
        statuses = list(range(0, max_status)) + [s for a, b in EXTRA_RANGES for s in range(a, b)]
        for status in statuses:
            if status in CRASHING_STATUSES:
                continue
            uid, error, number, text = self.status_login(status)
            if uid >= 0:
                accepted.append(status); continue
            if error != status:
                mapping[str(status)] = error
            if number == error:
                messages.setdefault(str(error), text)
        unknown = sorted(int(code) for code, text in messages.items() if text == UNKNOWN)
        known = {code: text for code, text in messages.items() if text != UNKNOWN}
        return {'statuses_tried': [[0, max_status]] + [list(r) for r in EXTRA_RANGES],
                'skipped_crashing_statuses': sorted(CRASHING_STATUSES), 'accepted_statuses': accepted, 'status_to_error_non_identity': mapping,
                'messages': known, 'unknown_error_text': UNKNOWN, 'unknown_error_code_ranges': ranges(unknown)}

    def call(self, name, argtypes, restype, *args):
        if not hasattr(self.sdk.lib, name):
            return {'exported': False}
        result = self.sdk.fn(name, argtypes, restype)(*args)
        return {'exported': True, 'result': int(result) if isinstance(result, int) else result, 'error': int(self.last())}

    def setters(self):
        out = {}
        for a, b in ((0, 0), (1, 1), (299, 1), (300, 1), (3000, 1), (5000, 3), (75000, 1), (75001, 1), (0xFFFFFFFF, 1), (3000, 0), (3000, 255)):
            out['SetConnectTime(%d,%d)' % (a, b)] = self.call('NET_DVR_SetConnectTime', [U32, U32], I32, a, b)
        for a in (0, 1, 2999, 3000, 5000, 0xFFFFFFFF):
            out['SetRecvTimeOut(%d)' % a] = self.call('NET_DVR_SetRecvTimeOut', [U32], I32, a)
        for a, b in ((0, 1), (1, 1), (10000, 1), (30000, 1), (30000, 0), (0xFFFFFFFF, 1)):
            out['SetReconnect(%d,%d)' % (a, b)] = self.call('NET_DVR_SetReconnect', [U32, I32], I32, a, b)
        for a in (0, 1, 2, 99):
            out['SetCapturePictureMode(%d)' % a] = self.call('NET_DVR_SetCapturePictureMode', [U32], I32, a)
        for a in (0, 1, 2, 99):
            out['SetNetworkEnvironment(%d)' % a] = self.call('NET_DVR_SetNetworkEnvironment', [U32], I32, a)
        for a, b in ((0, 0), (1, 0), (0, 1)):
            out['EnableRelogon(%d,%d)' % (a, b)] = self.call('NET_DVR_EnableRelogon', [I32, U32], I32, a, b)
        for a in (0, 1):
            out['SetLogPrint(%d)' % a] = self.call('NET_DVR_SetLogPrint', [I32], I32, a)
        out['SetExceptionCallBack_V30(NULL)'] = self.call('NET_DVR_SetExceptionCallBack_V30', [U32, P, P, P], I32, 0, None, None, None)
        for a in (0, 1, 2, 3, 4, 5, 99):
            with tempfile.TemporaryDirectory() as folder:
                out['SetLogToFile(%d,dir,0)' % a] = self.call('NET_DVR_SetLogToFile', [U32, C.c_char_p, I32], I32, a, (folder + '\\').encode('mbcs'), 0)
                self.sdk.fn('NET_DVR_SetLogToFile', [U32, C.c_char_p, I32], I32)(0, None, 0)
        out['SetLogToFile(3,NULL,0)'] = self.call('NET_DVR_SetLogToFile', [U32, C.c_char_p, I32], I32, 3, None, 0)
        self.sdk.fn('NET_DVR_SetLogToFile', [U32, C.c_char_p, I32], I32)(0, None, 0)
        for a, b in ((0, 0), (0, 1), (15, 0), (16, 0), (99, 1)):
            out['SetValidIP(%d,%d)' % (a, b)] = self.call('NET_DVR_SetValidIP', [U32, I32], I32, a, b)
            out['SetValidIPv6(%d,%d)' % (a, b)] = self.call('NET_DVR_SetValidIPv6', [U32, I32], I32, a, b)
        # Restore the bench defaults.
        self.sdk.fn('NET_DVR_SetValidIP', [U32, I32], I32)(0, 0)
        self.sdk.fn('NET_DVR_SetConnectTime', [U32, U32], I32)(3000, 1)
        self.sdk.fn('NET_DVR_SetRecvTimeOut', [U32], I32)(3000)
        return out

    def local_cfg(self):
        out = {}
        get = self.sdk.fn('NET_DVR_GetSDKLocalCfg', [I32, P], I32)
        for kind in range(0, 40):
            buffer = (C.c_ubyte * 65536)(*([SENTINEL] * 65536))
            ok = get(kind, buffer); error = int(self.last())
            data = written(buffer, 65536) if ok else b''
            out[str(kind)] = {'result': int(ok), 'error': error, 'written_upto': len(data), 'head_hex': self.redact(data[:64])}
        buffer = (C.c_ubyte * 65536)(*([SENTINEL] * 65536))
        ok = self.sdk.fn('NET_DVR_GetSDKLocalConfig', [P], I32)(buffer); error = int(self.last())
        data = written(buffer, 65536) if ok else b''
        out['GetSDKLocalConfig'] = {'result': int(ok), 'error': error, 'written_upto': len(data), 'head_hex': data[:64].hex()}
        return out

    def redact(self, data):
        # Paths of this machine (the SDK folder set by SetSDKInitCfg) never reach the fixture.
        folder = str(self.sdk.folder).replace('\\', '/').encode('mbcs', 'replace').lower()
        text = data.replace(b'\\', b'/').lower()
        if folder[:12] in text or b':/' in text:
            return 'redacted-local-path'
        return data.hex()

    def counters(self, label):
        out = {}
        for name in ('NET_DVR_GetSDKState', 'NET_DVR_GetSDKAbility'):
            buffer = (C.c_uint32 * 64)(*([0xA5A5A5A5] * 64))
            ok = self.sdk.fn(name, [P], I32)(buffer)
            values = list(buffer)
            end = len(values)
            while end and values[end - 1] == 0xA5A5A5A5:
                end -= 1
            out[name] = {'result': int(ok), 'error': int(self.last()), 'dwords': values[:end]}
        return {label: out}

    def login_with(self, device_or_port):
        from localcamhub_app.cameras import sd_recordings_sdk as reference
        port = device_or_port if isinstance(device_or_port, int) else device_or_port.port
        login = reference.Login(); login.address = b'127.0.0.1'; login.port = port
        login.username = b'synthetic'; login.password = b'synthetic-only'
        info = C.create_string_buffer(1024)
        started = time.monotonic(); uid = self.login(C.byref(login), info)
        error = int(self.last()); number, text = self.message()
        if uid >= 0:
            self.logout(uid)
        return {'uid_ok': uid >= 0, 'error': error, 'message': text, 'seconds_rounded': round(time.monotonic() - started)}

    def routes(self):
        """Errors reached without a status word: closed port, silent/closing peer, null session."""
        import socket
        out = {}
        probe = socket.socket(); probe.bind(('127.0.0.1', 0)); port = probe.getsockname()[1]; probe.close()
        out['closed_port'] = self.login_with(port)
        with oracle.FakeDevice(login=_Silent()) as device:
            out['silent_after_first_packet'] = self.login_with(device)
        with oracle.FakeDevice(login=_Close()) as device:
            out['close_after_first_packet'] = self.login_with(device)
        with oracle.FakeDevice(login=_NullSession()) as device:
            out['second_reply_null_session'] = self.login_with(device)
        for label, name, args in (('Logout(-1)', 'NET_DVR_Logout', (-1,)), ('TestDVRAlive(999)', 'NET_DVR_TestDVRAlive', (999,))):
            self.sdk.fn(name, [I32], I32)(*args)
            out[label] = {'error': int(self.last()), 'message': self.message()[1]}
        return out

    def invalid_handles(self):
        out = {}
        out['Logout(-1)'] = self.call('NET_DVR_Logout', [I32], I32, -1)
        out['Logout(999)'] = self.call('NET_DVR_Logout', [I32], I32, 999)
        out['Logout(0) no session'] = self.call('NET_DVR_Logout', [I32], I32, 0)
        out['Logout_V30(999)'] = self.call('NET_DVR_Logout_V30', [I32], I32, 999)
        out['TestDVRAlive(999)'] = self.call('NET_DVR_TestDVRAlive', [I32], I32, 999)
        buffer = C.create_string_buffer(4096); returned = U32()
        out['GetDVRConfig(999,1040)'] = self.call('NET_DVR_GetDVRConfig', [I32, U32, I32, P, U32, P], I32, 999, 1040, 1, buffer, 4096, C.byref(returned))
        out['GetDeviceAbility(999,9)'] = self.call('NET_DVR_GetDeviceAbility', [I32, U32, P, U32, P, U32], I32, 999, 9, None, 0, buffer, 4096)
        out['STDXMLConfig(999,NULL,NULL)'] = self.call('NET_DVR_STDXMLConfig', [I32, P, P], I32, 999, None, None)
        out['GetSDKLocalCfg(0,NULL)'] = self.call('NET_DVR_GetSDKLocalCfg', [I32, P], I32, 0, None)
        out['GetSDKState(NULL)'] = self.call('NET_DVR_GetSDKState', [P], I32, None)
        out['GetSDKAbility(NULL)'] = self.call('NET_DVR_GetSDKAbility', [P], I32, None)
        out['GetLocalIP(NULL)'] = self.call('NET_DVR_GetLocalIP', [P, P, P], I32, None, None, None)
        return out

    def local_ip_shape(self):
        out = {}
        for name in ('NET_DVR_GetLocalIP', 'NET_DVR_GetLocalIPv6'):
            table = (C.c_ubyte * 256)(*([SENTINEL] * 256)); count = U32(0xA5A5A5A5); bind = I32(-1)
            ok = self.sdk.fn(name, [P, P, P], I32)(table, C.byref(count), C.byref(bind))
            rows = [bytes(table)[i * 16:(i + 1) * 16] for i in range(16)]
            out[name] = {'result': int(ok), 'error': int(self.last()), 'valid_num_le_16': count.value <= 16,
                         'enable_bind': bind.value, 'rows_nul_terminated': all(b'\0' in r for r in rows[:min(count.value, 16)]),
                         'unused_rows_untouched_or_zero': sorted({('untouched' if r == bytes([SENTINEL]) * 16 else 'zero' if r == bytes(16) else 'other') for r in rows[min(count.value, 16):]})}
        return out

    def run(self, max_status):
        result = {'source': 'original HCNetSDK on this machine, no device (loopback fake only)',
                  'dll_sha256': self.sdk.dll_sha256, 'captured_utc': time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())}
        version = self.sdk.fn('NET_DVR_GetSDKVersion', [], U32)(); build = self.sdk.fn('NET_DVR_GetSDKBuildVersion', [], U32)()
        result['version'] = {'GetSDKVersion': version, 'GetSDKBuildVersion': build}
        self.sdk.fn('NET_DVR_Logout', [I32], I32)(-1)
        result['message_after_invalid_logout'] = self.message()
        result['is_support_exported'] = hasattr(self.sdk.lib, 'NET_DVR_IsSupport')
        result['invalid_handles'] = self.invalid_handles()
        result['local_cfg'] = self.local_cfg()
        result['counters'] = self.counters('idle')
        result['local_ip'] = self.local_ip_shape()
        result['setters'] = self.setters()
        result['error_routes'] = self.routes()
        with oracle.FakeDevice() as device, self.sdk.login(device):
            result['counters'].update(self.counters('one_login'))
            ok = self.sdk.fn('NET_DVR_GetSDKVersion', [], U32)()
            result['message_after_success'] = (int(self.last()), self.message()[1]) if ok else None
        result['counters'].update(self.counters('after_logout'))
        result['login_status_sweep'] = self.sweep(max_status)
        self.sdk.cleanup()
        result['after_cleanup'] = {
            'GetLastError_after_Cleanup': int(self.last()),
            'message_after_failed_call': None,
            'SetConnectTime(3000,1)': self.call('NET_DVR_SetConnectTime', [U32, U32], I32, 3000, 1),
            'Logout(0)': self.call('NET_DVR_Logout', [I32], I32, 0),
            'GetSDKVersion': int(self.sdk.fn('NET_DVR_GetSDKVersion', [], U32)()),
            'Cleanup again': self.call('NET_DVR_Cleanup', [], I32),
        }
        result['after_cleanup']['message_after_failed_call'] = self.message()
        return result


PLAIN_TEXTS = frozenset({UNKNOWN, 'No error', ''})


def text_digest(text):
    """Vendor message texts are not stored: only a SHA-256 prefix and the length."""
    if text in PLAIN_TEXTS:
        return text
    return 'sha256:%s:len%d' % (hashlib.sha256(text.encode('latin-1')).hexdigest()[:16], len(text))


def scrub(value, key=None):
    if isinstance(value, dict):
        return {k: (text_digest(v) if isinstance(v, str) and (k == 'message' or key == 'messages') else scrub(v, k)) for k, v in value.items()}
    if isinstance(value, list):
        return [text_digest(v) if isinstance(v, str) and key in ('message_after_invalid_logout', 'message_after_success', 'message_after_failed_call') else scrub(v, key) for v in value]
    return value


def build_parser():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument('--scrub-existing', action='store_true', help='only re-apply the text digest policy to --output')
    parser.add_argument('--sdk-dir')
    parser.add_argument('--max-status', type=int, default=1100)
    parser.add_argument('--output', default=str(FIXTURE))
    return parser


def _capture_main(argv=None):
    args = build_parser().parse_args(argv)
    if args.scrub_existing:
        data = scrub(json.loads(Path(args.output).read_text(encoding='utf-8')))
    elif not args.sdk_dir:
        parser.error('--sdk-dir is required')
    else:
        data = scrub(Capture(args.sdk_dir).run(args.max_status))
    data['message_text_policy'] = 'vendor texts are not stored: sha256 prefix and length only (Unknown Error / No error kept)'
    cio.write_json_atomic(args.output, data, indent=1, sort_keys=True)
    print('written', args.output, 'messages', len(data['login_status_sweep']['messages']))
    return 0



def main(argv=None):
    try:
        return _capture_main(argv)
    except oracle.LoginUnavailable as error:  # nothing has been written yet
        return cio.login_failed(error)


if __name__ == '__main__':
    raise SystemExit(main())
