# Copyright (C) 2026 LocalCamHub contributors; SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Account Tapo comune: credenziali e telecamere fittizie, nessuna connessione reale."""
import asyncio
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from aiohttp.test_utils import TestClient, TestServer
from localcamhub_app.cameras import camera_autoconfig
from localcamhub_app.cameras import ip_cameras as cameras
from localcamhub_app.cameras import shared_account as shared
from localcamhub_app.server import video_server as video
import test_ip_cameras as fixtures

NETWORK = '192.168.50.0/24'; SERVER = '192.168.50.200'
SECRET = 'fixture-shared-secret'


def tapo(last, **changes):
    return cameras.normalize({'label': f'Tapo .{last}', 'host': f'192.168.50.{last}', 'provider': 'tapo', 'paths': '/stream1',
                              'enabled': False, **changes}, NETWORK, SERVER)


def rows():
    return {'a': tapo(11), 'b': tapo(12), 'c': tapo(13), 'd': tapo(14), 'hik': fixtures.row(host='192.168.50.15')}


class Camera:
    """Fake RTSP side: closed ports, accepted secret, wrong secret, missing second path."""
    def __init__(self, closed=(), refuse=(), missing=()):
        self.closed = set(closed); self.refuse = set(refuse); self.missing = set(missing); self.tcp = []; self.probed = []
    def tcp_open(self, host, port, server, timeout):
        self.tcp.append((host, port, server)); return host not in self.closed
    async def probe(self, row):
        self.probed.append((row['host'], row['username'], row['password']))
        results = []
        for path in row['paths'].split(', '):
            if row['host'] in self.refuse or row['password'] != SECRET:
                results.append({'path': path, 'ok': False, 'message': 'Credenziali rifiutate.'}); break
            if path in self.missing:
                results.append({'path': path, 'ok': False, 'message': 'Percorso video non disponibile (RTSP 404).'})
            else:
                results.append({'path': path, 'ok': True, 'message': 'Accesso RTSP confermato.'})
        return {'ok': all(r['ok'] for r in results), 'results': results, 'message': ''}


def body(**changes):
    return {'username': 'fixture-user', 'password': SECRET, 'ids': ['a', 'b', 'c', 'd'], 'enable': True, **changes}


class Validation(unittest.TestCase):
    def test_requests_are_bounded_to_configured_tapo_cameras(self):
        data = rows()
        for value in (body(password=''), body(username=''), body(ids=[]), body(ids=['a', 'a']), body(ids=['missing']),
                      body(ids=['hik']), body(username='x\nInjected'), body(password='x' * 257), body(enable='yes'),
                      {**body(), 'host': '192.168.50.99'}, ['not', 'a', 'dict'], body(ids='a')):
            with self.subTest(value=value), self.assertRaises(shared.SharedAccountError):
                shared.validate(value, data)
        self.assertEqual(shared.validate(body(ids=['b']), data)['ids'], ['b'])


class Run(unittest.IsolatedAsyncioTestCase):
    async def run_shared(self, camera, request=None, limiter=None, data=None):
        data = data or rows(); limiter = limiter or camera_autoconfig.Controller()
        work = shared.validate(request or body(), data)
        updates, report = await shared.run(work, data, server=SERVER, limiter=limiter, tcp_open=camera.tcp_open, probe=camera.probe)
        self.assertEqual(work['password'], '')
        self.assertNotIn(SECRET, repr(report))
        return updates, report, limiter

    async def test_accepted_cameras_are_saved_and_enabled_closed_ones_never_get_credentials(self):
        camera = Camera(closed={'192.168.50.13'})
        updates, report, _ = await self.run_shared(camera)
        self.assertEqual([item['status'] for item in report['items']], ['ok_enabled', 'ok_enabled', 'closed', 'ok_enabled'])
        self.assertEqual(set(updates), {'a', 'b', 'd'}); self.assertTrue(all(u['enabled'] and u['password'] == SECRET for u in updates.values()))
        self.assertNotIn('192.168.50.13', [host for host, _, _ in camera.probed])
        self.assertTrue(all(server == SERVER and port == 554 for _, port, server in camera.tcp))
        self.assertEqual((report['state'], report['saved']), ('done', 3))

    async def test_first_rejection_stops_and_later_cameras_are_not_tried(self):
        camera = Camera(refuse={'192.168.50.12'})
        updates, report, limiter = await self.run_shared(camera)
        self.assertEqual([item['status'] for item in report['items']], ['ok_enabled', 'credentials', 'skipped', 'skipped'])
        self.assertEqual([host for host, _, _ in camera.probed], ['192.168.50.11', '192.168.50.12'])
        self.assertEqual(set(updates), {'a'}); self.assertEqual(report['state'], 'stopped')
        self.assertEqual(len(limiter.rejections['192.168.50.12']), 1)  # Same register as guided enrollment.

    async def test_wrong_password_reaches_only_one_camera(self):
        camera = Camera()
        updates, report, _ = await self.run_shared(camera, body(password='fixture-wrong'))
        self.assertEqual(updates, {}); self.assertEqual(len(camera.probed), 1)
        self.assertEqual(report['message'], 'Account non salvato su nessuna telecamera. Interrotto al primo rifiuto delle credenziali.')

    async def test_locked_address_is_skipped_without_another_attempt(self):
        limiter = camera_autoconfig.Controller(); limiter.rejections['192.168.50.11'] = [999.0] * limiter.LIMIT
        camera = Camera(); data = rows(); work = shared.validate(body(ids=['a', 'b']), data)
        updates, report = await shared.run(work, data, server=SERVER, limiter=limiter, tcp_open=camera.tcp_open, probe=camera.probe, clock=lambda: 1000.0)
        self.assertEqual([item['status'] for item in report['items']], ['locked', 'ok_enabled'])
        self.assertEqual([host for host, _, _ in camera.probed], ['192.168.50.12']); self.assertEqual(set(updates), {'b'})

    async def test_accepted_account_with_missing_lens_path_is_saved_without_enabling(self):
        data = rows(); data['a'] = tapo(11, paths='/stream1, /stream6')
        updates, report, _ = await self.run_shared(Camera(missing={'/stream6'}), body(ids=['a']), data=data)
        self.assertEqual(report['items'][0]['status'], 'paths'); self.assertFalse(updates['a']['enabled'])

    async def test_without_enable_existing_visibility_is_kept(self):
        data = rows(); data['b'] = tapo(12, enabled=True)
        updates, _, _ = await self.run_shared(Camera(), body(ids=['a', 'b'], enable=False), data=data)
        self.assertEqual((updates['a']['enabled'], updates['b']['enabled']), (False, True))

    async def test_apply_ignores_cameras_changed_or_removed_meanwhile(self):
        original = rows(); fresh = rows(); fresh['b'] = tapo(99); fresh.pop('c')
        updates = {key: {'username': 'u', 'password': SECRET, 'enabled': True} for key in ('a', 'b', 'c')}
        self.assertEqual(shared.apply(fresh, updates, original, NETWORK, SERVER), ['a'])
        self.assertEqual(fresh['a']['password'], SECRET); self.assertEqual(fresh['b']['password'], '')

    async def test_one_run_at_a_time(self):
        controller = shared.Controller(); gate = asyncio.Event(); camera = Camera()
        async def slow(row):
            await gate.wait(); return await camera.probe(row)
        first = asyncio.create_task(controller.run(body(ids=['a']), rows(), server=SERVER, limiter=camera_autoconfig.Controller(), tcp_open=camera.tcp_open, probe=slow))
        for _ in range(20):
            await asyncio.sleep(0)
            if controller.active: break
        with self.assertRaises(shared.Busy):
            await controller.run(body(ids=['b']), rows(), server=SERVER, limiter=camera_autoconfig.Controller(), tcp_open=camera.tcp_open, probe=camera.probe)
        gate.set(); await first; self.assertFalse(controller.active)


class Route(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory(); self.base = Path(self.temp.name)
        cameras.save(self.base / 'ip_cameras.ini', rows(), lambda p: None)
        self.backend = fixtures.Backend(); self.patch = patch.object(video.aiohttp, 'ClientSession', return_value=self.backend); self.patch.start()
        self.client = TestClient(TestServer(video.make_app({'ip': SERVER, 'lan_network': NETWORK, 'width': 640, 'height': 480, 'fps': 20, 'bitrate': 800000}, self.base)))
        await self.client.start_server()
        self.origin = {'Origin': 'https://' + self.client.make_url('/').authority}
    async def asyncTearDown(self):
        await self.client.close(); self.patch.stop(); self.temp.cleanup()

    async def test_route_saves_only_accepted_cameras_and_never_returns_the_password(self):
        camera = Camera(refuse={'192.168.50.13'})
        with patch.object(video, 'protect_private_key', lambda p: None), patch.object(camera_autoconfig, 'tcp_open', camera.tcp_open), \
                patch.object(cameras, 'probe', camera.probe), patch.object(shared.ip_cameras, 'probe', camera.probe):
            response = await self.client.post('/api/ip-cameras/shared-account', json=body(), headers=self.origin)
            self.assertEqual(response.status, 200); text = await response.text()
        self.assertNotIn(SECRET, text)
        data = await response.json(); self.assertEqual([item['status'] for item in data['items']], ['ok_enabled', 'ok_enabled', 'credentials', 'skipped'])
        saved = cameras.load(self.base / 'ip_cameras.ini', NETWORK, SERVER)
        self.assertEqual([(saved[k]['password'] == SECRET, saved[k]['enabled']) for k in 'abcd'], [(True, True), (True, True), (False, False), (False, False)])
        self.assertEqual(saved['hik']['password'], 'test-only-secret')
        listing = await (await self.client.get('/api/ip-cameras')).text(); self.assertNotIn(SECRET, listing)

    async def test_route_requires_server_browser_and_origin(self):
        response = await self.client.post('/api/ip-cameras/shared-account', json=body())
        self.assertEqual(response.status, 403)
        self.client.server.app['config']['ip'] = '192.168.50.222'
        with patch.object(video.web.Request, 'remote', new=property(lambda self: '192.168.50.99')):
            response = await self.client.post('/api/ip-cameras/shared-account', json=body(), headers=self.origin)
            self.assertEqual(response.status, 403)
        self.assertEqual(cameras.load(self.base / 'ip_cameras.ini', NETWORK, SERVER)['a']['password'], '')

    async def test_invalid_request_is_rejected_before_any_connection(self):
        camera = Camera()
        with patch.object(camera_autoconfig, 'tcp_open', camera.tcp_open):
            response = await self.client.post('/api/ip-cameras/shared-account', json=body(ids=['hik']), headers=self.origin)
        self.assertEqual(response.status, 400); self.assertEqual(camera.tcp, [])


if __name__ == '__main__':
    unittest.main()
