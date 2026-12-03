# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""camera_native_session_tls: SessionV2 over TLS on a loopback fake camera (self-signed
certificate generated in a temporary folder), against the bench capture of the original
SDK with byHttps. No DLL, no real camera."""
import ast
import datetime as dt
import ipaddress
import json
from pathlib import Path
import socket
import struct
import sys
import ssl
import tempfile
import threading
import unittest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID
from localcamhub_app.cameras.hikvision import camera_native as native
from localcamhub_app.cameras.hikvision import camera_native_session_tls as tls
import test_native_session_v2 as base
from runtime_test_support import RUNTIME_SOURCES, imports_in

FIXTURE = json.loads((Path(__file__).resolve().parent / 'fixtures' / 'test_session_socket_sdk_fixtures.json').read_text(encoding='utf-8'))
_CONNECT = socket.create_connection


def certificate(folder, name='loopback-test'):
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, name)])
    now = dt.datetime.now(dt.timezone.utc)
    cert = (x509.CertificateBuilder().subject_name(subject).issuer_name(subject).public_key(key.public_key())
            .serial_number(x509.random_serial_number()).not_valid_before(now - dt.timedelta(days=1))
            .not_valid_after(now + dt.timedelta(days=2))
            .add_extension(x509.SubjectAlternativeName([x509.IPAddress(ipaddress.ip_address(base.TEST_HOST))]), False)
            .sign(key, hashes.SHA256()))
    cert_path, key_path = Path(folder) / (name + '.crt'), Path(folder) / (name + '.key')
    cert_path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    key_path.write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.TraditionalOpenSSL,
                                           serialization.NoEncryption()))
    return cert_path, key_path, tls.certificate_fingerprint(cert.public_bytes(serialization.Encoding.DER))


class TlsFakeCamera(base.FakeCamera):
    """base.FakeCamera (SDK auth-word check, re-login) served inside TLS on port 8443."""

    def __init__(self, clock, context, **kwargs):
        super().__init__(clock, **kwargs); self.context = context; self.tls_connections = 0; self.plain_connections = 0
        self.counter_lock = threading.Lock()

    def connect(self, address, timeout=None, *args, **kwargs):
        if tuple(address) != (base.TEST_HOST, tls.DEFAULT_TLS_PORT):
            raise AssertionError('Destinazione non sintetica bloccata.')
        return _CONNECT(('127.0.0.1', self.port), timeout)

    def _serve(self, sock):
        sock.settimeout(10)
        try:
            first = sock.recv(1, socket.MSG_PEEK)
        except OSError:
            return
        if first[:1] != b'\x16':
            with self.counter_lock:
                self.plain_connections += 1
            return
        try:
            wrapped = self.context.wrap_socket(sock, server_side=True)
        except (OSError, ssl.SSLError):
            return
        with self.counter_lock:
            self.tls_connections += 1
        super()._serve(wrapped)


class Fixture(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.folder = tempfile.TemporaryDirectory()
        cert, key, cls.pin = certificate(cls.folder.name)
        cls.server_context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER); cls.server_context.load_cert_chain(cert, key)
        cls.cert_path = cert
        _, _, cls.other_pin = certificate(cls.folder.name, 'other')

    @classmethod
    def tearDownClass(cls):
        cls.folder.cleanup()

    def session(self, clock, **kwargs):
        kwargs.setdefault('pin_sha256', self.pin)
        return tls.SessionTls({'host': base.TEST_HOST, 'username': base.USER.decode(), 'password': base.PASSWORD.decode()},
                              mac=base.MAC, clock=clock, **kwargs)


class SdkOverTlsOnTheBench(unittest.TestCase):
    """What the original SDK did with byHttps (tools/session_socket_bench.py)."""

    def test_sdk_closes_the_login_connection_and_opens_one_per_request(self):
        for case in ('login_socket', 'login_socket_long_idle', 'tls_device_https1', 'tls_device_https2'):
            with self.subTest(case=case):
                connections = FIXTURE[case]['connections']
                self.assertTrue(all(step.get('ok') for step in FIXTURE[case]['steps'].values()))
                login = connections[0]
                self.assertEqual([r['command'] for r in login['requests']], ['0x10000', '0x10000'])
                self.assertLessEqual(login['closed'], 0.1)  # closed right after the second reply
                self.assertTrue(login['closed_by'].startswith('client'))
                self.assertEqual([[r['command'] for r in c['requests']] for c in connections[1:]],
                                 [['0x20500'], ['0x10200'], ['0x10100']])

    def test_tls_login_form_and_fallback(self):
        for case in ('tls_device_https1', 'tls_device_https2'):
            self.assertTrue(all(c['tls'] and c['tls_version'] for c in FIXTURE[case]['connections']))
            self.assertEqual(FIXTURE[case]['connections'][0]['requests'][0]['prefix'], '05013d4b00000101')
        self.assertEqual(FIXTURE['plain_device_https1']['steps']['login'], {'ok': False, 'error': 159, 'seconds': 0.0})
        fallback = FIXTURE['plain_device_https2']['connections']
        self.assertTrue(fallback[0]['tls'] and not fallback[0]['requests'])
        self.assertTrue(not fallback[1]['tls'] and fallback[1]['requests'][0]['prefix'] == '05013d4b00000101')

    def test_no_elliptic_curve_key_in_any_login(self):
        for name, case in FIXTURE.items():
            if isinstance(case, dict) and 'connections' in case:
                for connection in case['connections']:
                    for request in connection['requests']:
                        self.assertNotIn('ec', request.get('keys') or [])

    def test_session_tls_was_byte_identical_to_the_sdk(self):
        identity = dict(FIXTURE['tls_identity']); identity.pop('attempts')
        self.assertTrue(identity and all(identity.values()), identity)


class SessionTlsLoopback(Fixture):
    def test_login_get_alive_logout_all_over_tls(self):
        clock = base.Clock()
        with TlsFakeCamera(clock, self.server_context, alive_words=[7]) as camera:
            item = self.session(clock).login(); clock.now += 30
            self.assertEqual(base.get_time(item)[1], 1)
            self.assertEqual(base.alive(item)[1], 1); self.assertEqual(item.auth_seed, 7)
            clock.now += 200
            self.assertEqual(base.get_time(item)[1], 1)
            item.close()
        self.assertEqual(camera.bad_auth, 0); self.assertEqual(camera.plain_connections, 0)
        self.assertEqual(camera.tls_connections, 5)  # login, GET, alive, GET, logout
        self.assertEqual(camera.sequence(), ['login', '0x20500@10203001', '0x10200@10203001', '0x20500@10203001',
                                             '0x10100@10203001'])

    def test_relogin_on_151_and_old_session_logout_over_tls(self):
        clock = base.Clock()
        with TlsFakeCamera(clock, self.server_context, statuses={0x20500: [151]}) as camera:
            item = self.session(clock).login()
            self.assertEqual(base.get_time(item)[1], 1)
            item.close()
        self.assertEqual(item.relogins, 1); self.assertEqual(item.released, [True])
        self.assertEqual(camera.sequence(), ['login', '0x20500@10203001', 'login', '0x10100@10203001',
                                             '0x20500@10203002', '0x10100@10203002'])
        self.assertEqual(camera.plain_connections, 0)

    def test_wrong_pin_refused_before_any_login_byte(self):
        clock = base.Clock()
        with TlsFakeCamera(clock, self.server_context) as camera:
            with self.assertRaises(native.NativeError) as raised:
                self.session(clock, pin_sha256=self.other_pin).login()
        self.assertNotIsInstance(raised.exception, native.NativeRetryableError)
        self.assertEqual(camera.log, [])

    def test_caller_context_with_verification(self):
        clock = base.Clock()
        context = ssl.create_default_context(cafile=str(self.cert_path))
        with TlsFakeCamera(clock, self.server_context) as camera:
            item = self.session(clock, pin_sha256=None, tls_context=context).login()
            self.assertEqual(base.get_time(item)[1], 1); item.close()
        self.assertEqual(camera.bad_auth, 0)
        untrusted = ssl.create_default_context()  # system CAs only: the self-signed cert fails
        with TlsFakeCamera(clock, self.server_context) as camera:
            with self.assertRaises(native.NativeNetworkError):
                self.session(clock, pin_sha256=None, tls_context=untrusted).login()
        self.assertEqual(camera.log, [])

    def test_plain_device_is_not_a_fallback(self):
        clock = base.Clock(); targets = []

        class PlainOnTlsPort(base.FakeCamera):
            def connect(self, address, timeout=None, *args, **kwargs):
                targets.append(tuple(address))
                return _CONNECT(('127.0.0.1', self.port), 2)

            def _serve(self, sock):
                try:
                    sock.recv(4096)  # the ClientHello: a plain device cannot answer it
                except OSError:
                    pass
        with PlainOnTlsPort(clock) as camera:  # plain TCP fake: no TLS on the port
            with self.assertRaises(native.NativeNetworkError):
                self.session(clock).login()
        # Unlike the SDK's byHttps=2 there is no plain retry, and port 8000 is never tried.
        self.assertEqual(targets, [(base.TEST_HOST, tls.DEFAULT_TLS_PORT)])
        self.assertEqual(camera.log, [])

    def test_configuration_refusals(self):
        row = {'host': base.TEST_HOST, 'username': 'u', 'password': 'p'}
        no_verify = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT); no_verify.check_hostname = False; no_verify.verify_mode = ssl.CERT_NONE
        for kwargs in ({}, {'pin_sha256': 'zz'}, {'pin_sha256': self.pin, 'port': 0}, {'pin_sha256': self.pin, 'port': '8443'},
                       {'tls_context': no_verify}, {'tls_context': object()}):
            with self.subTest(kwargs=kwargs), self.assertRaises(native.NativeError):
                tls.SessionTls(row, **kwargs)
        self.assertEqual(tls.SessionTls(row, pin_sha256=self.pin.upper()).tls_pin, self.pin)
        colon = ':'.join(self.pin[i:i + 2] for i in range(0, 64, 2))
        self.assertEqual(tls.SessionTls(row, pin_sha256=colon).tls_pin, self.pin)
        self.assertEqual(tls.SessionTls(row, tls_context=no_verify, pin_sha256=self.pin).tls_port, 8443)

    def row_session(self, clock, pin, **kwargs):
        row = {'host': base.TEST_HOST, 'username': base.USER.decode(), 'password': base.PASSWORD.decode(), 'tls_sha256': pin}
        return tls.SessionTls(row, mac=base.MAC, clock=clock, **kwargs)

    def test_row_tls_sha256_is_the_pin_when_no_argument(self):
        clock = base.Clock()
        with TlsFakeCamera(clock, self.server_context) as camera:
            item = self.row_session(clock, self.pin)
            self.assertEqual((item.tls_pin, item.tls_pin_source), (self.pin, 'row'))
            item.login(); self.assertEqual(base.get_time(item)[1], 1); item.close()
        self.assertEqual(camera.bad_auth, 0); self.assertEqual(camera.plain_connections, 0)
        row = {'host': base.TEST_HOST, 'username': 'u', 'password': 'p'}
        colon = ':'.join(self.pin[i:i + 2] for i in range(0, 64, 2)).upper()
        self.assertEqual(tls.SessionTls({**row, 'tls_sha256': colon}).tls_pin, self.pin)
        # The argument wins over the row; an empty row value is no pin at all.
        explicit = tls.SessionTls({**row, 'tls_sha256': self.other_pin}, pin_sha256=self.pin)
        self.assertEqual((explicit.tls_pin, explicit.tls_pin_source), (self.pin, 'argument'))
        for value in ('', '  ', None):
            with self.subTest(value=value), self.assertRaises(native.NativeError) as raised:
                tls.SessionTls({**row, 'tls_sha256': value})
            self.assertIn('impronta', str(raised.exception))
        with self.assertRaises(native.NativeError):
            tls.SessionTls({**row, 'tls_sha256': 'zz'})

    def test_wrong_row_pin_refused_before_any_credential(self):
        clock = base.Clock(); sent = []

        class Spy:
            def __init__(self, real):
                self._real = real

            def sendall(self, data, *args):
                sent.append(bytes(data)); return self._real.sendall(data, *args)

            def __getattr__(self, name):
                return getattr(self._real, name)
        with TlsFakeCamera(clock, self.server_context) as camera:
            item = self.row_session(clock, self.other_pin, wrap=Spy)
            with self.assertRaises(native.NativeError) as raised:
                item.login()
        self.assertNotIsInstance(raised.exception, native.NativeRetryableError)
        self.assertIn('Certificato', str(raised.exception))
        self.assertEqual(sent, []); self.assertEqual(camera.log, []); self.assertIsNone(item.session_id)
        self.assertEqual(camera.plain_connections, 0)

    def test_server_does_not_use_session_tls(self):
        """Owner decision: no new native hook (routes, workers) before full coverage."""
        blocked_modules = {'camera_native_session_tls', tls.__name__}
        for path in RUNTIME_SOURCES:
            if path.name == 'camera_native_session_tls.py':
                continue
            with self.subTest(module=path.name):
                tree = ast.parse(path.read_text(encoding='utf-8-sig'), filename=str(path))
                self.assertNotIn('camera_native_session_tls', imports_in(tree))
                for node in ast.walk(tree):
                    if not isinstance(node, ast.Call):
                        continue
                    name = node.func.id if isinstance(node.func, ast.Name) else getattr(node.func, 'attr', None)
                    self.assertNotEqual(name, 'SessionTls')
                    if name in {'__import__', 'import_module'} and node.args and isinstance(node.args[0], ast.Constant):
                        self.assertNotIn(node.args[0].value, blocked_modules)

    def test_wrap_hook_sees_plaintext_requests(self):
        clock = base.Clock(); seen = []

        class Spy:
            def __init__(self, real):
                self._real = real

            def sendall(self, data, *args):
                seen.append(bytes(data)[12:16]); return self._real.sendall(data, *args)

            def __getattr__(self, name):
                return getattr(self._real, name)
        with TlsFakeCamera(clock, self.server_context):
            item = self.session(clock, wrap=Spy).login(); base.get_time(item); item.close()
        self.assertEqual([int.from_bytes(c, 'big') for c in seen], [0x10000, 0x10000, 0x20500, 0x10100])


class PhysicalCheckTool(Fixture):
    """tools/session_tls_check.py on the loopback fake: guard, probe, session. No camera."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'tools'))
        import session_tls_check
        cls.check = session_tls_check

    def test_allowlist_excludes_writes_and_alive(self):
        self.assertEqual(self.check.ALLOWED, {0x10000, 0x10100, 0x20500})
        self.assertFalse(self.check.ALLOWED & self.check.prc.DENIED)

    def test_probe_and_session_through_the_guard(self):
        clock = base.Clock(); log = []
        with TlsFakeCamera(clock, self.server_context) as camera, \
                self.check.destination(base.TEST_HOST, tls.DEFAULT_TLS_PORT, connect=camera.connect):
            result = self.check.probe(base.TEST_HOST, tls.DEFAULT_TLS_PORT)
            self.assertEqual(result['certificate_sha256'], self.pin); self.assertTrue(result['tls_accepted'])
            with self.assertRaises(self.check.Refused):
                socket.create_connection((base.TEST_HOST, 8000))
            run = self.check.session_run({'host': base.TEST_HOST, 'username': 'synthetic', 'password': 'synthetic-only'},
                                         tls.DEFAULT_TLS_PORT, self.pin, (10, 60), sleep=lambda s: None, log=log,
                                         mac=base.MAC, clock=clock)
        self.assertEqual(run['login'], {'ok': True}); self.assertEqual([c['get']['status'] for c in run['checks']], [1, 1])
        self.assertEqual(log, [('sent', 0x10000), ('sent', 0x10000), ('sent', 0x20500), ('sent', 0x20500), ('sent', 0x10100)])
        self.assertEqual(camera.plain_connections, 0)

    def test_session_uses_the_ini_pin_when_pin_is_missing(self):
        clock = base.Clock(); log = []
        with tempfile.TemporaryDirectory() as folder:
            ini = Path(folder) / 'ip_cameras.ini'
            colon = ':'.join(self.pin[i:i + 2] for i in range(0, 64, 2)).upper()
            ini.write_text('[camera:pinned]\nhost = %s\nusername = synthetic\npassword = synthetic-only\ntls_sha256 = %s\n\n'
                           '[camera:plain]\nhost = %s\nusername = synthetic\npassword = synthetic-only\n\n'
                           '[camera:bad]\nhost = %s\nusername = synthetic\npassword = synthetic-only\ntls_sha256 = 1234\n'
                           % (base.TEST_HOST, colon, base.TEST_HOST, base.TEST_HOST), encoding='utf-8')
            name, row = self.check.load_camera(str(ini), 'pinned')
            self.assertEqual((name, row['tls_sha256']), ('pinned', self.pin))
            self.assertNotIn('tls_sha256', self.check.load_camera(str(ini), 'plain')[1])
            with self.assertRaises(SystemExit):
                self.check.load_camera(str(ini), 'bad')
        self.assertEqual(self.check.pin_source(None, row), 'ini:tls_sha256')
        self.assertEqual(self.check.pin_source(self.other_pin, row), '--pin')
        self.assertIsNone(self.check.pin_source(None, {'host': base.TEST_HOST}))
        with TlsFakeCamera(clock, self.server_context) as camera, \
                self.check.destination(base.TEST_HOST, tls.DEFAULT_TLS_PORT, connect=camera.connect):
            run = self.check.session_run(row, tls.DEFAULT_TLS_PORT, None, (10,), sleep=lambda s: None, log=log,
                                         mac=base.MAC, clock=clock)
        self.assertEqual(run['pin_source'], 'ini:tls_sha256'); self.assertEqual(run['login'], {'ok': True})
        self.assertEqual([c['get']['status'] for c in run['checks']], [1])
        self.assertEqual(log, [('sent', 0x10000), ('sent', 0x10000), ('sent', 0x20500), ('sent', 0x10100)])

    def test_wrong_ini_pin_sends_nothing(self):
        clock = base.Clock(); log = []
        row = {'host': base.TEST_HOST, 'username': 'synthetic', 'password': 'synthetic-only', 'tls_sha256': self.other_pin}
        with TlsFakeCamera(clock, self.server_context) as camera, \
                self.check.destination(base.TEST_HOST, tls.DEFAULT_TLS_PORT, connect=camera.connect):
            run = self.check.session_run(row, tls.DEFAULT_TLS_PORT, None, (10,), sleep=lambda s: None, log=log,
                                         mac=base.MAC, clock=clock)
        self.assertEqual(run['login'], {'error': 'NativeError'}); self.assertEqual(run['pin_source'], 'ini:tls_sha256')
        self.assertEqual(log, []); self.assertEqual(camera.log, [])

    def test_guard_refuses_before_sending(self):
        received = []

        class Sock:
            def sendall(self, data):
                received.append(data)
        log = []; guarded = self.check.Guarded(Sock(), log)
        with self.assertRaises(self.check.Refused):
            guarded.sendall(struct.pack('!4I', 32, 0x63000000, 0, 0x10200) + bytes(16))
        with self.assertRaises(self.check.Refused):
            guarded.sendall(b'\0' * 20)
        self.assertEqual(received, []); self.assertEqual(log, [('refused', 0x10200)])

    def test_owner_flags(self):
        with self.assertRaises(SystemExit):
            self.check.main(['--ini', 'x.ini', '--camera', 'c', '--output', 'out.json'])
        with self.assertRaises(SystemExit):
            self.check.main(['--ini', 'x.ini', '--camera', 'c', '--output', str(Path(__file__).resolve().parents[1] / 'o.json'),
                             '--owner-go-ahead'])


if __name__ == '__main__':
    unittest.main()
