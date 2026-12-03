# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Owner-run capture of original-SDK SET1005 requests on an owned loopback peer.

NOT part of the runtime package and never imported by it. It exists so the
owner can compare camera_native_recordcfg_set with the original SDK on the
machine where the licensed SDK is installed. The SDK only ever logs in to
127.0.0.1:<ephemeral port> served by this script: no camera or other host is
contacted, and only synthetic structures are written.

    python tools/recordcfg_sdk_capture.py capture --sdk-dir <folder with HCNetSDK.dll>
    python tools/recordcfg_sdk_capture.py compare [--fixtures tests/fixtures/test_recordcfg_sdk_contract_fixtures.json]

capture writes test_recordcfg_sdk_contract_fixtures.json in tests/fixtures/;
the test suite then compares it automatically (test_native_recordcfg_contract).
This script was written without running the SDK (not available to its author):
the loopback login emulation mirrors the native client and may need adjusting.
"""
import argparse
import ctypes as C
import hashlib
import json
import os
from pathlib import Path
import socket
import struct
import sys
import threading
import time

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from cryptography.hazmat.primitives import serialization  # noqa: E402
from cryptography.hazmat.primitives.asymmetric import padding  # noqa: E402
from localcamhub_app.cameras.hikvision.camera_native_auth import auth_word  # noqa: E402
from localcamhub_app.cameras.hikvision import camera_native_recordcfg_set as target  # noqa: E402
from localcamhub_app.cameras.hikvision import camera_native_recordcfg_contract as contract  # noqa: E402
from localcamhub_app.cameras.hikvision import camera_native_recordcfg_v30 as reader  # noqa: E402
sys.path.insert(0, str(ROOT / 'tools'))
from sdk_oracle import SyntheticLogin  # noqa: E402
import capture_io as cio  # noqa: E402

LOOPBACK = '127.0.0.1'
FIXTURE = ROOT / 'tests' / 'fixtures' / 'test_recordcfg_sdk_contract_fixtures.json'
CHALLENGE = b'0123456789abcdef'
SEED = 12345678
SESSION_ID = b'\1\2\3\4'
LOGIN = SyntheticLogin(session_id=SESSION_ID, seed=SEED, challenge=CHALLENGE)
REPLIES = {'positive': struct.pack('!4I', 16, 0, 1, 0), 'positive_7f': struct.pack('!4I', 17, 0, 1, 99) + b'\x7f',
           'status0': struct.pack('!4I', 16, 0, 0, 0), 'status2': struct.pack('!4I', 16, 0, 2, 0),
           'status3': struct.pack('!4I', 16, 0, 3, 0), 'truncated_eof': struct.pack('!4I', 24, 0, 1, 0) + bytes(4),
           'hold2s_eof': b''}


def frame(word, status, body=b'', returned=0):
    return struct.pack('!4I', 16 + len(body), word, status, returned) + body


class Peer:
    """Owned loopback device emulation. Records every request it receives."""
    def __init__(self):
        self.lock = threading.Lock();self.requests = [];self.get_state = bytes(508);self.set_reply = 'positive'
        self.listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.listener.bind((LOOPBACK, 0));self.listener.listen(16);self.port = self.listener.getsockname()[1]
        threading.Thread(target=self._accept, daemon=True).start()

    def close(self):self.listener.close()

    def _accept(self):
        while True:
            try:conn, address = self.listener.accept()
            except OSError:return
            if address[0] != LOOPBACK:
                conn.close();continue
            threading.Thread(target=self._connection, args=(conn,), daemon=True).start()

    @staticmethod
    def _exact(conn, count):
        data = bytearray()
        while len(data) < count:
            chunk = conn.recv(count - len(data))
            if not chunk:return None
            data.extend(chunk)
        return bytes(data)

    def _connection(self, conn):
        login_step = 0
        with conn:
            conn.settimeout(10)
            try:
                while True:
                    head = self._exact(conn, 16)
                    if head is None:return
                    size = struct.unpack_from('!I', head)[0]
                    if not 16 <= size <= 1024 ** 2:return
                    packet = head + (self._exact(conn, size - 16) or b'')
                    command = struct.unpack_from('!I', packet, 12)[0]
                    with self.lock:self.requests.append((time.monotonic(), command, packet))
                    if command == 0x10000:
                        # Login reply shape measured on 2026-11-27 (tools/sdk_oracle.SyntheticLogin).
                        conn.sendall(LOGIN.reply(login_step, packet));login_step += 1
                    elif command == target.WIRE_GET:
                        conn.sendall(frame(0x77, 1, self.get_state))
                    elif command == target.WIRE_SET:
                        reply = self.set_reply
                        if reply == 'hold2s_eof':
                            time.sleep(2);return
                        conn.sendall(REPLIES[reply])
                        if reply == 'truncated_eof':return
                    else:
                        conn.sendall(frame(1, 1))
            except OSError:
                return

    @staticmethod
    def _encrypt(packet):
        for start in range(16, len(packet) - 2):
            if packet[start] != 0x30:continue
            try:key = serialization.load_der_public_key(packet[start:])
            except ValueError:continue
            return key.encrypt(CHALLENGE, padding.PKCS1v15())
        raise ValueError('No RSA public key found in synthetic login request.')

    def take(self, command):
        with self.lock:
            found = [packet for _, number, packet in self.requests if number == command]
            self.requests = [item for item in self.requests if item[1] != command]
        return found


def load_sdk(folder):
    folder = Path(folder).resolve();dll = folder / 'HCNetSDK.dll'
    if sys.platform != 'win32' or not dll.is_file():
        raise SystemExit('HCNetSDK.dll not found in --sdk-dir.')
    for path in (folder, folder / 'HCNetSDKCom'):
        if path.is_dir():os.add_dll_directory(str(path))
    from localcamhub_app.cameras import sd_recordings as sd
    lib = C.WinDLL(str(dll))
    for name, args, result in (('NET_DVR_Init', [], sd.I32), ('NET_DVR_Cleanup', [], sd.I32), ('NET_DVR_GetLastError', [], sd.U32),
                               ('NET_DVR_SetConnectTime', [sd.U32, sd.U32], sd.I32), ('NET_DVR_SetRecvTimeOut', [sd.U32], sd.I32),
                               ('NET_DVR_Login_V40', [C.POINTER(sd.Login), C.c_void_p], sd.I32), ('NET_DVR_Logout', [sd.I32], sd.I32),
                               ('NET_DVR_SetDVRConfig', [sd.I32, sd.U32, sd.I32, C.c_void_p, sd.U32], sd.I32),
                               ('NET_DVR_GetDVRConfig', [sd.I32, sd.U32, sd.I32, C.c_void_p, sd.U32, C.POINTER(sd.U32)], sd.I32)):
        function = getattr(lib, name);function.argtypes = args;function.restype = result
    if not lib.NET_DVR_Init():raise SystemExit('SDK init failed.')
    lib.NET_DVR_SetConnectTime(3000, 1);lib.NET_DVR_SetRecvTimeOut(1000)
    return lib, sd, hashlib.sha256(dll.read_bytes()).hexdigest()


def synthetic_wire(seed):
    """Arbitrary synthetic GET wire structure (no camera data)."""
    raw = bytearray(508);struct.pack_into('!I', raw, 0, 508);struct.pack_into('!I', raw, 4, 1)
    for day in range(7):
        struct.pack_into('!H', raw, 8 + day * 4, day % 2);raw[10 + day * 4] = (0, 1, 2, 3, 4, 6, 13)[(day + seed) % 7]
        for slot in range(8):
            pos = 36 + (day * 8 + slot) * 8;raw[pos:pos + 5] = bytes((slot * 3, 15, slot * 3 + 2, 45, (0, 1, 2, 3, 6)[(slot + seed) % 5]))
    struct.pack_into('!III', raw, 484, 3, 2, 7);raw[496:500] = bytes((1, 1, 2, 0));struct.pack_into('!H', raw, 500, 48)
    return bytes(raw)


def cases():
    base = reader.sdk_view(synthetic_wire(1))
    def edit(abi, **changes):
        out = bytearray(abi)
        for offset, value in changes.get('bytes', {}).items():out[offset] = value
        for offset, value in changes.get('le32', {}).items():struct.pack_into('<I', out, offset, value)
        return bytes(out)
    reserved = edit(base, bytes={**{11 + d * 4: 0xa5 for d in range(7)}, **{41 + s * 8 + k: 0xa5 for s in range(56) for k in range(3)}, 507: 0xa5})
    type6 = edit(base, bytes={**{10 + d * 4: 6 for d in range(7)}, **{40 + s * 8: 6 for s in range(56)}})
    alias9 = edit(base, bytes={10: 9, 40: 9})
    ones = bytearray(b'\xff' * 508);struct.pack_into('<I', ones, 0, 508)
    zero = bytearray(508);struct.pack_into('<I', zero, 0, 508)
    rows = [('baseline', 1, base, 508, 'positive'), ('channel2', 2, base, 508, 'positive'), ('channel64', 64, base, 508, 'positive'),
            ('zero', 1, bytes(zero), 508, 'positive'), ('boundaries_ff', 1, bytes(ones), 508, 'positive'),
            ('reserved_a5', 1, reserved, 508, 'positive'), ('type6_everywhere', 1, type6, 508, 'positive'),
            ('wire_alias9_in_input', 1, alias9, 508, 'positive'),
            ('dwSize507', 1, edit(base, le32={0: 507}), 508, 'positive'), ('dwSize509', 1, edit(base, le32={0: 509}), 508, 'positive'),
            ('capacity507', 1, base, 507, 'positive'), ('capacity509', 1, base, 509, 'positive')]
    rows += [('ack_' + name, 1, base, 508, name) for name in ('positive_7f', 'status0', 'status2', 'status3', 'truncated_eof', 'hold2s_eof')]
    for seed in range(2, 6):
        rows.append(('synthetic_%d' % seed, 1, reader.sdk_view(synthetic_wire(seed)), 508, 'positive'))
    return rows


def capture(args):
    lib, sd, dll_sha = load_sdk(args.sdk_dir);peer = Peer();results = []
    try:
        for name, channel, abi, capacity, reply in cases():
            peer.set_reply = reply;peer.take(target.WIRE_SET)
            login = sd.Login();login.address = LOOPBACK.encode('ascii');login.port = peer.port
            login.username = b'synthetic';login.password = b'synthetic-only'
            info = C.create_string_buffer(1024);uid = lib.NET_DVR_Login_V40(C.byref(login), info)
            if uid < 0:raise SystemExit(cio.login_failed('Loopback login failed (SDK error %d): adjust the peer login emulation.' % lib.NET_DVR_GetLastError()))
            try:
                buffer = C.create_string_buffer(abi, 512);started = time.monotonic()
                ok = bool(lib.NET_DVR_SetDVRConfig(uid, target.SDK_SET, channel, buffer, capacity))
                error = None if ok else int(lib.NET_DVR_GetLastError());elapsed = round(time.monotonic() - started, 3)
                unchanged = buffer.raw[:508] == abi
            finally:
                lib.NET_DVR_Logout(uid)
            time.sleep(.2);sent = peer.take(target.WIRE_SET)
            if len(sent) > 1:raise SystemExit('SDK sent SET more than once in case %s: record this, do not trust the case.' % name)
            request = None
            if sent:
                packet = sent[0]
                request = {'command': hex(struct.unpack_from('!I', packet, 12)[0]), 'family': hex(struct.unpack_from('!I', packet, 4)[0]),
                           'request_bytes': len(packet), 'header_channel_BE16': struct.unpack_from('!H', packet, 30)[0],
                           'tail_hex': packet[32:].hex(), 'header_hex': packet[:32].hex(),
                           'auth_word_matches_native': packet[8:12] == struct.pack('!I', auth_word(SESSION_ID, SEED, target.WIRE_SET, CHALLENGE))}
            completion = 'eof' if reply in ('truncated_eof', 'hold2s_eof') else 'frame'
            results.append({'name': name, 'channel': channel, 'input_hex': abi.hex(), 'capacity': capacity, 'SDK_bool': ok,
                            'SDK_error_if_false': error, 'request': request, 'completion': completion,
                            'received_hex': REPLIES[reply].hex(), 'SDK_elapsed_seconds': elapsed, 'input_unchanged': unchanged})
            print('%-24s SDK=%s err=%s request=%s' % (name, ok, error, 'yes' if request else 'no'))
    finally:
        peer.close();lib.NET_DVR_Cleanup()
    others = sorted({hex(number) for _, number, _ in peer.requests})
    data = {'SDK_command': target.SDK_SET, 'synthetic_only': True, 'loopback_peer_only': True, 'no_hardware_calls': True,
            'DLL_sha256': dll_sha, 'receive_timeout_setting_ms': 1000, 'other_commands_seen': others, 'cases': results}
    cio.write_json_atomic(args.out, data, indent=1)
    print('Written', args.out, '- now run: python tools/recordcfg_sdk_capture.py compare')


def compare(args):
    data = json.loads(Path(args.fixtures).read_text(encoding='utf-8'));header = bytes(range(32));bad = []
    for case in data['cases']:
        abi = bytes.fromhex(case['input_hex'])
        try:
            packet = target.encode_request(header, case['channel'], abi, case['capacity'])
        except target.InputPolicyError:
            packet = None
        expected = case['request']
        if expected is None or packet is None:
            if (expected is None) != (packet is None):bad.append((case['name'], 'SDK sent=%s native sent=%s' % (expected is not None, packet is not None)))
        else:
            if packet[32:].hex() != expected['tail_hex']:
                body = bytes.fromhex(expected['tail_hex'])[4:];diff = [i for i in range(min(len(body), 508)) if body[i] != packet[36 + i]]
                bad.append((case['name'], 'body differs at offsets %s' % diff[:24]))
            if struct.unpack_from('!H', packet, 30)[0] != expected['header_channel_BE16'] or len(packet) != expected['request_bytes']:
                bad.append((case['name'], 'header channel/size differs'))
            if not expected.get('auth_word_matches_native', True):bad.append((case['name'], 'auth word differs'))
        if case['completion'] == 'frame':
            try:
                accepted = contract.normalize_completion(bytes.fromhex(case['received_hex']))['accepted']
                if accepted != case['SDK_bool'] and expected is not None:bad.append((case['name'], 'ACK classification differs'))
            except contract.UnobservedCompletion:
                pass
    for name, reason in bad:print('MISMATCH', name, reason)
    print('%d cases, %d mismatches' % (len(data['cases']), len(bad)))
    return 1 if bad else 0


def build_parser():
    parser = argparse.ArgumentParser(description=__doc__.split('\n')[0])
    sub = parser.add_subparsers(dest='mode', required=True)
    run = sub.add_parser('capture');run.add_argument('--sdk-dir', required=True);run.add_argument('--out', default=str(FIXTURE))
    check = sub.add_parser('compare');check.add_argument('--fixtures', default=str(FIXTURE))
    return parser


def main(argv=None):
    args = build_parser().parse_args(argv)
    return capture(args) if args.mode == 'capture' else compare(args)


if __name__ == '__main__':
    raise SystemExit(main())
