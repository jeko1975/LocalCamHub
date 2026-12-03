# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Measure how the original SDK ends SD downloads/searches/logouts on scripted loopback peers.

NOT part of the runtime package and never imported by it. Uses tools/sdk_oracle.py: the
SDK logs in to 127.0.0.1 (synthetic login) and every reply comes from a scripted fake
device. No camera or other host is contacted. Black-box only: the SDK's observable
results (return values, GetLastError, GetDownloadPos, the bytes it wrote) are recorded.

    python tools/sd_improvements_sdk_capture.py capture --sdk-dir <folder with HCNetSDK.dll>
    python tools/sd_improvements_sdk_capture.py compare

Questions answered (see docs/integration/pyezvizapi-sd.md):

* does the SDK report download position 100 when the camera sends an end block with no
  or almost no media, or closes the connection? (the historical ``incomplete_transfer``
  rule was "position 100 but fewer than 1024 bytes");
* does the SDK use the four words in front of the IMKH header (pyEzvizApi PR #420 reads
  them as advertised size, seconds, frames, header size) for its progress?
* which malformed block sequences does the SDK accept, and what does it write?
* how does the SDK treat duplicate / reversed / out-of-range search records?
* what does NET_DVR_Logout return when the logout reply status is not 1?

``compare`` (and test_native_sd_improvements.py) checks that the native candidate
classifier in camera_native_sd_improvements agrees with each recorded SDK outcome.
"""
import argparse
import ctypes as C
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import struct
import sys
import tempfile
import time

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT)); sys.path.insert(0, str(ROOT / 'tools'))
import sdk_oracle as oracle  # noqa: E402
import capture_io as cio  # noqa: E402

FIXTURE = ROOT / 'tests' / 'fixtures' / 'test_sd_improvements_sdk_fixtures.json'
I32, U32, U8 = oracle.I32, oracle.U32, oracle.U8
VOID = C.c_void_p
SEARCH, OPEN_BY_TIME, START, KEEPALIVE = 0x111040, 0x30102, 0x30103, 0x30109
PLAYSTART = 1
START_TIME = datetime(2026, 5, 4, 10, 0, 0)
END_TIME = datetime(2026, 5, 4, 10, 5, 0)
SYSTEM = b'IMKH' + bytes(range(1, 37))
MEDIA = bytes(range(256)) * 24
CLOSE = object()  # script token: close the connection here


class Time(C.Structure):
    _fields_ = [(n, U32) for n in ('year', 'month', 'day', 'hour', 'minute', 'second')]


def t(value):
    return Time(value.year, value.month, value.day, value.hour, value.minute, value.second)


class PlayCond(C.Structure):  # NET_DVR_PLAYCOND
    _fields_ = [('channel', U32), ('start', Time), ('end', Time), ('draw', U8), ('stream', U8), ('stream_id', U8 * 32),
                ('course', U8), ('download', U8), ('optimal', U8), ('format', U8), ('res', U8 * 26)]


class FileCond(C.Structure):  # NET_DVR_FILECOND
    _fields_ = [('channel', I32), ('type', U32), ('locked', U32), ('use_card', U32), ('card', U8 * 32), ('start', Time), ('end', Time)]


class FindDataV30(C.Structure):
    _fields_ = [('name', C.c_char * 100), ('start', Time), ('end', Time), ('size', U32), ('card', U8 * 32),
                ('locked', U8), ('type', U8), ('res', U8 * 2)]


def header(words=(0, 0, 0, None), system=SYSTEM):
    size = len(system) if words[3] is None else words[3]
    return oracle.block(19, struct.pack('!4I', words[0], words[1], words[2], size) + system)


def media_blocks(data=MEDIA, step=2048):
    return [oracle.block(20, data[i:i + step]) for i in range(0, len(data), step)]


END = oracle.block(21)
HOLD = 3.0  # seconds a "hold" script keeps the connection open and silent

# name -> (script, what the file should contain if the SDK writes header + media)
DOWNLOADS = {
    'normal': [header()] + media_blocks() + [END],
    'empty_stream': [header(), END],
    'tiny_media_end': [header(), oracle.block(20, MEDIA[:100]), END],
    'header_then_close': [header(), CLOSE],
    'media_then_close': [header()] + media_blocks()[:1] + [CLOSE],
    'close_at_start': [CLOSE],
    'end_without_header': [END],
    'empty_media_block': [header(), oracle.block(20)] + media_blocks() + [END],
    'repeated_header': [header(), header()] + media_blocks() + [END],
    'unknown_block': [header(), oracle.block(22, b'synthetic')] + media_blocks() + [END],
    'end_with_payload': [header()] + media_blocks() + [oracle.block(21, b'\0\0\0\0')],
    'header_size_mismatch': [header((0, 0, 0, 40), SYSTEM + bytes(16))] + media_blocks() + [END],
    'header_not_imkh': [header(system=b'XXXX' + SYSTEM[4:])] + media_blocks() + [END],
    'advertised_double_end': [header((2 * len(SYSTEM + MEDIA), 0, 0, None))] + media_blocks() + [END],
    # A camera refusing a keepalive could answer with a 16-byte control frame inside the
    # media stream (status 151 = expired auth word on the real C6N); 8 bytes of it read
    # as a block header give size 16 and kind = the frame's second word.
    'interleaved_status151': [header()] + media_blocks()[:1] + [oracle.frame(0, 151)] + media_blocks()[1:] + [END],
    'interleaved_status151_close': [header()] + media_blocks()[:1] + [oracle.frame(0, 151), CLOSE],
    'hold_no_advert': [header()] + media_blocks() + [HOLD],
    'hold_advert_exact': [header((len(SYSTEM + MEDIA), 0, 0, None))] + media_blocks() + [HOLD],
    'hold_advert_double': [header((2 * len(SYSTEM + MEDIA), 0, 0, None))] + media_blocks() + [HOLD],
    'hold_advert_seconds': [header((0, 300, 7500, None))] + media_blocks() + [HOLD],
}


def words(value):
    return int(value.replace(tzinfo=timezone.utc).timestamp())


def entry(name, start, end, size=0x12345):
    return name.ljust(32, b'\0') + struct.pack('!3I', words(start), words(end), size) + bytes(36)


E1 = entry(b'ch01_0001.mp4', START_TIME, datetime(2026, 5, 4, 10, 1, 0))
E2 = entry(b'ch01_0002.mp4', datetime(2026, 5, 4, 10, 1, 0), END_TIME)
SEARCH_ACK = struct.pack('!4I', 16, 1, 1, 0)
SEARCHES = {
    'search_normal': [SEARCH_ACK, oracle.block(25), oracle.block(27, struct.pack('!I', 2) + E1 + E2), oracle.block(26)],
    'search_empty': [SEARCH_ACK, oracle.block(25), oracle.block(26)],
    'search_duplicate': [SEARCH_ACK, oracle.block(25), oracle.block(27, struct.pack('!I', 2) + E1 + E1), oracle.block(26)],
    'search_reversed': [SEARCH_ACK, oracle.block(25),
                        oracle.block(27, struct.pack('!I', 1) + entry(b'ch01_0003.mp4', END_TIME, START_TIME)), oracle.block(26)],
    'search_out_of_range': [SEARCH_ACK, oracle.block(25), oracle.block(27, struct.pack('!I', 1) + entry(
        b'ch01_0004.mp4', datetime(2026, 5, 3, 9, 0, 0), datetime(2026, 5, 3, 9, 5, 0))), oracle.block(26)],
    'search_count_mismatch': [SEARCH_ACK, oracle.block(25), oracle.block(27, struct.pack('!I', 2) + E1), oracle.block(26)],
    'search_records_without_begin': [SEARCH_ACK, oracle.block(27, struct.pack('!I', 1) + E1), oracle.block(26)],
    'search_close_before_end': [SEARCH_ACK, oracle.block(25), oracle.block(27, struct.pack('!I', 1) + E1), CLOSE],
    'search_refused_status0': [struct.pack('!4I', 16, 1, 0, 0)],
}

LOGOUTS = {
    'logout_ack': oracle.frame(1, 1),
    'logout_status0': oracle.frame(1, 0),
    'logout_status2': oracle.frame(1, 2),
    'logout_status151': oracle.frame(0, 151),
    'logout_close': CLOSE,
}


class ScriptedDevice(oracle.FakeDevice):
    """FakeDevice whose handler scripts may contain CLOSE (close the connection there)."""
    def _serve(self, conn):
        state = {'login_step': 0}
        conn.settimeout(15)
        try:
            while True:
                head = oracle.exact(conn, 16)
                if head is None:
                    return
                size = struct.unpack_from('!I', head)[0]
                if not 16 <= size <= 16 * 1024 ** 2:
                    return
                packet = head + (oracle.exact(conn, size - 16) or b'')
                command = struct.unpack_from('!I', packet, 12)[0]
                with self.lock:
                    self.requests.append((time.monotonic(), command, packet))
                if command == oracle.LOGIN:
                    conn.sendall(self.login.reply(state['login_step'], packet)); state['login_step'] += 1; continue
                handler = self.handlers.get(command)
                reply = handler(packet, self) if handler else self.default
                for chunk in (reply if isinstance(reply, list) else [reply]):
                    if chunk is CLOSE or chunk is None:
                        return
                    if isinstance(chunk, (int, float)):
                        time.sleep(chunk)
                    elif chunk:
                        conn.sendall(chunk)
        except OSError:
            return
        finally:
            try:
                conn.close()
            except OSError:
                pass


def collapse(values):
    out = []
    for value in values:
        if not out or out[-1] != value:
            out.append(value)
    return out


class Capture:
    def __init__(self, sdk, device, uid, workdir):
        self.sdk, self.device, self.uid, self.workdir = sdk, device, uid, Path(workdir)
        self.cases = []

    def fn(self, name, args, res=I32):
        return self.sdk.fn(name, args, res)

    def download(self, name, script):
        self.device.handlers.update({OPEN_BY_TIME: lambda p, d: oracle.frame(0x29000000, 1),
                                     START: lambda p, d, s=script: list(s), KEEPALIVE: lambda p, d: b''})
        open_v40 = self.fn('NET_DVR_GetFileByTime_V40', [I32, C.c_char_p, VOID])
        control = self.fn('NET_DVR_PlayBackControl_V40', [I32, U32, VOID, U32, VOID, C.POINTER(U32)])
        pos = self.fn('NET_DVR_GetDownloadPos', [I32]); stop = self.fn('NET_DVR_StopGetFile', [I32])
        target = self.workdir / (name + '.bin'); target.unlink(missing_ok=True)
        cond = PlayCond(1); cond.start, cond.end = t(START_TIME), t(END_TIME)
        handle = open_v40(self.uid, str(target).encode('mbcs'), C.byref(cond))
        case = {'name': name, 'kind': 'download', 'handle_ok': handle >= 0}
        if handle >= 0:
            started = bool(control(handle, PLAYSTART, None, 0, None, None))
            positions = []; deadline = time.monotonic() + (HOLD + 1.5 if HOLD in script else 6)
            while time.monotonic() < deadline:
                value = pos(handle); positions.append(value)
                if value >= 100 or value < 0:
                    break
                time.sleep(.1)
            final = pos(handle)
            error = self.sdk.last_error()
            time.sleep(.2); stopped = bool(stop(handle))
            data = target.read_bytes() if target.exists() else b''
            case.update({'start_ok': started, 'positions': collapse(positions), 'final_position': final,
                         'last_error_after_poll': error, 'stop_ok': stopped, 'file_len': len(data),
                         'file_sha256': hashlib.sha256(data).hexdigest(),
                         'file_is_header_plus_media': data == SYSTEM + MEDIA})
        else:
            case['sdk_error'] = self.sdk.last_error()
        self.device.take()
        self.cases.append(case)
        print('%-26s %s' % (name, {k: case.get(k) for k in ('positions', 'final_position', 'file_len', 'last_error_after_poll')}))

    def search(self, name, script):
        self.device.handlers[SEARCH] = lambda p, d, s=script: list(s)
        find = self.fn('NET_DVR_FindFile_V30', [I32, VOID]); nxt = self.fn('NET_DVR_FindNextFile_V30', [I32, VOID])
        close = self.fn('NET_DVR_FindClose_V30', [I32])
        cond = FileCond(1, 0xFF, 0xFF, 0); cond.start, cond.end = t(START_TIME), t(END_TIME)
        handle = find(self.uid, C.byref(cond)); case = {'name': name, 'kind': 'search', 'handle_ok': handle >= 0}
        if handle < 0:
            case['sdk_error'] = self.sdk.last_error()
        else:
            states = []; results = []; deadline = time.monotonic() + 8
            while time.monotonic() < deadline:
                data = FindDataV30(); state = nxt(handle, C.byref(data))
                if state == 1002:
                    time.sleep(.05); continue
                states.append(state)
                if state == 1000:
                    results.append({'name': data.name.decode('latin-1'), 'start': [getattr(data.start, n) for n, _ in Time._fields_],
                                    'end': [getattr(data.end, n) for n, _ in Time._fields_]})
                    continue
                if state == -1:
                    case['sdk_error'] = self.sdk.last_error()
                break
            close(handle)
            case.update({'states': states, 'results': results})
        self.device.take()
        self.cases.append(case)
        print('%-26s %s' % (name, {k: case.get(k) for k in ('states', 'sdk_error')}))


def logouts(sdk):
    from localcamhub_app.cameras import sd_recordings_sdk as reference
    login_fn = sdk.fn('NET_DVR_Login_V40', [C.POINTER(reference.Login), C.c_void_p], I32)
    logout_fn = sdk.fn('NET_DVR_Logout', [I32], I32)
    cases = []
    for name, reply in LOGOUTS.items():
        with ScriptedDevice({oracle.LOGOUT: lambda p, d, r=reply: [r]}) as device:
            login = reference.Login(); login.address = oracle.LOOPBACK.encode('ascii'); login.port = device.port
            login.username = b'synthetic'; login.password = b'synthetic-only'
            uid = login_fn(C.byref(login), C.create_string_buffer(1024))
            case = {'name': name, 'kind': 'logout', 'login_ok': uid >= 0}
            if uid >= 0:
                result = logout_fn(uid); case['result'] = int(result)
                case['sdk_error'] = sdk.last_error() if not result else None
                time.sleep(.3)
                case['logout_requests'] = len(device.take(oracle.LOGOUT))
            cases.append(case)
            print('%-26s %s' % (name, case))
    return cases


def capture(args):
    try:
        sdk = oracle.Sdk.load(args.sdk_dir, log_dir=getattr(args, 'sdk_log_dir', None))
        with tempfile.TemporaryDirectory(prefix='sd-improvements-') as workdir:
            device = ScriptedDevice()
            try:
                with sdk.login(device) as uid:
                    run = Capture(sdk, device, uid, workdir)
                    for name, script in DOWNLOADS.items():
                        run.download(name, script)
                    for name, script in SEARCHES.items():
                        run.search(name, script)
                    cases = run.cases
            finally:
                device.close()
            cases += logouts(sdk)
        dll = sdk.dll_sha256; sdk.cleanup()
    except oracle.LoginUnavailable as error:
        return cio.login_failed(error)
    data = {'synthetic_only': True, 'loopback_peer_only': True, 'no_hardware_calls': True, 'DLL_sha256': dll,
            'captured': datetime.now().strftime('%Y-%m-%d'),
            'system_header_hex': SYSTEM.hex(), 'media_len': len(MEDIA), 'hold_seconds': HOLD,
            'scripts': {name: describe(script) for name, script in {**DOWNLOADS, **SEARCHES}.items()}, 'cases': cases}
    cio.write_json_atomic(args.out, data, indent=1)
    print('Written', args.out)
    return 0


def describe(script):
    """Script steps: ['block', kind, payload length, payload hex or None (synthetic media
    longer than 1024 bytes)], ['frame', hex] for 16-byte control frames, ['close'], ['hold', s]."""
    out = []
    for step in script:
        if step is CLOSE:
            out.append(['close'])
        elif isinstance(step, (int, float)):
            out.append(['hold', step])
        elif len(step) >= 8 and struct.unpack_from('!I', step)[0] == len(step) and len(step) != 16:
            payload = step[8:]
            out.append(['block', struct.unpack_from('!I', step, 4)[0], len(payload), payload.hex() if len(payload) <= 1024 else None])
        else:
            out.append(['frame', step.hex()])
    return out


def compare(args):
    path = Path(args.fixtures)
    if not path.is_file():
        print('not captured: no fixture file'); return 0
    from localcamhub_app.cameras.hikvision import camera_native_sd_improvements as improved
    data = json.loads(path.read_text(encoding='utf-8'))
    bad = improved.compare_sdk_fixture(data)
    for name, reason in bad:
        print('MISMATCH', name, reason)
    print('%d cases, %d mismatches' % (len(data['cases']), len(bad)))
    return 1 if bad else 0


def build_parser():
    parser = argparse.ArgumentParser(description=__doc__.split('\n')[0])
    sub = parser.add_subparsers(dest='mode', required=True)
    run = sub.add_parser('capture'); oracle.add_bench_arguments(run); run.add_argument('--out', default=str(FIXTURE))
    check = sub.add_parser('compare'); check.add_argument('--fixtures', default=str(FIXTURE))
    return parser


def main(argv=None):
    args = build_parser().parse_args(argv)
    return capture(args) if args.mode == 'capture' else compare(args)


if __name__ == '__main__':
    raise SystemExit(main())
