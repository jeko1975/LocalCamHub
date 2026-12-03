# Copyright (C) 2026 LocalCamHub contributors; SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Server MCP contro un gateway /api/v1 finto su HTTPS locale: niente rete reale, niente telecamere."""
import argparse
import asyncio
import importlib.util
import ipaddress
import json
import os
import ssl
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

from aiohttp import web
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID

from localcamhub_app.client import localcamhub_mcp as lm

HAS_MCP = importlib.util.find_spec('mcp') is not None
TOKEN = 'lch_0123456789ab_' + 'A' * 21 + '-' + 'b' * 20 + '_'
OTHER_TOKEN = 'lch_ba9876543210_' + 'Z' * 43
JPEG = b'\xff\xd8\xff\xe0' + b'\x00\x10JFIF\x00' + b'x' * 64 + b'\xff\xd9'
ALL_SCOPES = sorted(lm.SCOPES)


def make_certificate(directory, name, address='127.0.0.1'):
    """Come video_server.init_config: autofirmato, SAN = IP, CA:FALSE, serverAuth."""
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, 'LocalCamHub LAN')])
    now = datetime.now(timezone.utc)
    cert = (x509.CertificateBuilder().subject_name(subject).issuer_name(subject)
            .public_key(key.public_key()).serial_number(x509.random_serial_number())
            .not_valid_before(now - timedelta(minutes=5)).not_valid_after(now + timedelta(days=365))
            .add_extension(x509.SubjectAlternativeName([x509.IPAddress(ipaddress.ip_address(address))]), False)
            .add_extension(x509.BasicConstraints(ca=False, path_length=None), True)
            .add_extension(x509.ExtendedKeyUsage([x509.oid.ExtendedKeyUsageOID.SERVER_AUTH]), False)
            .sign(key, hashes.SHA256()))
    cert_path, key_path = Path(directory) / f'{name}.crt', Path(directory) / f'{name}.key'
    cert_path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    key_path.write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                           serialization.NoEncryption()))
    return cert_path, key_path


CAMERA = {'id': 'cortile', 'label': 'Cortile', 'provider': 'onvif', 'model': 'X1', 'enabled': True,
          'configured': True, 'lenses': 1, 'capabilities': {'ptz': True},
          'channels': [{'lens': 1, 'label': 'Main', 'ready': True}],
          'permissions': {'snapshot': True, 'events': True, 'recordings': True, 'plates': True,
                          'ptz': True, 'settings': True},
          # Non dovrebbe mai arrivare dall'API: il server MCP deve comunque filtrarlo.
          'password': 'camera-secret-1', 'rtsp': 'rtsp://admin:camera-secret-2@192.0.2.5/stream'}


class FakeGateway:
    """Gateway /api/v1 minimo, con le stesse forme del contratto."""

    def __init__(self, token=TOKEN, scopes=ALL_SCOPES, plates_enabled=True):
        self.token, self.scopes, self.plates_enabled = token, list(scopes), plates_enabled
        self.requests = []
        self.snapshot_type = 'image/jpeg'
        app = web.Application()
        app.middlewares.append(self.auth)
        r = app.router
        r.add_get('/api/v1/token', self.token_info)
        r.add_get('/api/v1/status', lambda q: web.json_response(
            {'service': 'LOCALCAMHUB_V1', 'api_version': '1', 'time': '2026-11-27T10:00:00+01:00',
             'engine': 'ok', 'cameras': {'total': 1, 'ready': 1}}))
        r.add_get('/api/v1/cameras', lambda q: web.json_response({'items': [CAMERA]}))
        r.add_get('/api/v1/cameras/{id}', self.camera)
        r.add_get('/api/v1/cameras/{id}/snapshot', self.snapshot)
        r.add_get('/api/v1/events', lambda q: web.json_response({'items': [
            {'id': 'e1', 'type': 'motion', 'time': '2026-11-27T09:00:00+01:00', 'camera': 'cortile', 'lens': 1,
             'label': 'Cortile', 'start': '2026-11-27T09:00:00+01:00', 'end': '2026-11-27T09:00:20+01:00'}]}))
        r.add_post('/api/v1/plates/search', lambda q: web.json_response({'items': [
            {'id': 'p1', 'camera': 'cortile', 'label': 'Cortile', 'lens': 1, 'time': '2026-11-27T09:01:00+01:00',
             'plate': 'AB123CD', 'confidence': 0.93, 'image': True}], 'truncated': False}))
        r.add_get('/api/v1/plates/{id}/image', lambda q: web.Response(body=JPEG, content_type='image/jpeg'))
        r.add_get('/api/v1/cameras/{id}/recordings', lambda q: web.json_response({'items': [
            {'id': 'r1', 'camera': 'cortile', 'start': '2026-11-27T08:00:00+01:00',
             'end': '2026-11-27T08:05:00+01:00', 'size': 1234, 'lens': 1, 'format': 'mp4',
             'source': 'continuous', 'download': '/api/v1/recordings/r1'}], 'truncated': False}))
        r.add_get('/api/v1/diagnostics', lambda q: web.json_response({
            'version': '0.1', 'onvif': {'user': 'admin', 'Password': 'camera-secret-3', 'api_key': 'k-secret'},
            'log': [f'request with Bearer {self.token} failed', 'rtsp://admin:camera-secret-4@192.0.2.9/'],
            'client_secret': 'x'}))
        r.add_get('/api/v1/cameras/{id}/settings', lambda q: web.json_response(
            {'groups': [{'name': 'image', 'values': {'brightness': 50}}], 'unavailable': [], 'errors': [],
             'lenses': 1, 'model': 'X1'}))
        r.add_get('/api/v1/cameras/{id}/ptz', lambda q: web.json_response(
            {'pan_tilt': True, 'zoom': True, 'presets': [{'token': 'preset_1', 'name': 'Cancello'}]}))
        r.add_post('/api/v1/cameras/{id}/ptz', lambda q: web.json_response({'ok': True, 'message': 'moved'}))
        r.add_get('/api/v1/limited', lambda q: self.error(429, 'rate_limited', 'Slow down.',
                                                          headers={'Retry-After': '7'}))
        r.add_get('/api/v1/denied', lambda q: self.error(403, 'insufficient_scope', 'Scope ptz required.'))
        r.add_get('/api/v1/redirect', lambda q: web.Response(status=302, headers={'Location': 'https://192.0.2.1/'}))
        r.add_get('/api/v1/big', lambda q: web.json_response({'x': 'y' * 5000}))
        self.app = app

    @staticmethod
    def error(status, code, message, headers=None):
        return web.json_response({'error': {'status': status, 'code': code, 'message': message}},
                                 status=status, headers=headers)

    @web.middleware
    async def auth(self, request, handler):
        body = await request.text() if request.can_read_body else ''
        self.requests.append({'method': request.method, 'path': request.path, 'query': dict(request.query),
                              'query_string': request.query_string,
                              'authorization': request.headers.get('Authorization'), 'body': body})
        presented = request.headers.get('Authorization', '')
        if presented != f'Bearer {self.token}':
            # Un gateway difettoso che ripete il token ricevuto: non deve arrivare all'AI.
            return self.error(401, 'unauthorized', f'Invalid token {presented[7:]}')
        return await handler(request)

    async def token_info(self, request):
        return web.json_response({'id': '0123456789ab', 'name': 'claude', 'user': {'name': 'Admin', 'login': 'admin'},
                                  'scopes': self.scopes, 'expires': '2027-01-01T00:00:00+00:00',
                                  'plates_enabled': self.plates_enabled})

    async def camera(self, request):
        if request.match_info['id'] != 'cortile':
            return self.error(404, 'not_found', 'Camera not found.')
        return web.json_response(CAMERA)

    async def snapshot(self, request):
        return web.Response(body=JPEG, content_type=self.snapshot_type)


class _TempCerts:
    @classmethod
    def setUpClass(cls):
        cls._temp = tempfile.TemporaryDirectory()
        base = Path(cls._temp.name)
        cls.cert, cls.key = make_certificate(base, 'server')
        cls.other_cert, _ = make_certificate(base, 'other')
        cls.wrong_host_cert, cls.wrong_host_key = make_certificate(base, 'wronghost', '192.0.2.77')
        cls.base = base

    @classmethod
    def tearDownClass(cls):
        cls._temp.cleanup()


class GatewayCase(_TempCerts, unittest.IsolatedAsyncioTestCase):
    scopes = ALL_SCOPES
    server_cert = 'cert'

    async def asyncSetUp(self):
        self.fake = FakeGateway(scopes=self.scopes)
        context = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
        if self.server_cert == 'cert':
            context.load_cert_chain(self.cert, self.key)
        else:
            context.load_cert_chain(self.wrong_host_cert, self.wrong_host_key)
        self.runner = web.AppRunner(self.fake.app)
        await self.runner.setup()
        site = web.TCPSite(self.runner, '127.0.0.1', 0, ssl_context=context)
        await site.start()
        self.port = self.runner.addresses[0][1]
        self.url = f'https://127.0.0.1:{self.port}'
        self.gateway = lm.Gateway(self.url, TOKEN, ca_file=self.cert, timeout=10)

    async def asyncTearDown(self):
        await self.gateway.close()
        await self.runner.cleanup()

    def assertNoSecret(self, text):
        text = text if isinstance(text, str) else json.dumps(text)
        for secret in (TOKEN, OTHER_TOKEN, 'camera-secret', 'k-secret'):
            self.assertNotIn(secret, text)


class TlsAndAuth(GatewayCase):
    async def test_tls_verified_with_the_gateway_certificate(self):
        info = await self.gateway.token_info()
        self.assertEqual(info['scopes'], ALL_SCOPES)
        self.assertTrue(info['plates_enabled'])

    async def test_tls_fails_with_a_different_certificate(self):
        async with lm.Gateway(self.url, TOKEN, ca_file=self.other_cert) as gateway:
            with self.assertRaises(lm.GatewayError) as caught:
                await gateway.token_info()
        self.assertIn('TLS certificate verification failed', str(caught.exception))
        self.assertNoSecret(str(caught.exception))
        self.assertEqual(self.fake.requests, [])

    async def test_tls_fails_without_ca_file_for_a_self_signed_gateway(self):
        async with lm.Gateway(self.url, TOKEN) as gateway:
            with self.assertRaises(lm.GatewayError):
                await gateway.token_info()
        self.assertEqual(self.fake.requests, [])

    def test_ssl_context_cannot_be_weakened(self):
        context = lm.make_ssl_context(self.cert)
        self.assertEqual(context.verify_mode, ssl.CERT_REQUIRED)
        self.assertTrue(context.check_hostname)
        weak = ssl.create_default_context()
        weak.check_hostname = False
        weak.verify_mode = ssl.CERT_NONE
        with self.assertRaises(ValueError):
            lm.Gateway('https://127.0.0.1:9443', TOKEN, ssl_context=weak)

    async def test_bearer_header_sent_and_token_never_in_query(self):
        tools = lm.LocalCamHubTools(self.gateway, await self.gateway.token_info())
        await tools.recent_events(camera='cortile', limit=10)
        for request in self.fake.requests:
            self.assertEqual(request['authorization'], f'Bearer {TOKEN}')
            self.assertNotIn(TOKEN, request['query_string'])
            self.assertNotIn('lch_', request['query_string'])
        self.assertEqual(self.fake.requests[-1]['query'],
                         {'types': 'motion,plate', 'limit': '10', 'camera': 'cortile'})

    async def test_401_translated_without_the_token(self):
        async with lm.Gateway(self.url, OTHER_TOKEN, ca_file=self.cert) as gateway:
            with self.assertRaises(lm.GatewayError) as caught:
                await gateway.token_info()
        error = caught.exception
        self.assertEqual((error.status, error.code), (401, 'unauthorized'))
        self.assertIn('401', str(error))
        self.assertNoSecret(str(error))
        self.assertNoSecret(repr(error.args))

    async def test_403_and_429_translated(self):
        with self.assertRaises(lm.GatewayError) as caught:
            await self.gateway.get_json('/denied')
        self.assertEqual((caught.exception.status, caught.exception.code), (403, 'insufficient_scope'))
        self.assertIn('scope', str(caught.exception))
        with self.assertRaises(lm.GatewayError) as caught:
            await self.gateway.get_json('/limited')
        self.assertEqual((caught.exception.status, caught.exception.code, caught.exception.retry_after),
                         (429, 'rate_limited', 7))
        self.assertIn('Retry after 7 seconds', str(caught.exception))

    async def test_404_redirect_and_oversized_responses(self):
        tools = lm.LocalCamHubTools(self.gateway)
        with self.assertRaises(lm.GatewayError) as caught:
            await tools.camera_status('missing')
        self.assertEqual(caught.exception.status, 404)
        with self.assertRaises(lm.GatewayError) as caught:
            await self.gateway.get_json('/redirect')
        self.assertIn('redirect', str(caught.exception))
        self.assertEqual([r['path'] for r in self.fake.requests].count('/api/v1/redirect'), 1)
        self.gateway.max_json_bytes = 1024
        with self.assertRaises(lm.GatewayError) as caught:
            await self.gateway.get_json('/big')
        self.assertIn('too large', str(caught.exception))

    def test_repr_hides_the_token(self):
        self.assertNotIn(TOKEN, repr(self.gateway))
        config = lm.Config(url=self.url, token=TOKEN)
        self.assertNotIn(TOKEN, repr(config))


class WrongHost(GatewayCase):
    server_cert = 'wrong_host'

    async def test_certificate_for_another_ip_is_rejected(self):
        # Fidarsi del certificato giusto non basta: l'IP deve essere nel SAN.
        async with lm.Gateway(self.url, TOKEN, ca_file=self.wrong_host_cert) as gateway:
            with self.assertRaises(lm.GatewayError) as caught:
                await gateway.token_info()
        self.assertIn('TLS', str(caught.exception))
        self.assertEqual(self.fake.requests, [])


class Tools(GatewayCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.tools = lm.LocalCamHubTools(self.gateway, await self.gateway.token_info())

    async def test_snapshot_is_jpeg_and_other_types_are_refused(self):
        data = await self.tools.get_snapshot('cortile', 1)
        self.assertEqual(data, JPEG)
        self.assertEqual(self.fake.requests[-1]['query'], {'lens': '1'})
        self.fake.snapshot_type = 'text/html'
        with self.assertRaises(lm.GatewayError):
            await self.tools.get_snapshot('cortile')
        self.assertEqual(await self.tools.get_plate_image('p1'), JPEG)

    async def test_outputs_never_contain_credentials(self):
        outputs = [await self.tools.list_cameras(), await self.tools.camera_status('cortile'),
                   await self.tools.diagnostics(), await self.tools.cameras_json()]
        for output in outputs:
            self.assertNoSecret(output)
        diagnostics = outputs[2]['diagnostics']
        self.assertEqual(diagnostics['onvif']['Password'], lm.REDACTED)
        self.assertEqual(diagnostics['onvif']['user'], 'admin')
        self.assertEqual(diagnostics['client_secret'], lm.REDACTED)
        self.assertEqual(outputs[0]['cameras'][0]['label'], 'Cortile')
        self.assertIn('rtsp://[redacted]@192.0.2.5/stream', outputs[0]['cameras'][0]['rtsp'])

    async def test_events_plates_clips_settings(self):
        events = await self.tools.recent_events(types='motion', since='2026-11-27T00:00:00Z')
        self.assertEqual(events['events'][0]['type'], 'motion')
        self.assertEqual(self.fake.requests[-1]['query']['since'], '2026-11-27T00:00:00Z')
        plates = await self.tools.search_plate('ab 12-3', camera='cortile', limit=5)
        self.assertEqual(plates['plates'][0]['plate'], 'AB123CD')
        self.assertEqual(json.loads(self.fake.requests[-1]['body']),
                         {'query': 'AB123', 'limit': 5, 'camera': 'cortile'})
        clips = await self.tools.list_clips('cortile')
        query = self.fake.requests[-1]['query']
        span = datetime.fromisoformat(query['end']) - datetime.fromisoformat(query['start'])
        self.assertEqual(span, timedelta(hours=24))
        self.assertEqual(clips['clips'][0]['download'], '/api/v1/recordings/r1')
        self.assertFalse(any(r['path'].startswith('/api/v1/recordings/') for r in self.fake.requests))
        settings = await self.tools.camera_settings('cortile', 1)
        self.assertEqual(settings['settings']['model'], 'X1')

    async def test_invalid_arguments_are_refused_before_any_request(self):
        before = len(self.fake.requests)
        cases = [self.tools.get_snapshot('../token'), self.tools.get_snapshot('cortile', 0),
                 self.tools.recent_events(types='door'), self.tools.recent_events(limit=500),
                 self.tools.recent_events(since='yesterday'), self.tools.search_plate('AB*12'),
                 self.tools.search_plate('A' * 13), self.tools.list_clips('a/b'),
                 self.tools.ptz_control('cortile', 'spin'),
                 self.tools.ptz_control('cortile', 'move', direction='sideways'),
                 self.tools.ptz_control('cortile', 'move', direction='left', speed=2),
                 self.tools.ptz_control('cortile', 'move', direction='left', duration=3),
                 self.tools.ptz_control('cortile', 'preset')]
        for coro in cases:
            with self.assertRaises(ValueError):
                await coro
        self.assertEqual(len(self.fake.requests), before)

    async def test_ptz_bodies_follow_the_contract(self):
        info = await self.tools.ptz_info('cortile')
        self.assertEqual(info['ptz']['presets'][0]['token'], 'preset_1')
        result = await self.tools.ptz_control('cortile', 'move', direction='left', speed=0.5, duration=0.2)
        self.assertEqual(result, {'ok': True, 'message': 'moved'})
        self.assertEqual(json.loads(self.fake.requests[-1]['body']),
                         {'action': 'move', 'lens': 1, 'direction': 'left', 'speed': 0.5, 'duration': 0.2})
        await self.tools.ptz_control('cortile', 'preset', preset='preset_1')
        self.assertEqual(json.loads(self.fake.requests[-1]['body']),
                         {'action': 'preset', 'lens': 1, 'preset': 'preset_1'})
        await self.tools.ptz_control('cortile', 'stop')
        self.assertEqual(json.loads(self.fake.requests[-1]['body']), {'action': 'stop', 'lens': 1})

    async def test_probe_returns_none_on_failure(self):
        bad = lm.Gateway(self.url, OTHER_TOKEN, ca_file=self.cert)
        with self.assertLogs('localcamhub_mcp', 'WARNING') as logs:
            self.assertIsNone(await lm.probe_token(bad))
        self.assertNoSecret('\n'.join(logs.output))
        self.assertEqual((await lm.probe_token(self.gateway))['scopes'], ALL_SCOPES)


class Registration(unittest.TestCase):
    def test_tools_follow_scopes(self):
        everything = lm.allowed_tools({'scopes': ALL_SCOPES, 'plates_enabled': True})
        self.assertEqual(everything, [spec.name for spec in lm.TOOL_SPECS])
        no_ptz = lm.allowed_tools({'scopes': [s for s in ALL_SCOPES if s != 'ptz'], 'plates_enabled': True})
        self.assertNotIn('ptz_control', no_ptz)
        self.assertNotIn('ptz_info', no_ptz)
        self.assertEqual(lm.allowed_tools({'scopes': ['snapshot']}), ['get_snapshot'])
        self.assertEqual(lm.allowed_tools({'scopes': ['cameras:read']}), ['list_cameras', 'camera_status'])
        self.assertNotIn('search_plate', lm.allowed_tools({'scopes': ALL_SCOPES, 'plates_enabled': False}))
        self.assertFalse(lm.cameras_resource_allowed({'scopes': ['snapshot']}))

    def test_failed_probe_registers_read_only_tools_without_ptz(self):
        names = lm.allowed_tools(None)
        self.assertNotIn('ptz_control', names)
        self.assertNotIn('ptz_info', names)
        specs = {spec.name: spec for spec in lm.TOOL_SPECS}
        self.assertTrue(all(specs[name].read_only for name in names))
        self.assertIn('list_cameras', names)

    def test_only_ptz_control_is_not_read_only(self):
        self.assertEqual([s.name for s in lm.TOOL_SPECS if not s.read_only], ['ptz_control'])

    def test_default_event_types_follow_plate_scope(self):
        self.assertEqual(lm.LocalCamHubTools(None, {'scopes': ['events:read']}).default_event_types, 'motion')
        self.assertEqual(lm.LocalCamHubTools(None, {'scopes': ['events:read', 'plates:read']}).default_event_types,
                         'motion,plate')


class Configuration(unittest.TestCase):
    def test_only_https_origins_are_accepted(self):
        self.assertEqual(lm.validate_base_url('https://192.168.1.10:9443/'), 'https://192.168.1.10:9443')
        self.assertEqual(lm.validate_base_url('HTTPS://Gateway.Local:9443'), 'https://gateway.local:9443')
        for url in ['http://192.168.1.10:9443', 'https://user:pw@192.168.1.10:9443', 'https://@192.168.1.10',
                    'https://192.168.1.10:9443/api/v1', 'https://192.168.1.10:9443?x=1',
                    'https://192.168.1.10:9443#f', 'https://192.168.1.10:99999', 'https://', '',
                    'ftp://192.168.1.10', 'https://192.168.1.10 :9443', '//192.168.1.10:9443']:
            with self.assertRaises(ValueError, msg=url):
                lm.validate_base_url(url)
        with self.assertRaises(ValueError):
            lm.Gateway('http://127.0.0.1:9443', TOKEN)

    def test_token_format_is_checked_without_echoing_it(self):
        with self.assertRaises(ValueError) as caught:
            lm.validate_token('lch_123_secret-value')
        self.assertNotIn('secret-value', str(caught.exception))
        with self.assertRaises(ValueError):
            lm.validate_token(TOKEN + '\r\nX-Evil: 1')

    def test_config_prefers_the_token_file(self):
        with tempfile.TemporaryDirectory() as temp:
            token_file = Path(temp) / 'token.txt'
            token_file.write_text('﻿' + TOKEN + '\n', encoding='utf-8')
            ca = Path(temp) / 'server.crt'
            ca.write_text('placeholder', encoding='utf-8')
            env = {'LOCALCAMHUB_URL': 'https://192.168.1.10:9443', 'LOCALCAMHUB_TOKEN_FILE': str(token_file),
                   'LOCALCAMHUB_TOKEN': OTHER_TOKEN, 'LOCALCAMHUB_CA_FILE': str(ca)}
            config = lm.load_config(lm.parse_args([]), env)
            self.assertEqual(config.token, TOKEN)
            self.assertEqual(config.ca_file, ca)
            self.assertFalse(config.http)
            self.assertEqual(config.port, lm.DEFAULT_HTTP_PORT)
            env.pop('LOCALCAMHUB_TOKEN_FILE')
            self.assertEqual(lm.load_config(lm.parse_args(['--http', '--port', '9000']), env).token, OTHER_TOKEN)
            token_file.write_text('not-a-token', encoding='utf-8')
            with self.assertRaises(lm.ConfigError) as caught:
                lm.load_config(lm.parse_args(['--token-file', str(token_file)]), env)
            self.assertNotIn('not-a-token', str(caught.exception))
            with self.assertRaises(lm.ConfigError):
                lm.load_config(lm.parse_args([]), {'LOCALCAMHUB_URL': 'https://192.168.1.10:9443'})
            with self.assertRaises(lm.ConfigError):
                lm.load_config(lm.parse_args([]), {**env, 'LOCALCAMHUB_URL': 'http://192.168.1.10:9443'})
            with self.assertRaises(lm.ConfigError):
                lm.load_config(lm.parse_args(['--port', '80']), env)

    def test_token_on_the_command_line_is_refused(self):
        with mock.patch('sys.stderr'):
            self.assertEqual(lm.main(['--url', 'https://192.168.1.10:9443', TOKEN]), 2)
            self.assertEqual(lm.main(['--token=abc']), 2)
            with self.assertRaises(SystemExit):
                lm.parse_args(['--token', 'abc'])

    def test_missing_sdk_has_a_clear_message(self):
        with mock.patch.dict('sys.modules', {'mcp': None, 'mcp.server': None, 'mcp.server.mcpserver': None,
                                             'mcp.server.fastmcp': None, 'mcp.types': None}):
            with self.assertRaises(lm.McpUnavailableError) as caught:
                lm.load_sdk()
        self.assertIn('localcamhub[mcp]', str(caught.exception))

    def test_sanitize_is_recursive_and_keeps_ordinary_fields(self):
        data = {'a': [{'Token': 'x', 'access_token': 'y', 'cookie': 'z', 'note': f'see {TOKEN}'}],
                'tokens_used': 3, 'label': 'Ingresso', 'username': 'admin'}
        clean = lm.sanitize(data, (TOKEN,))
        self.assertEqual(clean['a'][0], {'Token': lm.REDACTED, 'access_token': lm.REDACTED, 'cookie': lm.REDACTED,
                                         'note': f'see {lm.REDACTED}'})
        self.assertEqual(clean['tokens_used'], 3)
        self.assertEqual(clean['label'], 'Ingresso')


@unittest.skipUnless(HAS_MCP, 'pacchetto mcp non installato (extra opzionale localcamhub[mcp])')
class McpServer(GatewayCase):
    @staticmethod
    def _blocks(result):
        # mcp 1.x: lista di blocchi o tupla (blocchi, structured); mcp 2.x: CallToolResult o lista.
        if isinstance(result, tuple):
            result = result[0]
        return list(getattr(result, 'content', result))

    async def _server(self, scopes):
        self.fake.scopes = scopes
        info = await self.gateway.token_info()
        return lm.build_server(self.gateway, info)

    async def test_tools_and_annotations_follow_scopes(self):
        server = await self._server([s for s in ALL_SCOPES if s != 'ptz'])
        tools = {tool.name: tool for tool in await server.list_tools()}
        self.assertNotIn('ptz_control', tools)
        self.assertNotIn('ptz_info', tools)
        self.assertIn('get_snapshot', tools)
        for tool in tools.values():
            self.assertTrue(tool.annotations.readOnlyHint if hasattr(tool.annotations, 'readOnlyHint')
                            else tool.annotations.read_only_hint)
        resources = [str(r.uri) for r in await server.list_resources()]
        self.assertIn('localcamhub://cameras', resources)

        server = await self._server(ALL_SCOPES)
        tools = {tool.name: tool for tool in await server.list_tools()}
        ptz = tools['ptz_control'].annotations.model_dump(by_alias=True)
        self.assertFalse(ptz['readOnlyHint'])
        self.assertTrue(ptz['destructiveHint'])
        snapshot = tools['get_snapshot'].annotations.model_dump(by_alias=True)
        self.assertTrue(snapshot['readOnlyHint'])
        self.assertFalse(snapshot['destructiveHint'])
        self.assertIn('lens', tools['get_snapshot'].inputSchema['properties'] if hasattr(tools['get_snapshot'], 'inputSchema')
                      else tools['get_snapshot'].input_schema['properties'])

        server = await self._server(['snapshot'])
        self.assertEqual([tool.name for tool in await server.list_tools()], ['get_snapshot'])
        self.assertEqual(list(await server.list_resources()), [])

    async def test_snapshot_tool_returns_a_jpeg_image(self):
        server = await self._server(ALL_SCOPES)
        blocks = self._blocks(await server.call_tool('get_snapshot', {'camera': 'cortile'}))
        images = [b for b in blocks if getattr(b, 'type', None) == 'image']
        self.assertEqual(len(images), 1)
        mime = getattr(images[0], 'mimeType', None) or getattr(images[0], 'mime_type', None)
        self.assertEqual(mime, 'image/jpeg')
        import base64
        self.assertEqual(base64.b64decode(images[0].data), JPEG)

    async def test_json_tool_output_and_errors_hold_no_secrets(self):
        server = await self._server(ALL_SCOPES)
        blocks = self._blocks(await server.call_tool('diagnostics', {}))
        text = ''.join(getattr(b, 'text', '') for b in blocks)
        self.assertIn('[redacted]', text)
        self.assertNoSecret(text)
        self.fake.token = OTHER_TOKEN  # il gateway ora rifiuta il nostro token
        try:
            result = await server.call_tool('list_cameras', {})
        except Exception as exc:  # mcp 1.x/2.x: ToolError sollevato da call_tool
            message = str(exc)
        else:
            message = ''.join(getattr(b, 'text', '') for b in self._blocks(result))
        self.assertIn('401', message)
        self.assertNoSecret(message)


if __name__ == '__main__':
    unittest.main()
