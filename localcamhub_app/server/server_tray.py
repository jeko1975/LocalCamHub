# Copyright (C) 2026 LocalCamHub contributors; SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Icona del server nell'area di notifica di Windows.

Mostra l'icona del progetto (site/logo.png, generata da assets/brand) finche
l'amministratore non sceglie un'icona personalizzata in Branding; nome e icona
seguono le modifiche senza riavvio. Il menu riapre la pagina del server con la
sua identita protetta (server_page), mai con un login personale.
"""
import asyncio
import io
import logging
import os
from pathlib import Path
import sys
import webbrowser
from PIL import Image, UnidentifiedImageError

LOG = logging.getLogger('localcamhub')
SIZE = 64


def site_logo(data):
    """Same lookup as the web page: data/site overrides the packaged site."""
    bundled = Path(__file__).resolve().parents[2] / 'site'
    if not bundled.is_dir():
        bundled = Path(sys.prefix) / 'share' / 'localcamhub' / 'site'
    site = Path(data) / 'site' if (Path(data) / 'site').is_dir() else bundled
    return site / 'logo.png'


def icon_image(custom, data):
    """Custom Branding PNG when valid, otherwise the project icon."""
    for source in ((io.BytesIO(custom),) if custom else ()) + (site_logo(data),):
        try:
            with Image.open(source) as image:
                result = image.convert('RGBA')
            result.thumbnail((SIZE, SIZE))
            return result
        except (OSError, ValueError, UnidentifiedImageError, Image.DecompressionBombError):
            continue
    return Image.new('RGBA', (SIZE, SIZE), '#0f2238')


class ServerTray:
    def __init__(self, loop, app, data, url, stop, tray_module=None):
        self.loop = loop; self.app = app; self.data = Path(data); self.url = url; self.stop_event = stop
        self.branding = app['access_service'].branding
        self.module = tray_module; self.icon = None; self.revision = None; self.name = 'LocalCamHub'

    def start(self):
        if self.module is None:
            try:
                import pystray
            except ImportError:
                LOG.warning('Icona del server non disponibile: installare pystray (pip install -e .).')
                return False
            self.module = pystray
        tray = self.module
        snapshot = self.branding.snapshot(); self.revision = snapshot['revision']; self.name = snapshot['name']
        menu = tray.Menu(
            tray.MenuItem(lambda item: 'Apri ' + self.name, self.open_page, default=True),
            tray.MenuItem('Apri cartella dati', self.open_data),
            tray.MenuItem('Apri registro', self.open_log),
            tray.MenuItem('Riavvia motore video', self.restart_engine),
            tray.MenuItem('Stato', self.show_status),
            tray.Menu.SEPARATOR,
            tray.MenuItem('Arresta server', self.shutdown))
        try:
            self.icon = tray.Icon('LocalCamHubServer', icon_image(self.branding.icon(), self.data), self.title(), menu=menu)
            self.icon.run_detached()
        except Exception as exc:  # Session without a desktop (service): the server keeps running.
            LOG.warning('Icona del server non avviata: %s', type(exc).__name__)
            self.icon = None
            return False
        return True

    def title(self):
        return (self.name + ' - server')[:120]

    def refresh(self):
        """Follow Branding changes; called from the server loop."""
        if not self.icon:
            return
        snapshot = self.branding.snapshot()
        if snapshot['revision'] == self.revision:
            return
        self.revision = snapshot['revision']; self.name = snapshot['name']
        self.icon.icon = icon_image(self.branding.icon(), self.data)
        self.icon.title = self.title()
        try:
            self.icon.update_menu()
        except Exception:
            pass

    def close(self):
        if self.icon:
            try:
                self.icon.stop()
            except Exception:
                pass
            self.icon = None

    def notify(self, text):
        if self.icon:
            try:
                self.icon.notify(text, self.name)
            except Exception:
                pass

    def open_page(self, icon=None, item=None):
        future = asyncio.run_coroutine_threadsafe(self.app['access_service'].server_page(), self.loop)
        try:
            webbrowser.open(future.result(10))
        except Exception:
            self.notify('Pagina del server non disponibile: controllare il registro.')

    def open_data(self, icon=None, item=None):
        os.startfile(self.data)

    def open_log(self, icon=None, item=None):
        log = self.data / 'log' / 'localcamhub.log'
        os.startfile(log if log.is_file() else self.data / 'log')

    def restart_engine(self, icon=None, item=None):
        self.app['engine_restart'].set()
        self.notify('Riavvio del motore video richiesto.')

    def show_status(self, icon=None, item=None):
        self.notify('In esecuzione su ' + self.url + '\nDati: ' + str(self.data))

    def shutdown(self, icon=None, item=None):
        self.loop.call_soon_threadsafe(self.stop_event.set)
