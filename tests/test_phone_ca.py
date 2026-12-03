# Copyright (C) 2026 LocalCamHub contributors; SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""CA locale per i telefoni: vincoli di nome, rinnovo, TLS reale su loopback, rotte e comando."""
import asyncio
import contextlib
import io
import ipaddress
import json
import ssl
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509 import verification
from cryptography.x509.oid import NameOID

from localcamhub_app.server import localcamhub
from localcamhub_app.server import phone_ca

IP = '192.168.1.10'
CONFIG = {'ip': IP, 'lan_network': '192.168.1.0/24', 'port': 9443, 'rtc_port': 8189, 'webrtc_port': 8889,
          'api_port': 9997, 'rtsp_port': 18554}


class Protect:
    """Registra i file protetti e quanti byte avevano al momento della protezione."""

    def __init__(self):
        self.calls = []

    def __call__(self, path):
        self.calls.append((Path(path).name, Path(path).stat().st_size))


def verifier(ca, name, when):
    store = verification.Store([ca])
    return verification.PolicyBuilder().store(store).time(when).build_server_verifier(name)


def forged(ca_key, ca_cert, names, when):
    key = ec.generate_private_key(ec.SECP256R1())
    return (x509.CertificateBuilder().subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, 'forged')]))
            .issuer_name(ca_cert.subject).public_key(key.public_key()).serial_number(x509.random_serial_number())
            .not_valid_before(when - timedelta(days=1)).not_valid_after(when + timedelta(days=30))
            .add_extension(x509.SubjectAlternativeName(names), False)
            .add_extension(x509.BasicConstraints(ca=False, path_length=None), True)
            .add_extension(x509.ExtendedKeyUsage([x509.oid.ExtendedKeyUsageOID.SERVER_AUTH]), False)
            .add_extension(x509.AuthorityKeyIdentifier.from_issuer_public_key(ca_key.public_key()), False)
            .sign(ca_key, hashes.SHA256()))


class Authority(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.base = Path(self.folder.name)
        self.protect = Protect()
        self.now = datetime(2026, 11, 27, 12, 0, tzinfo=timezone.utc)
        self.ca = phone_ca.create(self.base, dict(CONFIG), self.protect, now=self.now)

    def tearDown(self):
        self.folder.cleanup()

    def leaf(self):
        return x509.load_pem_x509_certificate((self.base / phone_ca.LEAF_CERT).read_bytes())

    def test_ca_is_constrained_root_and_keys_are_protected_before_writing(self):
        basic = self.ca.extensions.get_extension_for_class(x509.BasicConstraints)
        self.assertTrue(basic.critical)
        self.assertEqual((basic.value.ca, basic.value.path_length), (True, 0))
        usage = self.ca.extensions.get_extension_for_class(x509.KeyUsage).value
        self.assertTrue(usage.key_cert_sign and usage.crl_sign and not usage.digital_signature)
        constraints = self.ca.extensions.get_extension_for_class(x509.NameConstraints)
        self.assertTrue(constraints.critical)
        self.assertEqual(constraints.value.permitted_subtrees,
                         [x509.IPAddress(ipaddress.IPv4Network('192.168.1.0/24')), x509.DNSName('invalid')])
        self.assertEqual(self.ca.not_valid_after_utc - self.ca.not_valid_before_utc, timedelta(days=3650, minutes=5))
        # Ogni chiave privata viene protetta quando il file e' ancora vuoto.
        self.assertEqual(self.protect.calls, [(phone_ca.CA_KEY, 0), (phone_ca.LEAF_KEY + '.tmp', 0)])
        for name in (phone_ca.CA_CERT, phone_ca.LEAF_CERT):
            self.assertNotIn(b'PRIVATE KEY', (self.base / name).read_bytes())

    def test_leaf_meets_phone_requirements_and_verifies_with_name_constraints(self):
        leaf = self.leaf()
        self.assertEqual(leaf.extensions.get_extension_for_class(x509.SubjectAlternativeName).value.get_values_for_type(x509.IPAddress),
                         [ipaddress.IPv4Address(IP)])
        self.assertEqual(leaf.extensions.get_extension_for_class(x509.ExtendedKeyUsage).value,
                         x509.ExtendedKeyUsage([x509.oid.ExtendedKeyUsageOID.SERVER_AUTH]))
        self.assertFalse(leaf.extensions.get_extension_for_class(x509.BasicConstraints).value.ca)
        self.assertLessEqual(leaf.not_valid_after_utc - leaf.not_valid_before_utc, timedelta(days=825))
        chain = verifier(self.ca, x509.IPAddress(ipaddress.IPv4Address(IP)), self.now).verify(leaf, [])
        self.assertEqual(chain[-1], self.ca)

    def test_constraints_reject_real_names_and_addresses_outside_the_lan(self):
        ca_cert, ca_key = phone_ca.load_ca(self.base)
        # Controllo positivo: lo stesso certificato con un IP della LAN passa, quindi i
        # rifiuti qui sotto vengono dai vincoli di nome e non da altro.
        inside = forged(ca_key, ca_cert, [x509.IPAddress(ipaddress.IPv4Address('192.168.1.50'))], self.now)
        verifier(self.ca, x509.IPAddress(ipaddress.IPv4Address('192.168.1.50')), self.now).verify(inside, [])
        outside = forged(ca_key, ca_cert, [x509.IPAddress(ipaddress.IPv4Address('8.8.8.8'))], self.now)
        with self.assertRaises(verification.VerificationError):
            verifier(self.ca, x509.IPAddress(ipaddress.IPv4Address('8.8.8.8')), self.now).verify(outside, [])
        website = forged(ca_key, ca_cert, [x509.DNSName('www.example.com')], self.now)
        with self.assertRaises(verification.VerificationError):
            verifier(self.ca, x509.DNSName('www.example.com'), self.now).verify(website, [])

    def test_never_overwrites_and_refuses_loopback_or_clashing_ports(self):
        fingerprint = phone_ca.fingerprint(self.ca)
        with self.assertRaises(phone_ca.CAError):
            phone_ca.create(self.base, dict(CONFIG), self.protect)
        self.assertEqual(phone_ca.fingerprint(phone_ca.load_ca(self.base)[0]), fingerprint)
        with tempfile.TemporaryDirectory() as other, self.assertRaises(phone_ca.CAError):
            phone_ca.create(Path(other), dict(CONFIG, ip='127.0.0.1', lan_network='127.0.0.0/8'), self.protect)
        for port in (9443, 8189, 9997, 80, 70000, '9444'):
            with self.assertRaises(phone_ca.CAError, msg=port):
                phone_ca.check_port(CONFIG, port)
        self.assertEqual(phone_ca.check_port(CONFIG, 9444), 9444)

    def test_leaf_renews_before_expiry_on_key_mismatch_and_address_change(self):
        config = dict(CONFIG)
        self.assertEqual(phone_ca.leaf_problem(self.base, config, now=self.now), '')
        self.assertFalse(phone_ca.ensure_leaf(self.base, config, self.protect, now=self.now))
        first = self.leaf()
        later = self.now + timedelta(days=360)
        self.assertEqual(phone_ca.leaf_problem(self.base, config, now=later), 'expiring')
        self.assertTrue(phone_ca.ensure_leaf(self.base, config, self.protect, now=later))
        self.assertNotEqual(self.leaf().serial_number, first.serial_number)
        self.assertEqual(phone_ca.leaf_problem(self.base, config, now=later), '')
        other = ec.generate_private_key(ec.SECP256R1())
        (self.base / phone_ca.LEAF_KEY).write_bytes(other.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                                                        serialization.NoEncryption()))
        self.assertEqual(phone_ca.leaf_problem(self.base, config, now=later), 'key_mismatch')
        moved = dict(config, ip='192.168.1.20')
        self.assertTrue(phone_ca.ensure_leaf(self.base, moved, self.protect, now=later))
        self.assertEqual(self.leaf().extensions.get_extension_for_class(x509.SubjectAlternativeName).value.get_values_for_type(x509.IPAddress),
                         [ipaddress.IPv4Address('192.168.1.20')])
        with self.assertRaises(phone_ca.CAError):
            phone_ca.ensure_leaf(self.base, dict(config, ip='10.0.0.5', lan_network='10.0.0.0/24'), self.protect, now=later)
        (self.base / phone_ca.LEAF_CERT).unlink()
        self.assertEqual(phone_ca.leaf_problem(self.base, moved, now=later), 'missing')

    def test_leaf_never_outlives_the_ca(self):
        near_end = self.ca.not_valid_after_utc - timedelta(days=100)
        cert = phone_ca.issue_leaf(self.base, dict(CONFIG), self.protect, now=near_end)
        self.assertEqual(cert.not_valid_after_utc, self.ca.not_valid_after_utc)
        with self.assertRaises(phone_ca.CAError):
            phone_ca.issue_leaf(self.base, dict(CONFIG), self.protect, now=self.ca.not_valid_after_utc - timedelta(days=10))


class Serving(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.base = Path(self.folder.name)
        self.config = dict(CONFIG, phone_port=9444)
        phone_ca.create(self.base, self.config, Protect())

    async def asyncTearDown(self):
        self.folder.cleanup()

    async def test_phone_trusting_only_the_ca_completes_tls_for_the_server_ip(self):
        async def hello(request):
            return web.Response(text='ok')
        app = web.Application()
        app.router.add_get('/', hello)
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, '127.0.0.1', 0, ssl_context=phone_ca.server_context(self.base))
        await site.start()
        port = site._server.sockets[0].getsockname()[1]
        try:
            # Il "telefono" si fida solo della CA e verifica l'IP del server nel SAN.
            phone = ssl.create_default_context(cafile=str(self.base / phone_ca.CA_CERT))
            reader, writer = await asyncio.open_connection('127.0.0.1', port, ssl=phone, server_hostname=IP)
            writer.write(b'GET / HTTP/1.1\r\nHost: ' + IP.encode() + b'\r\nConnection: close\r\n\r\n')
            self.assertIn(b'ok', await reader.read())
            writer.close()
            with self.assertRaises(ssl.SSLCertVerificationError):
                await asyncio.open_connection('127.0.0.1', port, ssl=phone, server_hostname='192.168.1.99')
            # Rinnovo a caldo: il contesto in uso accetta la nuova coppia per le connessioni nuove.
            context = phone_ca.server_context(self.base)
            phone_ca.issue_leaf(self.base, self.config, Protect())
            phone_ca.load_chain(context, self.base)
        finally:
            await runner.cleanup()

    async def test_routes_serve_only_the_public_ca_and_phone_address(self):
        app = web.Application()
        phone_ca.install(app, self.base, self.config)
        client = TestClient(TestServer(app))
        await client.start_server()
        try:
            response = await client.get('/phone-ca.crt')
            self.assertEqual(response.status, 200)
            self.assertEqual(response.content_type, 'application/x-x509-ca-cert')
            body = await response.read()
            ca = x509.load_der_x509_certificate(body)
            self.assertEqual(ca, phone_ca.load_ca(self.base)[0])
            self.assertNotIn(b'PRIVATE', body)
            details = await (await client.get('/api/phone-ca')).json()
            self.assertEqual(details['url'], 'https://192.168.1.10:9444/video.html')
            self.assertEqual(details['sha256'], phone_ca.fingerprint(ca))
            self.assertEqual(details['download'], '/phone-ca.crt')
            self.assertNotIn('key', json.dumps(details).lower())
        finally:
            await client.close()
        with tempfile.TemporaryDirectory() as empty:
            app = web.Application()
            phone_ca.install(app, Path(empty), self.config)
            client = TestClient(TestServer(app))
            await client.start_server()
            try:
                self.assertEqual((await client.get('/phone-ca.crt')).status, 404)
                self.assertEqual(await (await client.get('/api/phone-ca')).json(), {'available': False})
            finally:
                await client.close()


class Startup(unittest.TestCase):
    def test_phone_listener_is_optional_and_never_blocks_the_gateway(self):
        with tempfile.TemporaryDirectory() as folder:
            base = Path(folder)
            self.assertIsNone(localcamhub.phone_context(base, dict(CONFIG)), 'senza phone_port nessuna seconda porta')
            with self.assertLogs('localcamhub', 'ERROR') as logs:
                self.assertIsNone(localcamhub.phone_context(base, dict(CONFIG, phone_port=9444)))
            self.assertIn('CA locale assente', logs.output[0])
            phone_ca.create(base, dict(CONFIG), Protect())
            with self.assertLogs('localcamhub', 'ERROR'):
                self.assertIsNone(localcamhub.phone_context(base, dict(CONFIG, phone_port=9443)), 'porta in conflitto')
            (base / phone_ca.LEAF_CERT).unlink()
            original, localcamhub.video.protect_private_key = localcamhub.video.protect_private_key, Protect()
            try:
                context = localcamhub.phone_context(base, dict(CONFIG, phone_port=9444))
            finally:
                localcamhub.video.protect_private_key = original
            self.assertIsInstance(context, ssl.SSLContext)
            self.assertTrue((base / phone_ca.LEAF_CERT).is_file(), 'certificato riemesso all avvio')


class Command(unittest.TestCase):
    def test_phone_ca_command_creates_once_and_records_the_port(self):
        with tempfile.TemporaryDirectory() as folder:
            base = Path(folder)
            (base / 'server.json').write_text(json.dumps(CONFIG), encoding='utf-8')
            protect = Protect()
            localcamhub.video.protect_private_key, original = protect, localcamhub.video.protect_private_key
            try:
                out = io.StringIO()
                with contextlib.redirect_stdout(out):
                    localcamhub.main(['--data-dir', folder, 'phone-ca'])
                self.assertIn('Local phone CA created.', out.getvalue())
                self.assertEqual(json.loads((base / 'server.json').read_text('utf-8'))['phone_port'], 9444)
                first = (base / phone_ca.CA_CERT).read_bytes()
                out = io.StringIO()
                with contextlib.redirect_stdout(out):
                    localcamhub.main(['--data-dir', folder, 'phone-ca', '--port', '9445'])
                self.assertIn('kept unchanged', out.getvalue())
                self.assertIn('https://192.168.1.10:9445/video.html', out.getvalue())
                self.assertEqual((base / phone_ca.CA_CERT).read_bytes(), first)
                (base / phone_ca.CA_KEY).unlink()
                with self.assertRaises(phone_ca.CAError):
                    phone_ca.enable(base, 9445, protect)
                self.assertEqual((base / phone_ca.CA_CERT).read_bytes(), first, 'CA incompleta: nessuna sovrascrittura')
            finally:
                localcamhub.video.protect_private_key = original


if __name__ == '__main__':
    unittest.main()
