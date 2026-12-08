# Copyright (C) 2026 LocalCamHub contributors; SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Icona del server: finto pystray, Branding in una cartella temporanea, nessuna barra reale."""
import asyncio
import base64
import io
import logging
from pathlib import Path
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from PIL import Image
from localcamhub_app.server import branding_store as branding
from localcamhub_app.server import server_tray

ROOT = Path(__file__).resolve().parents[1]


def png(color, size=40):
    out = io.BytesIO(); Image.new('RGBA', (size, size), color).save(out, format='PNG')
    return base64.b64encode(out.getvalue()).decode('ascii')


class FakeIcon:
    def __init__(self, name, icon, title, menu=None):
        self.name = name; self.icon = icon; self.title = title; self.menu = menu
        self.running = False; self.stopped = False; self.notes = []; self.menu_updates = 0
    def run_detached(self): self.running = True
    def stop(self): self.stopped = True
    def notify(self, text, title=''): self.notes.append((title, text))
    def update_menu(self): self.menu_updates += 1


class FakeItem:
    def __init__(self, text, action, default=False): self.text = text; self.action = action; self.default = default


class FakeMenu:
    SEPARATOR = object()
    def __init__(self, *items): self.items = items


FAKE_PYSTRAY = SimpleNamespace(Icon=FakeIcon, MenuItem=FakeItem, Menu=FakeMenu)


def pixel(image):
    return image.convert('RGBA').getpixel((image.width // 2, image.height // 2))


class Tray(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(); self.data = Path(self.temp.name)
        self.store = branding.Store(self.data / 'branding_store.json')
        self.pages = []
        async def server_page():
            self.pages.append(1); return 'https://192.0.2.1:9443/video.html#server_open=ticket'
        self.app = {'access_service': SimpleNamespace(branding=self.store, server_page=server_page),
                    'engine_restart': threading.Event()}
    def tearDown(self): self.temp.cleanup()

    def tray(self, loop, stop=None):
        return server_tray.ServerTray(loop, self.app, self.data, 'https://192.0.2.1:9443/video.html',
                                      stop or asyncio.Event(), tray_module=FAKE_PYSTRAY)

    async def test_default_icon_is_the_project_icon(self):
        tray = self.tray(asyncio.get_running_loop()); self.assertTrue(tray.start())
        logo = Image.open(ROOT / 'site' / 'logo.png').convert('RGBA'); logo.thumbnail((64, 64))
        self.assertEqual(list(tray.icon.icon.getdata()), list(logo.getdata()))
        self.assertTrue(tray.icon.running); self.assertEqual(tray.icon.title, 'LocalCamHub - server')
        # The web page and the tray use the same project icon derived from assets/brand.
        brand = Image.open(ROOT / 'assets' / 'brand' / 'localcamhub-icon.png').convert('RGBA').resize((128, 128))
        self.assertEqual(pixel(brand), pixel(Image.open(ROOT / 'site' / 'logo.png')))

    async def test_custom_branding_icon_and_name_replace_default_without_restart(self):
        tray = self.tray(asyncio.get_running_loop()); tray.start()
        revision = self.store.snapshot()['revision']
        self.store.update({'revision': revision, 'name': 'Casa Rossi', 'image': png('#ff0000')})
        tray.refresh()
        self.assertEqual(pixel(tray.icon.icon), (255, 0, 0, 255)); self.assertEqual(tray.icon.title, 'Casa Rossi - server')
        self.assertEqual(tray.icon.menu.items[0].text(None), 'Apri Casa Rossi'); self.assertEqual(tray.icon.menu_updates, 1)
        tray.refresh(); self.assertEqual(tray.icon.menu_updates, 1)  # Unchanged revision: nothing to redraw.
        self.store.update({'revision': self.store.snapshot()['revision'], 'reset': True})
        tray.refresh()
        self.assertEqual(pixel(tray.icon.icon), pixel(server_tray.icon_image(None, self.data)))
        self.assertEqual(tray.icon.title, 'LocalCamHub - server')

    async def test_unreadable_custom_icon_falls_back_to_project_icon(self):
        self.assertEqual(pixel(server_tray.icon_image(b'not an image', self.data)), pixel(server_tray.icon_image(None, self.data)))

    async def test_data_site_override_is_used_like_the_web_page(self):
        (self.data / 'site').mkdir(); Image.new('RGBA', (128, 128), '#00ff00').save(self.data / 'site' / 'logo.png')
        self.assertEqual(pixel(server_tray.icon_image(None, self.data)), (0, 255, 0, 255))

    async def test_menu_opens_server_page_restarts_engine_and_stops_server(self):
        loop = asyncio.get_running_loop(); stop = asyncio.Event()
        tray = self.tray(loop, stop); tray.start()
        items = {item.text if isinstance(item.text, str) else 'open': item for item in tray.icon.menu.items if isinstance(item, FakeItem)}
        self.assertTrue(items['open'].default)
        self.assertEqual(set(items), {'open', 'Apri cartella dati', 'Apri registro', 'Riavvia motore video', 'Stato', 'Arresta server'})
        with patch.object(server_tray.webbrowser, 'open') as browser:
            await asyncio.to_thread(items['open'].action, tray.icon, None)  # pystray calls from its own thread.
        browser.assert_called_once_with('https://192.0.2.1:9443/video.html#server_open=ticket'); self.assertEqual(self.pages, [1])
        items['Riavvia motore video'].action(tray.icon, None); self.assertTrue(self.app['engine_restart'].is_set())
        items['Stato'].action(tray.icon, None); self.assertIn('https://192.0.2.1:9443/video.html', tray.icon.notes[-1][1])
        await asyncio.to_thread(items['Arresta server'].action, tray.icon, None)
        await asyncio.wait_for(stop.wait(), 1)
        tray.close(); self.assertIsNone(tray.icon)

    async def test_missing_pystray_or_no_desktop_keeps_server_running(self):
        tray = server_tray.ServerTray(asyncio.get_running_loop(), self.app, self.data, 'u', asyncio.Event())
        with patch.dict('sys.modules', {'pystray': None}):
            self.assertFalse(tray.start())
        class Broken(FakeIcon):
            def run_detached(self): raise OSError('no desktop')
        tray = server_tray.ServerTray(asyncio.get_running_loop(), self.app, self.data, 'u', asyncio.Event(),
                                      tray_module=SimpleNamespace(Icon=Broken, MenuItem=FakeItem, Menu=FakeMenu))
        self.assertFalse(tray.start()); self.assertIsNone(tray.icon); tray.refresh(); tray.close()


class Cli(unittest.TestCase):
    def test_serve_shows_tray_by_default_and_no_tray_disables_it(self):
        from localcamhub_app.server import localcamhub
        seen = []
        async def fake_serve(data, open_browser=False, tray=True): seen.append(tray)
        # main() attaches a rotating log file to the shared logger: keep it out of the temp dir.
        with tempfile.TemporaryDirectory() as temp, patch.object(localcamhub, 'serve', fake_serve),                 patch.object(localcamhub, 'RotatingFileHandler', lambda *args, **kwargs: logging.NullHandler()):
            localcamhub.main(['--data-dir', temp, 'serve']); localcamhub.main(['--data-dir', temp, 'serve', '--no-tray'])
        self.assertEqual(seen, [True, False])


if __name__ == '__main__':
    unittest.main()
