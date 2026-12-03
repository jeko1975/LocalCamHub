# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Owner-run loopback bench: login-connection lifetime and SDK-over-TLS of the original SDK.

NOT part of the runtime package and never imported by it. Questions raised by pyEzvizApi
PR #304 ("Newer cameras invalidate the session when that socket closes") and by its
SDK-over-TLS discovery path (``byHttps`` on NET_DVR_Login_V40, port 8443):

* ``login_socket``: does HCNetSDK keep the TCP connection of its login open while later
  requests run, or close it after the second login exchange? Which connection carries
  each later request? Who closes each connection (client FIN or device)?
* ``tls``: with ``byHttps`` = 1 or 2 (adaptive) on NET_DVR_Login_V40, does the SDK speak
  TLS to the login port, does it accept a self-signed certificate, is the login inside
  the TLS channel the same ``...0101`` RSA form, do later requests also use TLS?
* ``key_exchange``: does any login packet carry an elliptic-curve public key (ECDH), or
  only the 1024-bit RSA key already known?

Loopback only (127.0.0.1, ephemeral ports), synthetic values, black-box: nothing is
disassembled and no camera or network device is contacted. The self-signed certificate
is generated in a temporary folder and deleted afterwards. Output (default
``test_session_socket_sdk_fixtures.json``): per-connection event logs with times relative
to the second login reply, command words, TLS flags, closing side. No MAC, key or packet
body is written.

    python tools/session_socket_bench.py --sdk-dir <folder with HCNetSDK.dll>
"""
from __future__ import annotations
import argparse
import ctypes as C
import datetime as dt
import ipaddress
import json
from pathlib import Path
import socket
import ssl
import struct
import sys
import tempfile
import threading
import time
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / 'tools'))
import sdk_oracle as oracle  # noqa: E402
import capture_io as cio  # noqa: E402
from session_lifetime_bench import TimedLogin  # noqa: E402
from localcamhub_app.cameras.hikvision import camera_native_session_tls as tls  # noqa: E402

FIXTURE = ROOT / 'tests' / 'fixtures' / 'test_session_socket_sdk_fixtures.json'
I32, U32 = C.c_int32, C.c_uint32
LOGIN, LOGOUT, ALIVE, TIME_GET = 0x10000, 0x10100, 0x10200, 0x20500
SYNTHETIC_HOST = '192.0.2.77'
_CONNECT = socket.create_connection
EC_PUBLIC_KEY_OID = bytes.fromhex('06072a8648ce3d0201')  # id-ecPublicKey, DER
RSA_OID = bytes.fromhex('06092a864886f70d010101')


def self_signed(folder):
    """(cert path, key path) of a fresh self-signed certificate for 127.0.0.1."""
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
    from cryptography.x509.oid import NameOID
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, 'loopback-bench')])
    now = dt.datetime.now(dt.timezone.utc)
    cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
            .serial_number(x509.random_serial_number()).not_valid_before(now - dt.timedelta(days=1))
            .not_valid_after(now + dt.timedelta(days=2))
            .add_extension(x509.SubjectAlternativeName([x509.IPAddress(ipaddress.ip_address('127.0.0.1'))]), False)
            .sign(key, hashes.SHA256()))
    cert_path, key_path = Path(folder) / 'bench.crt', Path(folder) / 'bench.key'
    cert_path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    key_path.write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.TraditionalOpenSSL,
                                           serialization.NoEncryption()))
    return cert_path, key_path


def key_kinds(packet):
    """Public-key kinds visible in one login packet (no key bytes kept)."""
    kinds = []
    if EC_PUBLIC_KEY_OID in packet:
        kinds.append('ec')
    if RSA_OID in packet:
        kinds.append('rsa_spki')
    body = packet[16:]
    for start in range(len(body) - 2):
        if body[start] == 0x30 and body[start + 1] == 0x81 and body[start + 3] == 0x02:
            kinds.append('rsa_pkcs1'); break
    return kinds


class TraceDevice:
    """Loopback fake device logging every connection. TLS is detected per connection from
    the first byte (0x16 = TLS handshake record); with ``tls_context`` such connections are
    served inside TLS, without it they are closed after the first bytes are logged."""

    def __init__(self, *, login=None, tls_context=None, hold=60.0, handlers=None):  # noqa: D107
        self.login = login or TimedLogin(); self.tls_context = tls_context; self.hold = hold
        self.handlers = dict(handlers or {}); self.lock = threading.Lock(); self.connections = []
        self.second_reply_at = None; self.packets = []  # in memory only, never written
        self.listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.listener.bind((oracle.LOOPBACK, 0)); self.listener.listen(16); self.port = self.listener.getsockname()[1]
        threading.Thread(target=self._accept, daemon=True).start()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        try:
            self.listener.close()
        except OSError:
            pass

    def _accept(self):
        while True:
            try:
                conn, address = self.listener.accept()
            except OSError:
                return
            if address[0] != oracle.LOOPBACK:
                conn.close(); continue
            record = {'opened': time.monotonic(), 'tls': False, 'first_byte': None, 'events': [], 'closed': None,
                      'closed_by': None, 'tls_error': None}
            with self.lock:
                self.connections.append(record)
            threading.Thread(target=self._serve, args=(conn, record), daemon=True).start()

    def _event(self, record, kind, command=None, **extra):
        with self.lock:
            record['events'].append(dict(t=time.monotonic(), kind=kind, command=command, **extra))

    def _serve(self, conn, record):
        conn.settimeout(self.hold); state = {'step': 0}
        try:
            try:
                first = conn.recv(1, socket.MSG_PEEK)
            except socket.timeout:
                record['closed_by'] = 'device_idle_timeout'; return
            if not first:
                record['closed_by'] = 'client'; return
            record['first_byte'] = first[0]
            if first[0] == 0x16:
                record['tls'] = True
                if self.tls_context is None:
                    record['closed_by'] = 'device_no_tls'; return
                try:
                    conn = self.tls_context.wrap_socket(conn, server_side=True)
                except (ssl.SSLError, OSError) as error:
                    record['tls_error'] = type(error).__name__ + ':' + str(getattr(error, 'reason', '') or '')
                    record['closed_by'] = 'tls_handshake_failed'; return
                record['tls_version'] = conn.version()
            self._loop(conn, record, state)
        finally:
            record['closed'] = time.monotonic()
            try:
                conn.close()
            except OSError:
                pass

    def _loop(self, conn, record, state):
        while True:
            try:
                head = oracle.exact(conn, 16)
            except socket.timeout:
                record['closed_by'] = 'device_idle_timeout'; return
            except OSError as error:
                record['closed_by'] = 'client_' + type(error).__name__; return
            if head is None:
                record['closed_by'] = 'client'; return
            size = struct.unpack_from('!I', head)[0]
            if not 16 <= size <= 1024 ** 2:
                record['closed_by'] = 'device_bad_size'; return
            packet = head + (oracle.exact(conn, size - 16) or b'')
            command = struct.unpack_from('!I', packet, 12)[0]
            extra = {}
            if command == LOGIN:
                extra = {'prefix': packet[16:24].hex(), 'size': size, 'keys': key_kinds(packet)}
            self._event(record, 'request', command, **extra)
            with self.lock:
                self.packets.append(packet)
            if command == LOGIN:
                reply = self.login.reply(state['step'], packet); state['step'] += 1
                conn.sendall(reply)
                if state['step'] == 2 and self.second_reply_at is None:
                    self.second_reply_at = time.monotonic()
                continue
            handler = self.handlers.get(command)
            if handler is not None:
                reply = handler(packet)
            elif command == TIME_GET:
                reply = oracle.frame(0, 1, struct.pack('!6I', 2026, 11, 27, 10, 0, 0))
            else:
                reply = oracle.ACK
            conn.sendall(reply)

    def report(self):
        """Connection logs with times in seconds from the second login reply."""
        origin = self.second_reply_at or (self.connections[0]['opened'] if self.connections else 0)
        rel = lambda t: None if t is None else round(t - origin, 2)  # noqa: E731
        with self.lock:
            out = []
            for index, record in enumerate(self.connections):
                out.append({'index': index, 'opened': rel(record['opened']), 'closed': rel(record['closed']),
                            'closed_by': record['closed_by'], 'tls': record['tls'],
                            'first_byte': None if record['first_byte'] is None else '%#04x' % record['first_byte'],
                            'tls_version': record.get('tls_version'), 'tls_error': record['tls_error'],
                            'requests': [dict({k: v for k, v in e.items() if k not in ('t', 'kind')},
                                              at=rel(e['t']), command='%#x' % e['command']) for e in record['events']]})
        return out


class Bench:
    def __init__(self, sdk_dir):
        self.sdk = oracle.Sdk.load(sdk_dir)
        self.get = self.sdk.fn('NET_DVR_GetDVRConfig', [I32, U32, I32, C.c_void_p, U32, C.POINTER(U32)], I32)
        self.alive = self.sdk.fn('NET_DVR_TestDVRAlive', [I32], I32)
        self.logout = self.sdk.fn('NET_DVR_Logout', [I32], I32)

    def login(self, device, *, https=0, mode=0):
        from localcamhub_app.cameras import sd_recordings_sdk as reference
        login = reference.Login(); login.address = oracle.LOOPBACK.encode('ascii'); login.port = device.port
        login.username = b'synthetic'; login.password = b'synthetic-only'; login.https = https; login.mode = mode
        info = C.create_string_buffer(1024)
        fn = self.sdk.fn('NET_DVR_Login_V40', [C.POINTER(reference.Login), C.c_void_p], I32)
        started = time.monotonic(); uid = fn(C.byref(login), info)
        return uid, (self.sdk.last_error() if uid < 0 else 0), round(time.monotonic() - started, 2)

    def sdk_get(self, uid):
        buffer = C.create_string_buffer(256); returned = U32()
        ok = self.get(uid, 118, 1, buffer, 256, C.byref(returned))
        return bool(ok), (0 if ok else self.sdk.last_error())

    def scenario(self, device, *, https=0, mode=0, wait=(2.0, 2.0, 1.0)):
        """login, wait, GET time, wait, TestDVRAlive, wait, logout; then the connection log."""
        uid, error, login_seconds = self.login(device, https=https, mode=mode)
        steps = {'login': {'ok': uid >= 0, 'error': error, 'seconds': login_seconds}}
        if uid >= 0:
            time.sleep(wait[0]); steps['get_time'] = dict(zip(('ok', 'error'), self.sdk_get(uid)))
            time.sleep(wait[1]); steps['alive'] = {'ok': bool(self.alive(uid))}
            time.sleep(wait[2]); steps['logout'] = {'ok': bool(self.logout(uid))}
        time.sleep(.5)
        return {'https': https, 'mode': mode, 'steps': steps, 'connections': device.report()}

    # -- SessionTls against the SDK on the same TLS fake device ------------------------------
    @staticmethod
    def _redirect(device):
        def connect(address, timeout=None, *args, **kwargs):
            if tuple(address) != (SYNTHETIC_HOST, tls.DEFAULT_TLS_PORT):
                raise AssertionError('Only the synthetic host and TLS port are redirected to the bench.')
            return _CONNECT((oracle.LOOPBACK, device.port), timeout)
        return patch.object(tls.socket, 'create_connection', connect)

    def tls_identity(self, context, cert_path):
        """SDK (byHttps=1) and SessionTls packets on the same TLS device: equality flags only."""
        from cryptography import x509
        from cryptography.hazmat.primitives import serialization
        pin = tls.certificate_fingerprint(x509.load_pem_x509_certificate(Path(cert_path).read_bytes())
                                          .public_bytes(serialization.Encoding.DER))
        result = {}
        for attempt in range(4):
            with TraceDevice(tls_context=context) as device, self._redirect(device):
                uid, error, _ = self.login(device, https=1)
                if uid < 0:
                    return {'error': 'sdk login refused %d' % error}
                session = tls.SessionTls({'host': SYNTHETIC_HOST, 'username': 'synthetic', 'password': 'synthetic-only'},
                                         pin_sha256=pin)
                session.login(); session.deadline = float('inf')
                logins = [p for p in device.packets if struct.unpack_from('!I', p, 12)[0] == LOGIN]
                device.packets.clear()
                self.sdk_get(uid); self.alive(uid)
                sdk_get, sdk_alive = device.packets[0], device.packets[1]; device.packets.clear()
                mine_get = session.command(TIME_GET, sdk_get[32:]); mine_alive = session.command(ALIVE)
                with session.wire() as wire:
                    wire.send(session.command(TIME_GET, sdk_get[32:])); mine_status = wire.frame()[1]
                device.packets.clear()
                self.logout(uid); session.close(); time.sleep(.3)
                logouts = list(device.packets); connections = device.report()
            sdk_login, mine_login = logins[0:2], logins[2:4]
            same = {
                'login1_except_rsa_key': len(logins) == 4 and sdk_login[0][:84] == mine_login[0][:84] and len(sdk_login[0]) == len(mine_login[0]),
                'login2_proof': len(logins) == 4 and sdk_login[1] == mine_login[1],
                'time_get_packet': sdk_get == mine_get, 'alive_packet': sdk_alive == mine_alive,
                'native_get_status_1': mine_status == 1,
                'logout_packet': len(logouts) == 2 and logouts[0][:8] == logouts[1][:8] and logouts[0][12:] == logouts[1][12:],
                'every_connection_tls': all(c['tls'] and c['tls_version'] for c in connections),
                'one_request_per_connection_after_login': all(len(c['requests']) == 1 for c in connections
                                                             if c['requests'] and c['requests'][0]['command'] != '0x10000')}
            result = same
            if all(same.values()):
                break  # a tick boundary between the two clients can shift one auth word by one: retry
        result['attempts'] = attempt + 1
        return result

    # -- header-only and short replies -----------------------------------------------------
    SHORT_CASES = ((16, 0, 1), (0, 0, 1), (8, 0, 1), (15, 0, 1), (16, 0, 13), (0, 0, 13), (8, 0, 13),
                   (16, 0, 151), (0, 0, 151), (8, 0, 151), (16, 151, 151), (0, 151, 151), (16, 0, 23), (16, 13, 13))

    def short_replies(self):
        """SDK result for a 16-byte reply with the given (size word, second word, status)."""
        from localcamhub_app.cameras.hikvision import camera_native_ability as ability
        get_ability = self.sdk.fn('NET_DVR_GetDeviceAbility', [I32, U32, C.c_void_p, U32, C.c_void_p, U32], I32)
        xml = ability.request(8, 'AudioVideoCompressInfo', 1)[4:]
        out = {}
        for target, command in (('get_time', TIME_GET), ('ability8', ability.ABILITY_COMMAND)):
            rows = []
            for size, word, status in self.SHORT_CASES:
                header = struct.pack('!4I', size, word, status, 0)
                with TraceDevice(handlers={command: lambda packet, h=header: h}, hold=10) as device:
                    uid, error, _ = self.login(device)
                    if uid < 0:
                        return {'error': 'sdk login refused %d' % error}
                    started = time.monotonic()
                    if target == 'get_time':
                        ok, code = self.sdk_get(uid)
                    else:
                        buffer = C.create_string_buffer(xml); result = C.create_string_buffer(4096)
                        ok = bool(get_ability(uid, 8, buffer, len(xml), result, 4096)); code = 0 if ok else self.sdk.last_error()
                    seconds = round(time.monotonic() - started, 1)
                    self.logout(uid); time.sleep(.2)
                    commands = [struct.unpack_from('!I', p, 12)[0] for p in device.packets]
                rows.append({'size_word': size, 'word2': word, 'status': status, 'ok': ok, 'error': code, 'seconds': seconds,
                             'requests': commands.count(command), 'logins': commands.count(LOGIN) // 2})
            out[target] = rows
        return out

    def run(self):
        data = {'source': 'original HCNetSDK, loopback fake devices only, synthetic values; no MAC, key or body stored',
                'dll_sha256': self.sdk.dll_sha256, 'captured_utc': time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime()),
                'times': 'seconds from the second login reply; device idle timeout 60 s'}
        with TraceDevice() as device:
            data['login_socket'] = self.scenario(device)
        with TraceDevice() as device:
            data['login_socket_long_idle'] = self.scenario(device, wait=(20.0, 1.0, 1.0))
        with tempfile.TemporaryDirectory() as folder:
            cert, key = self_signed(folder)
            context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER); context.load_cert_chain(cert, key)
            for https in (1, 2):
                with TraceDevice(tls_context=context) as device:
                    data['tls_device_https%d' % https] = self.scenario(device, https=https)
                with TraceDevice() as device:
                    data['plain_device_https%d' % https] = self.scenario(device, https=https)
            data['tls_identity'] = self.tls_identity(context, cert)
        data['short_replies'] = self.short_replies()
        self.sdk.cleanup()
        return data


def summary(data):
    lines = []
    for name, case in data.items():
        if not isinstance(case, dict) or 'connections' not in case:
            continue
        lines.append('%s login=%s steps=%s' % (name, case['steps']['login'], {k: v for k, v in case['steps'].items() if k != 'login'}))
        for c in case['connections']:
            lines.append('   conn%d open=%s closed=%s by=%s tls=%s %s req=%s' % (
                c['index'], c['opened'], c['closed'], c['closed_by'], c['tls'], c['tls_version'] or c['tls_error'] or '',
                [(r['command'], r['at'], r.get('prefix'), r.get('keys')) for r in c['requests']]))
    lines.append('tls_identity %s' % data.get('tls_identity'))
    for target, rows in (data.get('short_replies') or {}).items():
        for row in rows if isinstance(rows, list) else [rows]:
            lines.append('short %s %s' % (target, row))
    return '\n'.join(lines)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument('--sdk-dir', required=True); parser.add_argument('--output', default=str(FIXTURE))
    args = parser.parse_args(argv)
    data = Bench(args.sdk_dir).run()
    print(summary(data))
    cio.write_json_atomic(args.output, data, indent=1, sort_keys=True)
    print('written', args.output)
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
