# Copyright (C) 2026 LocalCamHub contributors; SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""API v1: token, scope, revoca, limiti, audit, eventi, webhook firmati e permessi per telecamera.

Solo dati finti e cartelle temporanee: nessuna telecamera e nessun server reale.
"""
import asyncio
from datetime import datetime, timedelta, timezone
import hashlib
import hmac
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from aiohttp.test_utils import TestClient, TestServer

from localcamhub_app.server import access_registry as access
from localcamhub_app.server import access_routes
from localcamhub_app.server import api_tokens
from localcamhub_app.server import api_v1
from localcamhub_app.server import motion_recording
from localcamhub_app.server import video_server as video
import test_access as fixtures

ACL = {'all': [], 'cameras': {'ip:test': ['view', 'recordings', 'ptz', 'configure'], 'ip:viewonly': ['view']}}
ROWS = {'test': fixtures.ROW, 'viewonly': {**fixtures.ROW, 'label': 'Solo vista', 'host': '192.168.1.56'},
        'hidden': {**fixtures.ROW, 'label': 'Nascosta', 'host': '192.168.1.57'}}
JPEG = b'\xff\xd8\xff\xe0' + b'0' * 32 + b'\xff\xd9'
ALL = list(api_tokens.SCOPES)


def secret_of(token):
    """Parte segreta intera (43 caratteri). Non usare split('_'): il segreto urlsafe puo' contenere '_'
    e un frammento corto comparirebbe per caso nel log, rendendo il test instabile."""
    return api_tokens.TOKEN_RE.fullmatch(token).group(2)


def user(registry, login='integra', acl=ACL, plates=True, enabled=True):
    registry.administer({'revision': registry.data['revision'], 'action': 'user', 'name': 'Integrazione ' + login, 'login': login,
                         'enabled': enabled, 'password': '', 'access_admin': False, 'acl': acl, 'plates_enabled': plates})
    return next(u['id'] for u in registry.data['users'].values() if u['login'] == login)


class StoreTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        base = Path(self.temp.name)
        self.now = [1_800_000_000.0]
        self.registry = access.Registry(base / 'access.json')
        self.user = user(self.registry)
        self.protected = []
        self.store = api_tokens.Store(base / 'api_integrations.json', lambda p: self.protected.append((p.name, p.read_bytes())),
                                      clock=lambda: self.now[0], server_ip='192.168.1.10')

    def tearDown(self):
        self.temp.cleanup()

    def create(self, scopes=('cameras:read',), days=30, **extra):
        return self.store.create({'revision': self.store.data['revision'], 'name': 'Prova', 'user_id': self.user,
                                  'scopes': list(scopes), 'days': days, **extra}, self.registry)

    def test_only_hash_is_stored_and_file_is_protected_before_writing(self):
        token, item = self.create()
        raw = self.store.path.read_text('utf-8')
        self.assertNotIn(token, raw)
        self.assertIn(hashlib.sha256(token.encode()).hexdigest(), raw)
        self.assertNotIn('hash', item)
        self.assertTrue(self.protected and self.protected[0][1] == b'')
        self.assertIsNotNone(self.store.authenticate(token, self.registry))
        reopened = api_tokens.Store(self.store.path, clock=lambda: self.now[0])
        self.assertIsNotNone(reopened.authenticate(token, self.registry))

    def test_wrong_revoked_expired_and_disabled_user_tokens_fail(self):
        token, item = self.create(days=1)
        self.assertIsNone(self.store.authenticate(token[:-1] + ('A' if token[-1] != 'A' else 'B'), self.registry))
        self.assertIsNone(self.store.authenticate('Bearer ' + token, self.registry))
        self.now[0] += 86401
        self.assertIsNone(self.store.authenticate(token, self.registry))
        self.now[0] -= 86401
        u = self.registry.data['users'][self.user]
        self.registry.administer({'revision': self.registry.data['revision'], 'action': 'user', 'id': self.user, 'name': u['name'], 'login': u['login'],
                                  'enabled': False, 'password': '', 'access_admin': False, 'acl': ACL})
        self.assertIsNone(self.store.authenticate(token, self.registry))
        self.registry.administer({'revision': self.registry.data['revision'], 'action': 'user', 'id': self.user, 'name': u['name'], 'login': u['login'],
                                  'enabled': True, 'password': '', 'access_admin': False, 'acl': ACL})
        self.assertIsNotNone(self.store.authenticate(token, self.registry))
        with self.assertRaises(api_tokens.TokenError):
            self.store.delete({'revision': self.store.data['revision'], 'id': item['id']})
        self.store.revoke({'revision': self.store.data['revision'], 'id': item['id']})
        self.assertIsNone(self.store.authenticate(token, self.registry))
        self.assertEqual(self.store.snapshot(self.registry)['tokens'][0]['state'], 'revoked')
        self.store.delete({'revision': self.store.data['revision'], 'id': item['id']})
        self.assertEqual(self.store.data['tokens'], {})

    def test_validation_of_scopes_users_expiry_and_revision(self):
        for bad in ({'scopes': []}, {'scopes': ['settings:write']}, {'scopes': ['ptz', 'ptz']}, {'days': 0}, {'days': 9999}, {'user_id': 'f' * 24}, {'name': ''}):
            with self.assertRaises(api_tokens.TokenError):
                self.store.create({'revision': self.store.data['revision'], 'name': 'Prova', 'user_id': self.user, 'scopes': ['ptz'], 'days': 5, **bad}, self.registry)
        with self.assertRaisesRegex(api_tokens.TokenError, 'rileggere'):
            self.store.create({'revision': 99, 'name': 'Prova', 'user_id': self.user, 'scopes': ['ptz'], 'days': 5}, self.registry)
        self.assertFalse(any(v['default'] for k, v in api_tokens.SCOPES.items() if k in ('ptz', 'plates:read', 'recordings:read', 'settings:read')))
        self.assertFalse(any('write' in k or 'delete' in k for k in api_tokens.SCOPES))

    def test_corrupt_file_disables_every_token(self):
        token, _ = self.create()
        self.store.path.write_text('{"version":1', encoding='utf-8')
        broken = api_tokens.Store(self.store.path)
        self.assertTrue(broken.fault)
        self.assertIsNone(broken.authenticate(token, self.registry))
        with self.assertRaises(api_tokens.TokenError):
            broken.create({'revision': 0, 'name': 'x', 'user_id': self.user, 'scopes': ['ptz'], 'days': 1}, self.registry)

    def test_destinations_reject_loopback_link_local_server_and_plain_http_outside_lan(self):
        for bad in ('http://127.0.0.1:8080', 'https://localhost', 'https://169.254.169.254', 'https://192.168.1.10', 'http://example.org',
                    'https://user:pw@example.org', 'https://example.org/path', 'ftp://example.org', 'https://[::1]', 'https://224.0.0.1', 'https://0.0.0.0'):
            with self.assertRaises(api_tokens.TokenError, msg=bad):
                api_tokens.destination(bad, '192.168.1.10')
        self.assertEqual(api_tokens.destination('https://Hooks.Example.org:8443/', '192.168.1.10'), 'https://hooks.example.org:8443')
        self.assertEqual(api_tokens.destination('http://192.168.1.20:8080', '192.168.1.10'), 'http://192.168.1.20:8080')
        self.store.set_destinations({'revision': self.store.data['revision'], 'destinations': ['https://hooks.example.org:8443', 'http://192.168.1.20:8080']})
        token, item = self.create(scopes=('events:read',))
        with self.assertRaises(api_tokens.TokenError):
            self.store.save_webhook({'revision': self.store.data['revision'], 'name': 'x', 'url': 'https://other.example.org/h', 'token_id': item['id'], 'events': ['motion']})
        with self.assertRaises(api_tokens.TokenError):
            self.store.save_webhook({'revision': self.store.data['revision'], 'name': 'x', 'url': 'https://hooks.example.org:8443/h', 'token_id': item['id'], 'events': ['plate']})
        secret, hook = self.store.save_webhook({'revision': self.store.data['revision'], 'name': 'Ricevitore', 'url': 'https://hooks.example.org:8443/h?x=1', 'token_id': item['id'], 'events': ['motion']})
        self.assertTrue(secret.startswith('whsec_'))
        self.assertNotIn('secret', hook)
        self.assertNotIn(secret, json.dumps(self.store.snapshot(self.registry)))
        with self.assertRaisesRegex(api_tokens.TokenError, 'rimossa'):
            self.store.set_destinations({'revision': self.store.data['revision'], 'destinations': []})
        self.store.revoke({'revision': self.store.data['revision'], 'id': item['id']})
        self.assertFalse(self.store.webhooks()[0]['enabled'])

    def test_principal_uses_user_acl_and_plate_flag(self):
        token, _ = self.create(scopes=('cameras:read', 'plates:read', 'ptz'))
        principal = api_tokens.Principal(self.store.authenticate(token, self.registry), self.registry)
        self.assertTrue(principal.permits('test', 'ptz'))
        self.assertFalse(principal.permits('viewonly', 'ptz'))
        self.assertFalse(principal.permits('hidden', 'view'))
        self.assertTrue(principal.allows('plates:read', 'test'))
        self.assertFalse(principal.allows('plates:read', 'viewonly'))
        self.assertFalse(principal.allows('snapshot', 'test'))


class FakeSession:
    def __init__(self, statuses):
        self.statuses = list(statuses)
        self.calls = []
        self.closed = False

    def post(self, url, data=None, headers=None, allow_redirects=True):
        self.calls.append((url, data, headers, allow_redirects))
        status = self.statuses.pop(0) if self.statuses else 200
        outer = self

        class Response:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

            async def read(self):
                return b''
        response = Response()
        response.status = status
        return response

    async def close(self):
        self.closed = True


class WebhookTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        base = Path(self.temp.name)
        self.registry = access.Registry(base / 'access.json')
        self.user = user(self.registry)
        self.store = api_tokens.Store(base / 'api_integrations.json', server_ip='192.168.1.10')
        self.store.set_destinations({'revision': 0, 'destinations': ['https://hooks.example.org']})
        _, self.token = self.store.create({'revision': self.store.data['revision'], 'name': 'Hook', 'user_id': self.user,
                                           'scopes': ['events:read', 'plates:read'], 'days': 5}, self.registry)
        self.secret, self.hook = self.store.save_webhook({'revision': self.store.data['revision'], 'name': 'Hook', 'url': 'https://hooks.example.org/in',
                                                          'token_id': self.token['id'], 'events': ['motion', 'plate']})
        self.audit = api_v1.Audit(base / 'audit.log', lambda p: None)
        self.session = FakeSession([200])
        self.sleeps = []

        async def sleep(seconds):
            self.sleeps.append(seconds)
        self.hooks = api_v1.Webhooks(self.store, self.registry, self.audit, '192.168.1.10', session_factory=lambda: self.session, sleep=sleep, clock=lambda: 1_800_000_000)

    async def asyncTearDown(self):
        await self.hooks.close()
        self.temp.cleanup()

    def event(self, camera='test', kind='plate'):
        return {'id': 'abcd0123-1', 'type': kind, 'time': '2026-11-27T10:00:00+00:00', 'camera': camera, 'lens': '1', 'label': 'x', 'plate': 'AB123CD', 'confidence': 0.9}

    async def test_delivery_is_signed_with_hmac_and_never_follows_redirects(self):
        self.assertTrue(await self.hooks.deliver(self.hook['id'], self.event()))
        url, body, headers, redirects = self.session.calls[0]
        self.assertEqual(url, 'https://hooks.example.org/in')
        self.assertFalse(redirects)
        expected = hmac.new(self.secret.encode(), b'1800000000.' + body, hashlib.sha256).hexdigest()
        self.assertEqual(headers['X-LocalCamHub-Signature'], 'v1=' + expected)
        self.assertEqual(headers['X-LocalCamHub-Timestamp'], '1800000000')
        self.assertEqual(json.loads(body)['event']['plate'], 'AB123CD')
        log = self.audit.path.read_text('utf-8')
        self.assertNotIn('AB123CD', log)
        self.assertNotIn(self.secret, log)

    async def test_retries_on_server_errors_and_stops_after_revocation(self):
        self.session.statuses = [500, 503, 200]
        self.assertTrue(await self.hooks.deliver(self.hook['id'], self.event()))
        self.assertEqual(self.sleeps, [1, 5])
        self.session.statuses = [400]
        self.assertFalse(await self.hooks.deliver(self.hook['id'], self.event()))
        calls = len(self.session.calls)
        self.store.revoke({'revision': self.store.data['revision'], 'id': self.token['id']})
        self.assertFalse(await self.hooks.deliver(self.hook['id'], self.event()))
        self.assertEqual(len(self.session.calls), calls)

    async def test_events_outside_user_permissions_are_not_queued(self):
        self.hooks.enqueue(self.event('hidden'))
        self.hooks.enqueue(self.event('viewonly'))
        self.assertEqual(self.hooks.queues.get(self.hook['id'], asyncio.Queue()).qsize(), 0)
        self.hooks.enqueue(self.event('viewonly', 'motion'))
        self.assertEqual(self.hooks.queues[self.hook['id']].qsize(), 1)

    async def test_resolver_rejects_names_pointing_to_loopback_or_server(self):
        class Inner:
            def __init__(self, address):
                self.address = address

            async def resolve(self, host, port=0, family=0):
                return [{'hostname': host, 'host': self.address, 'port': port, 'family': family, 'proto': 0, 'flags': 0}]

            async def close(self):
                pass
        for address in ('127.0.0.1', '169.254.169.254', '192.168.1.10', '::1'):
            with self.assertRaises(OSError):
                await api_v1.SafeResolver('192.168.1.10', Inner(address)).resolve('hooks.example.org', 443)
        self.assertEqual(len(await api_v1.SafeResolver('192.168.1.10', Inner('192.168.1.20')).resolve('hooks.example.org', 443)), 1)


class LimiterTests(unittest.TestCase):
    def test_bucket_refills_and_reports_retry_after(self):
        now = [0.0]
        limiter = api_v1.RateLimiter(clock=lambda: now[0], limits={'default': (2, 60.0)})
        limiter.take('t')
        limiter.take('t')
        with self.assertRaises(api_v1.ApiError) as raised:
            limiter.take('t')
        self.assertEqual(raised.exception.status, 429)
        self.assertEqual(raised.exception.headers['Retry-After'], '30')
        limiter.take('other')
        now[0] += 30
        limiter.take('t')


class MotionHookTests(unittest.TestCase):
    def test_optimizer_notifies_motion_event_once_and_survives_callback_errors(self):
        calls = []

        class Archive:
            config = {'live_motion_cameras': []}

            def on_motion_event(self, *args):
                calls.append(args)
                raise RuntimeError('fixture')
        optimizer = motion_recording.Optimizer(Archive())
        item = {'name': 'cam-ip-test-1', 'start': 1, 'end': 2}
        optimizer.notify_event(item)
        optimizer.notify_event(item)
        self.assertEqual(calls, [('cam-ip-test-1', 1, 2)])


class Gateway(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.base = Path(self.temp.name)
        self.backend = fixtures.Backend()
        self.backend.items = [{'name': 'cam-ip-test-1', 'ready': True}]
        self.patches = [patch.object(video.aiohttp, 'ClientSession', return_value=self.backend),
                        patch.object(video.ip_cameras, 'load', return_value=ROWS),
                        patch.object(access_routes.Service, 'is_admin', lambda obj, req: req.headers.get('X-Fixture-Admin') == 'yes')]
        for p in self.patches:
            p.start()
        self.app = video.make_app({'width': 640, 'height': 480, 'fps': 10, 'bitrate': 450000}, self.base)
        self.client = TestClient(TestServer(self.app))
        await self.client.start_server()
        self.api = self.app['api_v1']
        self.registry = self.app['access_service'].registry
        self.user = user(self.registry)
        self.origin = {'Origin': 'https://' + self.client.make_url('/').authority}
        self.snapshots = []
        self.api.snapshot_fn = lambda row, lens: self.snapshots.append((row['host'], lens)) or JPEG
        self.controls = []
        self.api.control_fn = lambda row, request, retry: self.controls.append(request) or (
            {'groups': [{'key': 'image', 'fields': [{'name': 'brightness', 'value': 50}], 'password': 'leak', '_raw': 'x'}], 'model': 'm', '_onvif': {'secret': 1}}
            if request['action'] in ('read', 'ptz_info') else {'message': 'Comando completato.'})

    async def asyncTearDown(self):
        await self.client.close()
        for p in self.patches:
            p.stop()
        self.temp.cleanup()

    def token(self, scopes=ALL, user_id=None, days=30):
        token, item = self.api.store.create({'revision': self.api.store.data['revision'], 'name': 'Integrazione', 'user_id': user_id or self.user,
                                             'scopes': list(scopes), 'days': days}, self.registry)
        return token, item

    @staticmethod
    def auth(token):
        return {'Authorization': 'Bearer ' + token}

    async def error(self, response, status, code):
        self.assertEqual(response.status, status)
        self.assertTrue(response.headers['Content-Type'].startswith('application/json'))
        body = await response.json()
        self.assertEqual(body['error']['status'], status)
        self.assertEqual(body['error']['code'], code)
        return body

    async def test_missing_bad_or_query_tokens_are_rejected_with_json(self):
        await self.error(await self.client.get('/api/v1/cameras'), 401, 'unauthorized')
        r = await self.client.get('/api/v1/cameras', headers={'Authorization': 'Bearer lch_000000000000_' + 'A' * 43})
        await self.error(r, 401, 'unauthorized')
        self.assertIn('Bearer', r.headers['WWW-Authenticate'])
        token, _ = self.token()
        await self.error(await self.client.get('/api/v1/cameras?token=' + token), 400, 'invalid_request')
        await self.error(await self.client.get('/api/v1/cameras', headers={**self.auth(token), 'Origin': 'https://evil.example'}), 403, 'forbidden')
        await self.error(await self.client.get('/api/v1/nothing', headers=self.auth(token)), 404, 'not_found')
        # Le rotte esistenti non accettano il token: autenticazione separata.
        self.assertEqual((await self.client.get('/api/access/manage', headers=self.auth(token))).status, 403)

    async def test_tls_pin_of_the_row_is_never_returned(self):
        pin = hashlib.sha256(b'fixture-certificate').hexdigest()  # impronta finta
        token, _ = self.token(ALL)
        with patch.dict(ROWS['test'], {'tls_sha256': pin}):
            for url in ('/api/v1/cameras', '/api/v1/cameras/test', '/api/v1/status'):
                r = await self.client.get(url, headers=self.auth(token))
                self.assertEqual(r.status, 200, url)
                text = await r.text()
                self.assertNotIn(pin, text); self.assertNotIn('tls_sha256', text)

    async def test_repeated_invalid_tokens_lock_the_address(self):
        for _ in range(10):
            await self.client.get('/api/v1/token', headers={'Authorization': 'Bearer nope'})
        await self.error(await self.client.get('/api/v1/token', headers={'Authorization': 'Bearer nope'}), 429, 'rate_limited')

    async def test_scope_and_camera_permissions_and_no_credentials(self):
        token, _ = self.token(['cameras:read'])
        r = await self.client.get('/api/v1/cameras', headers=self.auth(token))
        self.assertEqual(r.status, 200)
        text = await r.text()
        items = json.loads(text)['items']
        self.assertEqual({c['id'] for c in items}, {'test', 'viewonly'})
        for secret in ('fixture-only', '192.168.1.55', 'username', 'password', 'host'):
            self.assertNotIn(secret, text)
        test = next(c for c in items if c['id'] == 'test')
        self.assertTrue(test['channels'][0]['ready'])
        self.assertFalse(test['permissions']['snapshot'])
        await self.error(await self.client.get('/api/v1/cameras/hidden', headers=self.auth(token)), 404, 'not_found')
        await self.error(await self.client.get('/api/v1/cameras/test/snapshot', headers=self.auth(token)), 403, 'insufficient_scope')
        status = await (await self.client.get('/api/v1/status', headers=self.auth(token))).json()
        self.assertEqual(status['cameras'], {'total': 2, 'ready': 1})
        info = await (await self.client.get('/api/v1/token', headers=self.auth(token))).json()
        self.assertEqual(info['scopes'], ['cameras:read'])
        self.assertRegex(info['server_id'], '^[a-f0-9]{32}$')
        self.assertEqual(info['server_id'], status['server_id'])
        self.assertIs(self.app['event_bus'], self.api.bus)
        self.assertNotIn(secret_of(token), json.dumps(info))

    async def test_snapshot_needs_view_permission_and_is_rate_limited(self):
        token, _ = self.token(['snapshot'])
        r = await self.client.get('/api/v1/cameras/test/snapshot', headers=self.auth(token))
        self.assertEqual(r.status, 200)
        self.assertEqual(r.headers['Content-Type'], 'image/jpeg')
        self.assertEqual(await r.read(), JPEG)
        await self.error(await self.client.get('/api/v1/cameras/hidden/snapshot', headers=self.auth(token)), 404, 'not_found')
        await self.error(await self.client.get('/api/v1/cameras/test/snapshot?lens=3', headers=self.auth(token)), 400, 'invalid_request')
        self.api.limiter = api_v1.RateLimiter(limits={'snapshot': (1, 60.0)})
        self.assertEqual((await self.client.get('/api/v1/cameras/test/snapshot', headers=self.auth(token))).status, 200)
        r = await self.client.get('/api/v1/cameras/test/snapshot', headers=self.auth(token))
        await self.error(r, 429, 'rate_limited')
        self.assertIn('Retry-After', r.headers)
        self.assertEqual(self.snapshots[0], ('192.168.1.55', 1))

    async def test_revocation_and_permission_changes_apply_immediately(self):
        token, item = self.token(['cameras:read'])
        self.assertEqual((await self.client.get('/api/v1/cameras/test', headers=self.auth(token))).status, 200)
        self.registry.administer({'revision': self.registry.data['revision'], 'action': 'user', 'id': self.user, 'name': 'Integrazione', 'login': 'integra',
                                  'enabled': True, 'password': '', 'access_admin': False, 'acl': {'all': [], 'cameras': {}}})
        await self.error(await self.client.get('/api/v1/cameras/test', headers=self.auth(token)), 404, 'not_found')
        self.api.store.revoke({'revision': self.api.store.data['revision'], 'id': item['id']})
        await self.error(await self.client.get('/api/v1/cameras', headers=self.auth(token)), 401, 'unauthorized')

    def add_plate(self, ident, camera, when, plate):
        with self.app['plate_recognition'].database() as db:
            db.execute('INSERT INTO plates (id,camera,time,plate,confidence,box) VALUES (?,?,?,?,?,?)', (ident, camera, when, plate, 0.91, '[]'))
            db.execute('INSERT INTO plate_media (id,image,lens) VALUES (?,?,?)', (ident, '', '1'))

    async def test_plate_search_events_and_audit_without_plate_text_or_secret(self):
        now = datetime.now(timezone.utc).replace(microsecond=0)
        self.add_plate('a' * 32, 'test', (now - timedelta(hours=1)).isoformat(), 'AB123CD')
        self.add_plate('b' * 32, 'viewonly', (now - timedelta(hours=1)).isoformat(), 'AB999ZZ')
        self.add_plate('c' * 32, 'hidden', (now - timedelta(hours=1)).isoformat(), 'AB555XX')
        token, _ = self.token(['plates:read', 'events:read'])
        r = await self.client.post('/api/v1/plates/search', json={'query': 'ab 12'}, headers=self.auth(token))
        self.assertEqual(r.status, 200)
        items = (await r.json())['items']
        self.assertEqual([i['plate'] for i in items], ['AB123CD'])
        r = await self.client.post('/api/v1/plates/search', json={'query': 'AB'}, headers=self.auth(token))
        self.assertEqual([i['camera'] for i in (await r.json())['items']], ['test'])
        await self.error(await self.client.post('/api/v1/plates/search', json={'query': '%'}, headers=self.auth(token)), 400, 'invalid_request')
        await self.error(await self.client.post('/api/v1/plates/search', json={'query': 'AB', 'camera': 'viewonly'}, headers=self.auth(token)), 403, 'forbidden')
        events = await (await self.client.get('/api/v1/events?types=plate', headers=self.auth(token))).json()
        self.assertEqual([e['plate'] for e in events['items']], ['AB123CD'])
        no_plates, _ = self.token(['events:read'])
        await self.error(await self.client.get('/api/v1/events?types=plate', headers=self.auth(no_plates)), 403, 'insufficient_scope')
        self.assertEqual((await (await self.client.get('/api/v1/events', headers=self.auth(no_plates))).json())['items'], [])
        await self.error(await self.client.get('/api/v1/plates/' + 'c' * 32 + '/image', headers=self.auth(token)), 404, 'not_found')
        # Utente senza targhe abilitate: lo scope da solo non basta.
        other = user(self.registry, 'senza_targhe', plates=False)
        blocked, _ = self.token(['plates:read'], user_id=other)
        await self.error(await self.client.post('/api/v1/plates/search', json={'query': 'AB'}, headers=self.auth(blocked)), 403, 'forbidden')
        log = (self.base / 'log' / 'api_audit.log').read_text('utf-8')
        self.assertIn('/api/v1/plates/search', log)
        for secret in ('AB123CD', 'AB12', token, blocked, secret_of(token), secret_of(blocked)):
            self.assertNotIn(secret, log)

    async def test_plate_watcher_publishes_only_new_readings(self):
        now = datetime.now(timezone.utc).replace(microsecond=0).isoformat()
        self.add_plate('d' * 32, 'test', now, 'OLD0001')
        self.api.plate_cursor = None
        self.assertEqual(self.api.plate_tail(), [])
        self.add_plate('e' * 32, 'test', now, 'NEW0001')
        rows = self.api.plate_tail()
        self.assertEqual([r[3] for r in rows], ['NEW0001'])
        self.assertEqual(self.api.plate_tail(), [])

    async def read_event(self, response, timeout=3):
        lines = []
        while True:
            line = await asyncio.wait_for(response.content.readline(), timeout)
            if not line:
                return None
            line = line.decode().rstrip('\n')
            if line.startswith(':') or line.startswith('retry'):
                continue
            if not line:
                if lines:
                    return lines
                continue
            lines.append(line)

    async def test_event_stream_filters_permissions_and_closes_on_revocation(self):
        token, item = self.token(['events:read'])
        response = await self.client.get('/api/v1/events/stream', headers=self.auth(token))
        self.assertEqual(response.status, 200)
        self.assertTrue(response.headers['Content-Type'].startswith('text/event-stream'))
        for _ in range(50):
            if self.api.bus.count():
                break
            await asyncio.sleep(0.02)
        start = datetime.now(timezone.utc)
        self.api.motion('cam-ip-hidden-1', start, start + timedelta(seconds=10))
        self.api.motion('cam-ip-test-1', start, start + timedelta(seconds=10))
        lines = await self.read_event(response)
        self.assertEqual(lines[1], 'event: motion')
        data = json.loads(lines[2][len('data: '):])
        self.assertEqual((data['camera'], data['lens']), ('test', '1'))
        recent = await (await self.client.get('/api/v1/events?types=motion', headers=self.auth(token))).json()
        self.assertEqual([e['camera'] for e in recent['items']], ['test'])
        self.api.store.revoke({'revision': self.api.store.data['revision'], 'id': item['id']})
        self.api.motion('cam-ip-test-1', start, start + timedelta(seconds=10))
        self.assertIsNone(await self.read_event(response))
        response.close()

    async def test_recordings_list_and_download_respect_permission_and_release_lease(self):
        archive = self.app['recording_archive']
        root = self.base / 'recordings'
        archive.config['directory'] = str(root)
        ident = 'f' * 64
        relative = 'test/20261127/' + ident + '.mp4'
        (root / 'test' / '20261127').mkdir(parents=True)
        (root / relative).write_bytes(b'\x00\x00\x00\x18ftypmp42' + b'x' * 1000)
        with archive.database() as db:
            db.execute('INSERT INTO files (id,camera,start,end,path,size,removed) VALUES (?,?,?,?,?,?,0)',
                       (ident, 'test', '2026-11-27T09:00:00+00:00', '2026-11-27T09:05:00+00:00', relative, 1012))
            db.execute('INSERT INTO live_files (id,lens,format) VALUES (?,?,?)', (ident, '1', 'mp4'))
        token, _ = self.token(['recordings:read'])
        r = await self.client.get('/api/v1/cameras/test/recordings?start=2026-11-27T00:00:00Z&end=2026-11-28T00:00:00Z', headers=self.auth(token))
        items = (await r.json())['items']
        self.assertEqual(items[0]['source'], 'continuous')
        r = await self.client.get(items[0]['download'], headers=self.auth(token))
        self.assertEqual(r.status, 200)
        self.assertEqual(len(await r.read()), 1012)
        self.assertIn('attachment', r.headers['Content-Disposition'])
        self.assertEqual(archive.read_leases, {})
        await self.error(await self.client.get('/api/v1/cameras/viewonly/recordings', headers=self.auth(token)), 403, 'forbidden')
        await self.error(await self.client.get('/api/v1/cameras/test/recordings?start=2026-11-01T00:00:00Z&end=2026-11-28T00:00:00Z', headers=self.auth(token)), 400, 'invalid_request')
        await self.error(await self.client.get('/api/v1/recordings/' + '0' * 64, headers=self.auth(token)), 404, 'not_found')

    async def test_ptz_requires_scope_and_right_and_settings_are_scrubbed(self):
        reader, _ = self.token(['cameras:read', 'settings:read'])
        r = await self.client.get('/api/v1/cameras/test/settings', headers=self.auth(reader))
        self.assertEqual(r.status, 200)
        text = await r.text()
        self.assertNotIn('leak', text)
        self.assertNotIn('_raw', text)
        self.assertNotIn('_onvif', text)
        await self.error(await self.client.post('/api/v1/cameras/test/ptz', json={'action': 'stop'}, headers=self.auth(reader)), 403, 'insufficient_scope')
        mover, _ = self.token(['ptz'])
        r = await self.client.post('/api/v1/cameras/test/ptz', json={'action': 'move', 'direction': 'left', 'speed': 0.5, 'duration': 0.2}, headers=self.auth(mover))
        self.assertEqual(r.status, 200)
        self.assertEqual(self.controls[-1], {'action': 'ptz', 'lens': 1, 'direction': 'left', 'speed': 0.5, 'duration': 0.2})
        for bad in ({'action': 'move', 'direction': 'sideways'}, {'action': 'move', 'direction': 'up', 'speed': 5}, {'action': 'preset', 'preset': '../x'},
                    {'action': 'set_preset'}, {'action': 'stop', 'lens': 2}, {'action': 'stop', 'extra': 1}):
            await self.error(await self.client.post('/api/v1/cameras/test/ptz', json=bad, headers=self.auth(mover)), 400, 'invalid_request')
        await self.error(await self.client.post('/api/v1/cameras/viewonly/ptz', json={'action': 'stop'}, headers=self.auth(mover)), 403, 'forbidden')
        self.assertTrue(all(c['action'] != 'preset' or c['command'] in ('goto', 'home') for c in self.controls))

    OFFER = ('v=0\r\no=- 1 1 IN IP4 0.0.0.0\r\ns=-\r\nt=0 0\r\na=group:BUNDLE 0 1\r\n'
             'm=video 9 UDP/TLS/RTP/SAVPF 96\r\na=mid:0\r\na=recvonly\r\n'
             'm=audio 9 UDP/TLS/RTP/SAVPF 111\r\na=mid:1\r\na=recvonly\r\n')

    async def offer(self, token, camera='test', body=None, content_type='application/sdp'):
        return await self.client.post('/api/v1/cameras/' + camera + '/webrtc', data=(body or self.OFFER).encode(),
                                      headers={**self.auth(token), 'Content-Type': content_type})

    async def test_webrtc_requires_live_scope_and_proxies_a_receive_only_offer(self):
        self.app['camera_applied']['cam-ip-test-1'] = {}
        self.app['camera_applied']['cam-ip-viewonly-1'] = {}
        self.backend.calls.clear()
        plain, _ = self.token(['cameras:read'])
        await self.error(await self.offer(plain), 403, 'insufficient_scope')
        self.assertFalse(api_tokens.SCOPES['live:view']['default'])
        token, _ = self.token(['live:view', 'cameras:read'])
        cameras = await (await self.client.get('/api/v1/cameras', headers=self.auth(token))).json()
        self.assertTrue(all(c['permissions']['live'] for c in cameras['items']))
        r = await self.offer(token)
        self.assertEqual(r.status, 201)
        self.assertEqual(r.headers['Content-Type'], 'application/sdp')
        self.assertRegex(r.headers['Location'], r'^/api/v1/webrtc/[A-Za-z0-9_-]{32}$')
        self.assertIn(b'm=video', await r.read())
        method, url, kwargs = self.backend.calls[-1]
        self.assertEqual((method, url.rsplit(':', 1)[-1].split('/', 1)[-1]), ('POST', 'cam-ip-test-1/whep'))
        self.assertEqual(kwargs['data'], self.OFFER.encode())
        self.assertFalse(kwargs['allow_redirects'])
        self.assertEqual((await self.offer(token, 'viewonly')).status, 201)
        await self.error(await self.offer(token, 'hidden'), 404, 'not_found')
        sending = self.OFFER.replace('a=mid:1\r\na=recvonly', 'a=mid:1\r\na=sendrecv')
        await self.error(await self.offer(token, body=sending), 403, 'forbidden')
        publishing = self.OFFER.replace('a=mid:0\r\na=recvonly', 'a=mid:0\r\na=sendonly')
        await self.error(await self.offer(token, body=publishing), 403, 'forbidden')
        await self.error(await self.offer(token, body='v=0\r\nm=audio 9 RTP/AVP 0\r\na=recvonly\r\n'), 400, 'invalid_request')
        await self.error(await self.offer(token, content_type='text/plain'), 400, 'invalid_request')
        inactive = self.OFFER.replace('a=mid:1\r\na=recvonly', 'a=mid:1\r\na=inactive')
        self.assertEqual((await self.offer(token, body=inactive)).status, 201)

    async def test_webrtc_rejects_audio_in_the_answer_and_closes_the_engine_session(self):
        self.app['camera_applied']['cam-ip-test-1'] = {}
        calls = []

        def request(method, url, **kwargs):
            calls.append((method, url, kwargs))
            if method == 'DELETE':
                return fixtures.Response(204)
            return fixtures.Response(201, headers={'Location': url + '/abc', 'ETag': 'e1'},
                                     body=b'v=0\r\nm=video 9 RTP/AVP 96\r\na=sendonly\r\nm=audio 9 RTP/AVP 111\r\na=sendonly\r\n')
        self.backend.request = request
        token, _ = self.token(['live:view'])
        await self.error(await self.offer(token), 502, 'camera_error')
        self.assertEqual([c[0] for c in calls], ['POST', 'DELETE'])
        self.assertTrue(calls[1][1].endswith('/cam-ip-test-1/whep/abc'))
        self.assertEqual(self.api.live, {})

    async def test_webrtc_sessions_belong_to_the_token_and_close_on_revocation(self):
        self.app['camera_applied']['cam-ip-test-1'] = {}
        token, item = self.token(['live:view'])
        other, _ = self.token(['live:view'])
        location = (await self.offer(token)).headers['Location']
        self.backend.calls.clear()
        await self.error(await self.client.delete(location, headers=self.auth(other)), 404, 'not_found')
        patched = []

        def request(method, url, **kwargs):
            patched.append((method, url, kwargs))
            return fixtures.Response(204)
        original = self.backend.request
        self.backend.request = request
        r = await self.client.patch(location, data=b'a=candidate:1 1 udp 1 192.168.1.20 5000 typ host', headers={**self.auth(token), 'Content-Type': 'application/trickle-ice-sdpfrag'})
        self.assertEqual(r.status, 204)
        self.assertEqual(patched[0][0], 'PATCH')
        self.assertEqual(patched[0][2]['headers']['If-Match'], 'fixture-etag')
        self.backend.request = original
        self.assertEqual((await self.client.delete(location, headers=self.auth(token))).status, 204)
        self.assertEqual(self.backend.calls[-1][0], 'DELETE')
        self.assertEqual(self.backend.calls[-1][2]['headers'], {'If-Match': 'fixture-etag'})
        await self.error(await self.client.delete(location, headers=self.auth(token)), 404, 'not_found')
        # Revoca: il controllo periodico chiude la diretta nel motore.
        await self.offer(token)
        self.assertEqual(len(self.api.live), 1)
        self.backend.calls.clear()
        self.api.store.revoke({'revision': self.api.store.data['revision'], 'id': item['id']})
        await self.api.reconcile_live()
        self.assertEqual(self.api.live, {})
        self.assertEqual(self.backend.calls[-1][0], 'DELETE')
        # Limite per token: una nuova diretta chiude la piu' vecchia.
        self.api.LIVE_PER_TOKEN = 2
        first = (await self.offer(other)).headers['Location']
        await self.offer(other)
        await self.offer(other)
        self.assertEqual(len(self.api.live), 2)
        self.assertNotIn(first.rsplit('/', 1)[-1], self.api.live)

    async def test_diagnostics_and_openapi(self):
        token, _ = self.token(['diagnostics:read'])
        r = await self.client.get('/api/v1/diagnostics', headers=self.auth(token))
        self.assertEqual(r.status, 200)
        body = await r.json()
        self.assertIn('archive', body)
        self.assertNotIn('fixture-only', json.dumps(body))
        spec = await (await self.client.get('/api/v1/openapi.json')).json()
        self.assertEqual(spec['openapi'], '3.1.0')
        routes = {(m.upper(), p) for p, ops in spec['paths'].items() for m in ops}
        for resource in self.app.router.resources():
            path = resource.canonical
            if path.startswith('/api/v1/') and '{tail' not in path and path != '/api/v1/openapi.json':
                for route in resource:
                    if route.method != 'HEAD':
                        self.assertIn((route.method, path), routes)
        documented = json.loads((Path(__file__).resolve().parents[1] / 'docs' / 'openapi-v1.json').read_text('utf-8'))
        self.assertEqual(documented, api_v1.openapi(), 'Rigenerare docs/openapi-v1.json con tools/export_openapi.py')

    async def test_admin_panel_creates_token_once_and_requires_admin_and_origin(self):
        admin = {**self.origin, 'X-Fixture-Admin': 'yes'}
        self.assertEqual((await self.client.get('/api/access/integrations')).status, 403)
        snapshot = await (await self.client.get('/api/access/integrations', headers=admin)).json()
        self.assertIn('integra', [u['login'] for u in snapshot['users']])
        body = {'action': 'token_create', 'revision': snapshot['revision'], 'name': 'Gestionale', 'user_id': self.user, 'scopes': ['cameras:read'], 'days': 30}
        self.assertEqual((await self.client.post('/api/access/integrations', json=body, headers={'X-Fixture-Admin': 'yes'})).status, 403)
        r = await self.client.post('/api/access/integrations', json=body, headers=admin)
        self.assertEqual(r.status, 200)
        created = await r.json()
        token = created['created_token']
        self.assertEqual((await self.client.get('/api/v1/cameras', headers=self.auth(token))).status, 200)
        again = await (await self.client.get('/api/access/integrations', headers=admin)).text()
        self.assertNotIn(token, again)
        self.assertNotIn('"hash"', again)
        self.assertEqual((await self.client.post('/api/access/integrations', json=body, headers=admin)).status, 400)
        revoke = {'action': 'token_revoke', 'revision': created['revision'], 'id': created['token_id']}
        self.assertEqual((await self.client.post('/api/access/integrations', json=revoke, headers=admin)).status, 200)
        await self.error(await self.client.get('/api/v1/cameras', headers=self.auth(token)), 401, 'unauthorized')
        self.assertNotIn(token, (self.base / 'log' / 'api_audit.log').read_text('utf-8'))
        r = await self.client.get('/integrations.js')
        self.assertEqual(r.status, 200)


if __name__ == '__main__':
    unittest.main()
