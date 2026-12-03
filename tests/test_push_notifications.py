# Copyright (C) 2026 LocalCamHub contributors; SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Notifiche Web Push: crittografia con vettori RFC, regole, permessi, revoca, coda e 410.

Nessun invio verso Google, Apple o Mozilla: il servizio push e' un server aiohttp
locale su 127.0.0.1 che decifra i messaggi come farebbe il browser.
"""
import asyncio
import contextlib
import io
import json
import logging
import os
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer
from cryptography.hazmat.primitives.asymmetric import ec

from localcamhub_app.server import access_routes
from localcamhub_app.server import push_channels
from localcamhub_app.server import push_notifications
from localcamhub_app.server import push_rules
from localcamhub_app.server import push_sender
from localcamhub_app.server import push_store
from localcamhub_app.server import webpush_crypto as crypto

ROW = {'label': 'Ingresso', 'host': '192.168.1.55', 'username': 'fixture', 'password': 'fixture-only', 'enabled': True,
       'paths': '/ch1/main', 'mode': 'direct', 'port': 554, 'model': '', 'note': '', 'provider': 'hikvision'}
B = crypto.unb64u


class RFCVectors(unittest.TestCase):
    """RFC 8291 Appendice A e RFC 8188 sezione 3.1, valori copiati dalle RFC."""

    def test_rfc8291_appendix_a(self):
        plaintext = B('V2hlbiBJIGdyb3cgdXAsIEkgd2FudCB0byBiZSBhIHdhdGVybWVsb24')
        as_private = crypto.load_private(B('yfWPiYE-n46HLnH0KqZOF1fJJU3MYrct3AELtAQ-oRw'))
        ua_private = crypto.load_private(B('q1dXpw3UpT5VOmu_cf_v6ih07Aems3njxI-JWgLcM94'))
        ua_public = B('BCVxsr7N_eNgVRqvHtD0zTZsEc6-VV-JvLexhqUzORcxaOzi6-AYWXvTBHm4bjyPjs7Vd8pZGH6SRpkNtoIAiw4')
        auth, salt = B('BTBZMqHH6r4Tts7J_aSIgg'), B('DGv6ra1nlYgDCS1FRnbzlw')
        self.assertEqual(crypto.b64u(crypto.public_bytes(as_private)),
                         'BP4z9KsN6nGRTbVYI_c7VJSPQTBtkgcy27mlmlMoZIIgDll6e3vCYLocInmYWAmS6TlzAC8wEqKK6PBru3jl7A8')
        self.assertEqual(crypto.public_bytes(ua_private), ua_public)
        secret = as_private.exchange(ec.ECDH(), crypto.load_public(ua_public))
        self.assertEqual(crypto.b64u(secret), 'kyrL1jIIOHEzg3sM2ZWRHDRB62YACZhhSlknJ672kSs')
        ikm = crypto.webpush_ikm(secret, auth, ua_public, crypto.public_bytes(as_private))
        self.assertEqual(crypto.b64u(ikm), 'S4lYMb_L0FxCeq0WhDx813KgSYqU26kOyzWUdsXYyrg')
        self.assertEqual(crypto.b64u(crypto.hkdf(salt, ikm, B('Q29udGVudC1FbmNvZGluZzogYWVzMTI4Z2NtAA'), 16)), 'oIhVW04MRdy2XN9CiKLxTg')
        self.assertEqual(crypto.b64u(crypto.hkdf(salt, ikm, B('Q29udGVudC1FbmNvZGluZzogbm9uY2UA'), 12)), '4h_95klXJ5E_qnoN')
        body = crypto.encrypt(plaintext, ua_public, auth, salt=salt, as_private=as_private)
        header = salt + (4096).to_bytes(4, 'big') + bytes([65]) + crypto.public_bytes(as_private)
        self.assertEqual(len(header), 86)
        self.assertEqual(body[:86], header)
        self.assertEqual(crypto.b64u(body[86:]), '8pfeW0KbunFT06SuDKoJH9Ql87S1QUrdirN6GcG7sFz1y1sqLgVi1VhjVkHsUoEsbI_0LpXMuGvnzQ')
        self.assertEqual(crypto.decrypt(body, ua_private, auth), plaintext)

    def test_rfc8188_walrus(self):
        ikm, salt = B('yqdlZ-tYemfogSmv7Ws5PQ'), B('I1BsxtFttlv3u_Oo94xnmw')
        encoded = B('I1BsxtFttlv3u_Oo94xnmwAAEAAA-NAVub2qFgBEuQKRapoZu-IxkIva3MEB1PD-ly8Thjg')
        self.assertEqual(crypto.encrypt_records(b'I am the walrus', ikm, salt), encoded)
        self.assertEqual(crypto.decrypt_records(encoded, ikm), (b'', b'I am the walrus'))
        tampered = encoded[:-1] + bytes([encoded[-1] ^ 1])
        with self.assertRaises(crypto.PushCryptoError):
            crypto.decrypt_records(tampered, ikm)

    def test_payload_limit_and_bad_keys(self):
        ua = ec.generate_private_key(ec.SECP256R1())
        with self.assertRaises(crypto.PushCryptoError):
            crypto.encrypt(b'x' * (crypto.MAX_PAYLOAD + 1), crypto.public_bytes(ua), os.urandom(16))
        with self.assertRaises(crypto.PushCryptoError):
            crypto.encrypt(b'x', b'\x04' + b'\x00' * 64, os.urandom(16))
        with self.assertRaises(crypto.PushCryptoError):
            crypto.encrypt(b'x', crypto.public_bytes(ua), os.urandom(8))
        body = crypto.encrypt(b'x' * crypto.MAX_PAYLOAD, crypto.public_bytes(ua), b'a' * 16)
        self.assertLessEqual(len(body), 4096)


class Vapid(unittest.TestCase):
    def test_jwt_is_es256_with_audience_and_bounded_expiry(self):
        key = ec.generate_private_key(ec.SECP256R1())
        endpoint = 'https://fcm.googleapis.com/fcm/send/abc'
        header = crypto.vapid_authorization(endpoint, key, 'mailto:ops@example.org', now=1000)
        claims, public = crypto.verify_vapid(header, endpoint, now=1001)
        self.assertEqual(claims['aud'], 'https://fcm.googleapis.com')
        self.assertEqual(claims['exp'], 1000 + crypto.VAPID_TTL)
        self.assertEqual(public, crypto.b64u(crypto.public_bytes(key)))
        with self.assertRaises(crypto.PushCryptoError):
            crypto.verify_vapid(header, 'https://updates.push.services.mozilla.com/x', now=1001)
        token = header.split('t=')[1].split(',')[0]
        forged = header.replace(token, token[:-2] + ('AA' if token[-2:] != 'AA' else 'BB'))
        with self.assertRaises(crypto.PushCryptoError):
            crypto.verify_vapid(forged, endpoint, now=1001)
        with self.assertRaises(crypto.PushCryptoError):
            crypto.vapid_jwt(endpoint, key, 'ops@example.org')

    def test_keys_are_protected_before_writing_and_reload(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'push_vapid.json'
            seen = []
            keys = crypto.VapidKeys.load_or_create(path, lambda p: seen.append((p.name, p.stat().st_size)))
            self.assertTrue(seen and seen[0][1] == 0, 'protezione applicata al file ancora vuoto')
            again = crypto.VapidKeys.load_or_create(path, lambda p: None)
            self.assertEqual(again.public_b64, keys.public_b64)
            data = json.loads(path.read_text())
            data['public'] = crypto.b64u(crypto.public_bytes(ec.generate_private_key(ec.SECP256R1())))
            path.write_text(json.dumps(data))
            with self.assertRaises(crypto.PushCryptoError):
                crypto.VapidKeys.load_or_create(path, lambda p: None)


class Rules(unittest.TestCase):
    def test_normalize_rejects_unknown_and_invalid_values(self):
        self.assertEqual(push_rules.normalize(None), push_rules.default_rules())
        for bad in ({'colour': 1}, {'quiet': {'enabled': True, 'start': '25:00', 'end': '07:00'}},
                    {'debounce_minutes': 999}, {'cameras': ['http://evil']}, {'events': {'plate': {'enabled': True, 'mode': 'list', 'plates': []}}},
                    {'events': {'motion': {'enabled': True, 'windows': [{'days': [7], 'start': '08:00', 'end': '09:00'}]}}},
                    {'preview': 'yes'}):
            with self.assertRaises(push_rules.RuleError):
                push_rules.normalize(bad)
        rules = push_rules.normalize({'events': {'plate': {'enabled': True, 'mode': 'list', 'plates': ['ab 123-cd', 'AB123CD']}}})
        self.assertEqual(rules['events']['plate']['plates'], ['AB123CD'])

    def test_windows_quiet_hours_cameras_and_plates(self):
        rules = push_rules.normalize({'cameras': ['ip:test'], 'events': {
            'motion': {'enabled': True, 'windows': [{'days': [0, 1, 2, 3, 4], 'start': '22:00', 'end': '06:00'}]},
            'plate': {'enabled': True, 'mode': 'list', 'plates': ['AB123CD']}},
            'quiet': {'enabled': True, 'start': '02:00', 'end': '03:00'}})
        motion = {'kind': 'motion', 'resource': 'ip:test'}
        friday_night = datetime(2026, 11, 27, 23, 30)
        saturday_early = datetime(2026, 11, 28, 1, 0)
        saturday_night = datetime(2026, 11, 28, 23, 0)
        self.assertTrue(push_rules.matches(rules, motion, friday_night))
        self.assertTrue(push_rules.matches(rules, motion, saturday_early), 'la fascia di venerdi continua dopo mezzanotte')
        self.assertFalse(push_rules.matches(rules, motion, saturday_night))
        self.assertFalse(push_rules.matches(rules, motion, datetime(2026, 11, 27, 12, 0)))
        self.assertFalse(push_rules.matches(rules, motion, datetime(2026, 11, 25, 2, 30)), 'silenzio notturno')
        self.assertFalse(push_rules.matches(rules, {'kind': 'motion', 'resource': 'ip:other'}, friday_night))
        self.assertTrue(push_rules.matches(rules, {'kind': 'plate', 'resource': 'ip:test', 'plate': 'AB 123 CD'}, friday_night))
        self.assertFalse(push_rules.matches(rules, {'kind': 'plate', 'resource': 'ip:test', 'plate': 'ZZ999ZZ'}, friday_night))
        self.assertFalse(push_rules.matches(rules, {'kind': 'disk_low'}, friday_night), 'evento non scelto')

    def test_debounce_groups_suppressed_events(self):
        now = [0.0]
        debouncer = push_rules.Debouncer(lambda: now[0])
        self.assertEqual(debouncer.admit('a', 'ip:test', 'motion', 5), 0)
        now[0] = 60
        self.assertIsNone(debouncer.admit('a', 'ip:test', 'motion', 5))
        self.assertIsNone(debouncer.admit('a', 'ip:test', 'motion', 5))
        self.assertEqual(debouncer.admit('a', 'ip:other', 'motion', 5), 0, 'una camera non silenzia le altre')
        self.assertEqual(debouncer.admit('b', 'ip:test', 'motion', 5), 0, 'ogni iscrizione ha il suo intervallo')
        now[0] = 301
        self.assertEqual(debouncer.admit('a', 'ip:test', 'motion', 5), 2)
        self.assertEqual(debouncer.admit('a', 'ip:test', 'motion', 0), 0)


class Endpoints(unittest.TestCase):
    def test_only_known_https_push_services(self):
        ok = ('https://fcm.googleapis.com/fcm/send/abcdef', 'https://web.push.apple.com/QHk-abcdef',
              'https://updates.push.services.mozilla.com/wpush/v2/abc', 'https://wns2-par02p.notify.windows.com/w/?token=a')
        bad = ('http://fcm.googleapis.com/fcm/send/abcdef', 'https://push.apple.com.evil.example/abcdef',
               'https://evil.example/fcm.googleapis.com/x', 'https://user:pw@fcm.googleapis.com/fcm/send/x',
               'https://fcm.googleapis.com:8443/fcm/send/x', 'https://192.168.1.10/push/abcdefgh', 'http://127.0.0.1:9/push/abcdefgh')
        for endpoint in ok:
            self.assertTrue(push_store.valid_endpoint(endpoint), endpoint)
        for endpoint in bad:
            self.assertFalse(push_store.valid_endpoint(endpoint), endpoint)
        self.assertTrue(push_store.valid_endpoint('http://127.0.0.1:9/push/abcdefgh', test_loopback=True))


class FakePush:
    """Servizio push finto: decifra come il browser e verifica la firma VAPID."""

    def __init__(self):
        self.requests = []
        self.statuses = []
        self.ua = {}

    async def handler(self, request):
        body = await request.read()
        name = request.match_info['name']
        claims, _ = crypto.verify_vapid(request.headers['Authorization'], str(request.url))
        private, auth = self.ua[name]
        self.requests.append({'name': name, 'headers': dict(request.headers), 'claims': claims,
                              'message': json.loads(crypto.decrypt(body, private, auth))})
        status = self.statuses.pop(0) if self.statuses else 201
        return web.Response(status=status, headers={'Retry-After': '0'} if status == 429 else {})

    async def start(self):
        app = web.Application()
        app.router.add_post('/push/{name}', self.handler)
        self.server = TestServer(app, host='127.0.0.1')
        await self.server.start_server()

    async def close(self):
        await self.server.close()

    def endpoint(self, name):
        return str(self.server.make_url('/push/' + name))

    def subscription(self, name):
        private = ec.generate_private_key(ec.SECP256R1())
        auth = os.urandom(16)
        self.ua[name] = (private, auth)
        return {'endpoint': str(self.server.make_url('/push/' + name)),
                'keys': {'p256dh': crypto.b64u(crypto.public_bytes(private)), 'auth': crypto.b64u(auth)}}


SUBJECT = {'pc_id': 'a' * 24, 'user_id': '', 'auth_tag': '', 'desktop': False}


class Queue(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.push = FakePush()
        await self.push.start()
        self.store = push_store.Store(Path(self.temp.name) / 'push_subscriptions.json', test_loopback=True)
        self.keys = crypto.VapidKeys.load_or_create(Path(self.temp.name) / 'push_vapid.json', lambda p: None)
        self.allowed = True
        self.sender = push_sender.Sender(self.store, self.keys, 'mailto:ops@example.org', lambda item: self.allowed, backoff=(0, 0, 0), workers=1)
        await self.sender.start()

    async def asyncTearDown(self):
        await self.sender.close()
        await self.push.close()
        self.temp.cleanup()

    async def drain(self):
        for _ in range(20):
            await self.sender.queue.join()
            if not self.sender.delayed:
                return
            await asyncio.sleep(0.01)

    def add(self, name):
        item, _ = self.store.upsert(self.push.subscription(name), SUBJECT, None, 'Telefono')
        return item

    async def test_delivery_headers_and_decrypted_payload(self):
        item = self.add('one')
        self.sender.enqueue(item['id'], {'v': 1, 'title': 'Movimento · Ingresso'}, urgency='high', ttl=120, topic='a' * 32)
        await self.drain()
        request, = self.push.requests
        self.assertEqual(request['message'], {'v': 1, 'title': 'Movimento · Ingresso'})
        self.assertEqual(request['headers']['Content-Encoding'], 'aes128gcm')
        self.assertEqual(request['headers']['TTL'], '120')
        self.assertEqual(request['headers']['Urgency'], 'high')
        self.assertEqual(request['headers']['Topic'], 'a' * 32)
        self.assertEqual(request['claims']['sub'], 'mailto:ops@example.org')
        self.assertEqual(self.sender.stats['sent'], 1)

    async def test_gone_subscriptions_are_removed_without_logging_endpoint(self):
        first, second = self.add('gone'), self.add('missing')
        self.push.statuses = [410, 404]
        with self.assertLogs('localcamhub.push', 'INFO') as logs:
            self.sender.enqueue(first['id'], {'v': 1})
            self.sender.enqueue(second['id'], {'v': 1})
            await self.drain()
        self.assertEqual(self.store.all(), [])
        self.assertEqual(self.sender.stats['expired'], 2)
        output = '\n'.join(logs.output)
        self.assertNotIn('/push/gone', output)
        self.assertNotIn(first['endpoint'], output)
        self.assertNotIn(first['auth'], output)

    async def test_limited_retries_then_drop(self):
        item = self.add('flaky')
        self.push.statuses = [500, 429, 201]
        self.sender.enqueue(item['id'], {'v': 1})
        await self.drain()
        self.assertEqual(len(self.push.requests), 3)
        self.assertEqual(self.sender.stats['sent'], 1)
        self.push.requests.clear()
        self.push.statuses = [503] * 10
        self.sender.enqueue(item['id'], {'v': 1})
        await self.drain()
        self.assertEqual(len(self.push.requests), push_sender.MAX_ATTEMPTS)
        self.assertEqual(self.store.get(item['id'])['failures'], 1)

    async def test_revocation_before_send_and_between_retries(self):
        item = self.add('revoked')
        self.allowed = False
        self.sender.enqueue(item['id'], {'v': 1})
        await self.drain()
        self.assertEqual(self.push.requests, [])
        self.allowed = True
        calls = []

        def check(current):
            calls.append(current['id'])
            return len(calls) == 1
        self.push.statuses = [500]
        self.sender.enqueue(item['id'], {'v': 1}, check=check)
        await self.drain()
        self.assertEqual(len(self.push.requests), 1, 'nessun nuovo tentativo dopo la revoca')
        self.assertEqual(self.sender.stats['revoked'], 2)

    async def test_permanent_rejection_eventually_removes_subscription(self):
        item = self.add('broken')
        self.push.statuses = [403] * push_sender.MAX_FAILURES
        for _ in range(push_sender.MAX_FAILURES):
            self.sender.enqueue(item['id'], {'v': 1})
            await self.drain()
        self.assertIsNone(self.store.get(item['id']))


def jpeg():
    from PIL import Image
    out = io.BytesIO()
    Image.new('RGB', (1280, 720), (40, 90, 160)).save(out, 'JPEG')
    return out.getvalue()


class Archive:
    def __init__(self, directory):
        self.config = {'directory': directory}
        self.state = {'running': False, 'errors': 0}
        self.snapshots = {}

    def snapshot_path(self, ident):
        return self.snapshots.get(ident)


class Recorder:
    def __init__(self):
        self.states = {}


class Gateway(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.base = Path(self.temp.name)
        self.push = FakePush()
        await self.push.start()
        self.rows = {'test': dict(ROW), 'other': dict(ROW, label='Cortile', host='192.168.1.56')}
        self.online = {'192.168.1.55': True, '192.168.1.56': True}
        self.patch = patch.object(access_routes.Service, 'is_admin', lambda obj, req: req.headers.get('X-Fixture-Admin') == 'yes')
        self.patch.start()
        self.app = web.Application()
        self.app['access_camera_rows'] = lambda: self.rows
        self.archive = Archive(str(self.base))
        self.app['recording_archive'] = self.archive
        self.app['recording_recorder'] = Recorder()
        self.access = access_routes.Service(self.app, self.base, {'ip': '192.168.1.10', 'port': 9443}, lambda p: None).install()
        self.registry = self.access.registry
        self.registry.data['web_require_login'] = False
        self.snapshots = 0

        def snapshot(row, lens):
            self.snapshots += 1
            return jpeg()

        async def probe(host, port):
            return self.online[host]
        self.service = push_notifications.install(self.app, self.base, self.access, lambda p: None, lambda: self.rows,
                                                  test_loopback=True, probe=probe, snapshot=snapshot, backoff=(0, 0, 0))
        self.service.clock = lambda: datetime(2026, 11, 25, 12, 5, tzinfo=timezone.utc).timestamp()
        self.client = TestClient(TestServer(self.app))
        await self.client.start_server()
        self.origin = {'Origin': 'https://' + self.client.make_url('/').authority}
        self.cookies = await self.connect()
        self.bus = self.app['event_bus']

    async def asyncTearDown(self):
        await self.client.close()
        await self.push.close()
        self.patch.stop()
        self.temp.cleanup()

    async def connect(self):
        response = await self.client.post('/api/access/connect', json={'name': 'Telefono'}, headers=self.origin)
        self.assertEqual(response.status, 200)
        cookies = {key: morsel.value for key, morsel in response.cookies.items()}
        self.client.session.cookie_jar.clear()
        return cookies

    def headers(self, cookies=None, admin=False):
        jar = cookies or self.cookies
        return {**self.origin, **({'X-Fixture-Admin': 'yes'} if admin else {'Cookie': '; '.join(k + '=' + v for k, v in jar.items())})}

    def change(self, **body):
        self.registry.administer({'revision': self.registry.data['revision'], **body})

    def device(self):
        return next(iter(self.registry.data['devices'].values()))

    async def post(self, path, body, cookies=None, status=200):
        response = await self.client.post(path, json=body, headers=self.headers(cookies))
        text = await response.text()
        self.assertEqual(response.status, status, text)
        return json.loads(text) if status == 200 else text

    async def subscribe(self, name='phone', rules=None, cookies=None):
        return await self.post('/api/push/subscribe', {'subscription': self.push.subscription(name), 'label': 'Telefono prova',
                                                       'rules': rules, 'consent': True}, cookies)

    async def settle(self):
        for _ in range(50):
            await asyncio.sleep(0)
        await self.service.sender.queue.join()
        for _ in range(20):
            if not self.service.sender.delayed:
                break
            await asyncio.sleep(0.01)
            await self.service.sender.queue.join()

    async def emit(self, kind, **fields):
        await self.service.on_event({'kind': kind, 'ts': '2026-11-25T12:00:00+00:00', **fields})
        await self.settle()

    async def test_subscription_requires_consent_valid_service_and_hides_endpoint(self):
        await self.post('/api/push/subscribe', {'subscription': self.push.subscription('x'), 'rules': None}, status=400)
        bad = self.push.subscription('y')
        bad['endpoint'] = 'https://evil.example/push/y'
        await self.post('/api/push/subscribe', {'subscription': bad, 'consent': True}, status=400)
        response = await self.client.post('/api/push/subscribe', json={'subscription': self.push.subscription('z'), 'consent': True},
                                          headers={**self.headers(), 'Origin': 'https://evil.example'})
        self.assertEqual(response.status, 403)
        result = await self.subscribe()
        self.assertTrue(result['renew_token'])
        endpoint = self.push.endpoint('phone')
        state = await self.post('/api/push/state', {'endpoint': endpoint})
        self.assertEqual(state['current']['id'], result['item']['id'])
        self.assertTrue(state['public_key'])
        self.assertNotIn(endpoint, json.dumps(state))
        admin = await self.client.get('/api/push/admin', headers=self.headers(admin=True))
        text = await admin.text()
        self.assertEqual(admin.status, 200)
        self.assertNotIn('/push/phone', text)
        self.assertNotIn('p256dh', text)
        self.assertEqual((await self.client.get('/api/push/admin', headers=self.headers())).status, 403)
        stored = (self.base / 'push_subscriptions.json').read_text()
        self.assertIn('/push/phone', stored)
        self.assertNotIn(result['renew_token'], stored)

    async def test_motion_is_debounced_and_follows_camera_acl(self):
        await self.subscribe(rules={'debounce_minutes': 5})
        # Forma dell'evento del bus API v1: type/time, camera = id camera, lens.
        await self.service.on_event({'type': 'motion', 'time': '2026-11-25T12:00:00+00:00', 'camera': 'test', 'lens': '1',
                                     'label': 'Ingresso', 'id': 'boot-1', 'start': '2026-11-25T12:00:00Z'})
        await self.settle()
        message = self.push.requests[0]['message']
        self.assertEqual(message['title'], 'Movimento · Ingresso')
        self.assertEqual(message['camera'], 'ip:test')
        self.assertTrue(message['url'].startswith('/video.html#lch-push&k=motion&c=ip%3Atest'))
        self.assertNotIn('preview', message)
        await self.emit('motion', camera='cam-ip-test-1')
        self.assertEqual(len(self.push.requests), 1, 'antirimbalzo per camera')
        device = self.device()
        self.change(action='pc', id=device['id'], name=device['name'], enabled=True, require_login=False, user_id='',
                    acl={'all': [], 'cameras': {'ip:test': ['view']}})
        await self.emit('motion', camera='cam-ip-other-1')
        self.assertEqual(len(self.push.requests), 1, 'camera non consentita')
        self.service.debouncer.clock = lambda: 10 ** 10
        await self.emit('motion', camera='cam-ip-test-1')
        self.assertEqual(len(self.push.requests), 2)
        self.assertIn('altri 1 eventi raggruppati', self.push.requests[1]['message']['body'])

    async def test_revocation_during_send_disabled_pc_and_password_change(self):
        await self.subscribe()
        await self.service.on_event({'kind': 'motion', 'camera': 'cam-ip-test-1', 'ts': '2026-11-25T12:00:00Z'})
        device = self.device()
        # Revoca dopo l'accodamento ma prima dell'invio: il worker ricontrolla i permessi.
        self.change(action='pc', id=device['id'], name=device['name'], enabled=False, require_login=False, user_id='', acl=None)
        await self.settle()
        self.assertEqual(self.push.requests, [])
        self.assertGreaterEqual(self.service.sender.stats['revoked'], 1)
        self.change(action='pc', id=device['id'], name=device['name'], enabled=True, require_login=False, user_id='', acl=None)
        self.service.debouncer.clock = lambda: 10 ** 10
        await self.emit('motion', camera='cam-ip-test-1')
        self.assertEqual(len(self.push.requests), 1)

    async def test_logged_in_user_password_change_revokes(self):
        self.registry.data['web_require_login'] = True
        self.change(action='user', name='Utente prova', login='utente', enabled=True, password='Fixture-password1!', acl=None)
        response = await self.client.post('/api/access/login', json={'login': 'utente', 'password': 'Fixture-password1!'}, headers=self.headers())
        self.assertEqual(response.status, 200)
        cookies = {**self.cookies, **{k: m.value for k, m in response.cookies.items()}}
        await self.subscribe(cookies=cookies)
        await self.emit('motion', camera='cam-ip-test-1')
        self.assertEqual(len(self.push.requests), 1)
        user = next(iter(self.registry.data['users']))
        self.change(action='user', id=user, name='Utente prova', login='utente', enabled=True, password='Another-password2!', acl=None)
        self.service.debouncer.clock = lambda: 10 ** 10
        await self.emit('motion', camera='cam-ip-test-1')
        self.assertEqual(len(self.push.requests), 1, 'nuova password: iscrizione non piu valida')

    async def test_plate_text_only_with_explicit_option_and_list_filter(self):
        device = self.device()
        self.change(action='pc', id=device['id'], name=device['name'], enabled=True, require_login=False, user_id='', acl=None, plates_enabled=True)
        result = await self.subscribe(rules={'events': {'plate': {'enabled': True, 'mode': 'list', 'plates': ['AB123CD']}}, 'debounce_minutes': 0})
        with self.assertLogs('localcamhub', 'INFO') as logs:
            logging.getLogger('localcamhub.push').info('marker')
            await self.emit('plate', camera='cam-ip-test-1', plate='ZZ999ZZ', event='e' * 32, image='')
            await self.emit('plate', camera='cam-ip-test-1', plate='AB123CD', event='e' * 32, image='')
        self.assertEqual(len(self.push.requests), 1)
        message = self.push.requests[0]['message']
        self.assertNotIn('AB123CD', json.dumps(message))
        self.assertIn('&e=' + 'e' * 32, message['url'])
        self.assertNotIn('AB123CD', '\n'.join(logs.output))
        rules = dict(result['item']['rules'], plate_text=True)
        await self.post('/api/push/rules', {'id': result['item']['id'], 'rules': rules})
        await self.emit('plate', camera='cam-ip-test-1', plate='AB123CD', event='f' * 32, image='')
        self.assertIn('Targa AB123CD', self.push.requests[1]['message']['body'])
        self.change(action='pc', id=device['id'], name=device['name'], enabled=True, require_login=False, user_id='', acl=None, plates_enabled=False)
        await self.emit('plate', camera='cam-ip-test-1', plate='AB123CD', event='f' * 32, image='')
        self.assertEqual(len(self.push.requests), 2, 'targhe non piu abilitate')

    async def test_preview_token_is_small_revocable_and_expires(self):
        await self.subscribe(rules={'preview': True})
        await self.emit('motion', camera='cam-ip-test-1')
        message = self.push.requests[0]['message']
        self.assertRegex(message['preview'], r'^/api/push/preview/[A-Za-z0-9_-]{43}$')
        self.assertEqual(self.snapshots, 1)
        response = await self.client.get(message['preview'])
        body = await response.read()
        self.assertEqual(response.status, 200)
        self.assertEqual(response.content_type, 'image/jpeg')
        from PIL import Image
        with Image.open(io.BytesIO(body)) as image:
            self.assertLessEqual(image.width, 320)
        self.assertEqual((await self.client.get('/api/push/preview/' + 'A' * 43)).status, 404)
        device = self.device()
        self.change(action='pc', id=device['id'], name=device['name'], enabled=True, require_login=False, user_id='',
                    acl={'all': [], 'cameras': {'ip:other': ['view']}})
        self.assertEqual((await self.client.get(message['preview'])).status, 403)
        self.change(action='pc', id=device['id'], name=device['name'], enabled=True, require_login=False, user_id='', acl=None)
        self.service.clock = lambda: 10 ** 10
        self.assertEqual((await self.client.get(message['preview'])).status, 404)

    async def test_camera_offline_online_needs_two_failures(self):
        await self.subscribe(rules={'debounce_minutes': 0})
        await self.service.probe_cameras()
        self.online['192.168.1.56'] = False
        await self.service.probe_cameras()
        await self.settle()
        self.assertEqual(self.push.requests, [], 'un solo timeout non e un guasto')
        await self.service.probe_cameras()
        await self.settle()
        self.assertEqual([r['message']['title'] for r in self.push.requests], ['Telecamera non raggiungibile · Cortile'])
        self.online['192.168.1.56'] = True
        await self.service.probe_cameras()
        await self.settle()
        self.assertEqual(self.push.requests[-1]['message']['title'], 'Telecamera di nuovo raggiungibile · Cortile')

    async def test_archive_and_disk_events_only_for_managers(self):
        await self.subscribe(rules={'events': {'archive_error': {'enabled': True}, 'disk_low': {'enabled': True}}, 'debounce_minutes': 0})
        usage = type('Usage', (), {'total': 100 * 1024 ** 3, 'free': 2 * 1024 ** 3})
        with patch.object(push_notifications.shutil, 'disk_usage', return_value=usage):
            self.service.check_archive()
            await self.settle()
        self.assertEqual(self.push.requests, [], 'eventi globali riservati agli amministratori')
        self.change(action='user', name='Admin', login='admin', enabled=True, password='Fixture-password1!', acl=None, access_admin=True)
        response = await self.client.post('/api/access/login', json={'login': 'admin', 'password': 'Fixture-password1!'}, headers=self.headers())
        cookies = {**self.cookies, **{k: m.value for k, m in response.cookies.items()}}
        await self.subscribe('admin-phone', rules={'events': {'archive_error': {'enabled': True}, 'disk_low': {'enabled': True}}, 'debounce_minutes': 0}, cookies=cookies)
        self.service.archive_state['disk_low'] = False
        with patch.object(push_notifications.shutil, 'disk_usage', return_value=usage):
            self.service.check_archive()
            self.archive.state.update(running=True, errors=0)
            self.service.check_archive()
            self.archive.state.update(running=False, errors=3)
            self.service.check_archive()
            self.service.check_archive()
            await self.settle()
        messages = {r['message']['title']: r['message'] for r in self.push.requests}
        self.assertEqual(sorted(messages), ['Disco dell archivio quasi pieno', 'Errore nella copia delle microSD'])
        self.assertTrue(all(r['name'] == 'admin-phone' for r in self.push.requests))
        self.assertIn('3 video da riprovare', messages['Errore nella copia delle microSD']['body'])
        self.assertIn('Liberi 2.0 GB su 100 GB (2%)', messages['Disco dell archivio quasi pieno']['body'])

    async def test_renew_with_token_only(self):
        result = await self.subscribe('old')
        old = self.push.endpoint('old')
        await self.post('/api/push/renew', {'old_endpoint': old, 'renew_token': 'x' * 43, 'subscription': self.push.subscription('new')}, status=403)
        renewed = await self.post('/api/push/renew', {'old_endpoint': old, 'renew_token': result['renew_token'], 'subscription': self.push.subscription('new')})
        self.assertNotEqual(renewed['renew_token'], result['renew_token'])
        self.assertEqual(len(self.service.store.all()), 1)
        await self.emit('motion', camera='cam-ip-test-1')
        self.assertEqual(self.push.requests[0]['name'], 'new')

    async def test_unsubscribe_and_other_device_isolation(self):
        result = await self.subscribe()
        other = await self.connect()
        await self.post('/api/push/unsubscribe', {'id': result['item']['id']}, cookies=other, status=404)
        await self.post('/api/push/test', {'id': result['item']['id']})
        await self.settle()
        self.assertEqual(self.push.requests[0]['message']['kind'], 'test')
        await self.post('/api/push/unsubscribe', {'id': result['item']['id']})
        self.assertEqual(self.service.store.all(), [])

    async def test_old_motion_and_plates_are_not_notified(self):
        await self.subscribe(rules={'debounce_minutes': 0})
        await self.emit('motion', camera='cam-ip-test-1', ts='2026-11-25T11:00:00+00:00')
        self.assertEqual(self.push.requests, [], 'lettura di una ricerca sul passato')
        await self.emit('motion', camera='cam-ip-test-1', ts='2026-11-25T11:55:00+00:00')
        self.assertEqual(len(self.push.requests), 1)

    async def test_bus_events_from_threads_reach_subscribers(self):
        await self.subscribe()
        self.assertIsInstance(self.bus, push_notifications.LocalBus, 'senza API v1 si usa il ripiego')
        self.assertIn(self.service.listener, self.bus.listeners)
        event = {'type': 'motion', 'camera': 'test', 'lens': '1', 'time': '2026-11-25T12:00:00Z'}
        await asyncio.to_thread(self.bus.publish_threadsafe, event)
        for _ in range(100):
            await asyncio.sleep(0.01)
            if self.push.requests:
                break
        await self.settle()
        self.assertEqual(len(self.push.requests), 1)

    async def test_plate_preview_found_from_event_id(self):
        device = self.device()
        self.change(action='pc', id=device['id'], name=device['name'], enabled=True, require_login=False, user_id='', acl=None, plates_enabled=True)
        crop = self.base / 'crop.jpg'
        crop.write_bytes(jpeg())
        self.archive.snapshots['c' * 64] = crop
        queries = []

        class Plates:
            @contextlib.contextmanager
            def database(self):
                class Db:
                    def execute(self, sql, args):
                        queries.append(args)
                        return type('Rows', (), {'fetchone': lambda self: ('c' * 64,)})()
                yield Db()
        self.app['plate_recognition'] = Plates()
        await self.subscribe(rules={'events': {'plate': {'enabled': True}}, 'preview': True})
        await self.service.on_event({'type': 'plate', 'time': '2026-11-25T12:00:00Z', 'camera': 'test', 'lens': '1',
                                     'plate': 'AB123CD', 'confidence': 0.9, 'event_id': 'd' * 32})
        await self.settle()
        self.assertNotIn('preview', self.push.requests[0]['message'], 'ritaglio targa solo con il testo targa')
        self.assertEqual(queries, [])
        result = (await self.post('/api/push/state', {'endpoint': self.push.endpoint('phone')}))['current']
        await self.post('/api/push/rules', {'id': result['id'], 'rules': dict(result['rules'], plate_text=True)})
        self.service.debouncer.clock = lambda: 10 ** 10
        await self.service.on_event({'type': 'plate', 'time': '2026-11-25T12:01:00Z', 'camera': 'test', 'lens': '1',
                                     'plate': 'AB123CD', 'confidence': 0.9, 'event_id': 'd' * 32})
        await self.settle()
        message = self.push.requests[1]['message']
        self.assertEqual(queries, [('d' * 32,)])
        self.assertEqual((await self.client.get(message['preview'])).status, 200)
        self.assertIn('&e=' + 'd' * 32, message['url'])


class ExistingBus(unittest.IsolatedAsyncioTestCase):
    """Con l'API v1 installata il servizio riusa app['event_bus'] e non tocca gli agganci."""

    async def test_reuses_installed_bus_and_leaves_motion_hook_alone(self):
        with tempfile.TemporaryDirectory() as folder:
            base = Path(folder)
            app = web.Application()
            app['access_camera_rows'] = lambda: {}
            archive = Archive(folder)
            app['recording_archive'] = archive

            class ApiBus:
                def __init__(self):
                    self.listeners = []
                    self.published = []

                def publish(self, event):
                    self.published.append(event)
            bus = app['event_bus'] = ApiBus()
            access = access_routes.Service(app, base, {'ip': '192.168.1.10', 'port': 9443}, lambda p: None).install()
            service = push_notifications.install(app, base, access, lambda p: None, lambda: {}, test_loopback=True)
            client = TestClient(TestServer(app))
            await client.start_server()
            try:
                self.assertIs(service.bus, bus)
                self.assertEqual(bus.listeners, [service.listener])
                self.assertFalse(hasattr(archive, 'on_motion_event'))
                service.publish('camera_offline', 'test', label='Ingresso')
                # Per tipo, non per posizione: su un disco reale quasi pieno il monitor
                # pubblica anche disk_low all'avvio.
                offline = [e for e in bus.published if e['type'] == 'camera_offline']
                self.assertEqual(len(offline), 1)
                self.assertEqual((offline[0]['camera'], offline[0]['lens']), ('test', '1'))
            finally:
                await client.close()
            self.assertEqual(bus.listeners, [], 'disiscritto alla chiusura')


class ChannelAdapters(unittest.IsolatedAsyncioTestCase):
    async def test_all_channels_off_by_default(self):
        channels = push_channels.Channels({}, clock=lambda: 0)
        self.assertEqual(channels.active, [])
        self.assertEqual({c['name'] for c in channels.public()}, {'ntfy', 'telegram', 'pushover', 'homeassistant'})
        channels.dispatch({'kind': 'motion', 'camera': 'cam-ip-test-1'}, 'Ingresso', datetime(2026, 11, 25, 12))
        self.assertIsNone(channels.session, 'nessuna connessione senza un canale attivo')

    async def test_enabled_ntfy_and_webhook_respect_kinds_and_plate_text(self):
        received = []

        async def handler(request):
            received.append((request.path, request.query.get('title', ''), (await request.read()).decode()))
            return web.Response(status=200)
        app = web.Application()
        app.router.add_post('/{tail:.*}', handler)
        server = TestServer(app, host='127.0.0.1')
        await server.start_server()
        try:
            url = str(server.make_url('/')).rstrip('/')
            channels = push_channels.Channels({
                'ntfy': {'enabled': 'true', 'url': url, 'topic': 'casa', 'kinds': 'plate,camera_offline', 'debounce_minutes': '0'},
                'homeassistant': {'enabled': 'true', 'webhook_url': url + '/api/webhook/localcamhub-test', 'kinds': 'camera_offline'},
                'telegram': {'enabled': 'true', 'bot_token': 'bad'}}, clock=lambda: 0, test_mode=True)
            self.assertIn('telegram', channels.problems)
            moment = datetime(2026, 11, 25, 12)
            channels.dispatch({'kind': 'motion', 'camera': 'cam-ip-test-1'}, 'Ingresso', moment)
            channels.dispatch({'kind': 'plate', 'camera': 'cam-ip-test-1', 'plate': 'AB123CD'}, 'Ingresso', moment)
            channels.dispatch({'kind': 'camera_offline', 'camera': 'test'}, 'Ingresso', moment)
            await asyncio.gather(*channels.tasks)
            await channels.close()
        finally:
            await server.close()
        paths = sorted(path for path, _, _ in received)
        self.assertEqual(paths, ['/api/webhook/localcamhub-test', '/casa', '/casa'])
        self.assertNotIn('AB123CD', json.dumps(received), 'testo targa escluso senza include_plate_text')
        self.assertIn('Targa riconosciuta · Ingresso', [title for _, title, _ in received])



if __name__ == '__main__':
    unittest.main()
