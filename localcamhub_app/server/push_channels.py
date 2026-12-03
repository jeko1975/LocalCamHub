# Copyright (C) 2026 LocalCamHub contributors; SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Canali alternativi facoltativi, TUTTI SPENTI di default.

ntfy, bot Telegram, Pushover e webhook di Home Assistant. Ognuno richiede una
scelta del proprietario (account, servizio esterno o server proprio) e si
attiva solo con ``enabled = true`` nella propria sezione di ``push.ini``.
Sono canali del server, non dell'utente: inviano a un solo destinatario
configurato dall'amministratore e non conoscono i permessi per camera, quindi
filtrano per ``kinds`` e ``cameras`` e non includono mai il testo targa
salvo ``include_plate_text = true``.
"""
import asyncio
import ipaddress
import logging
import re
from urllib.parse import quote, urlsplit

import aiohttp

from localcamhub_app.server import push_rules

LOG = logging.getLogger('localcamhub.push.channels')
KINDS = ('motion', 'plate', 'camera_offline', 'camera_online', 'sd_error', 'recording_error', 'disk_low')
TITLES = {'motion': 'Movimento', 'plate': 'Targa riconosciuta', 'camera_offline': 'Telecamera non raggiungibile',
          'camera_online': 'Telecamera di nuovo raggiungibile', 'sd_error': 'Errore copia microSD',
          'recording_error': 'Registrazione continua sospesa', 'disk_low': 'Disco archivio quasi pieno'}


class ChannelError(ValueError):
    pass


def _https(url, *, lan_http=False):
    parts = urlsplit(url or '')
    if parts.username is not None or parts.password is not None or parts.fragment or not parts.hostname:
        raise ChannelError('Indirizzo non valido.')
    if parts.scheme == 'https':
        return url.rstrip('/')
    if lan_http and parts.scheme == 'http':
        try:
            address = ipaddress.ip_address(parts.hostname)
        except ValueError:
            raise ChannelError('HTTP ammesso solo verso un IP privato della LAN.') from None
        if address.is_private and not address.is_loopback or address.is_loopback and lan_http == 'test':
            return url.rstrip('/')
    raise ChannelError('Serve HTTPS (HTTP solo verso un IP privato della LAN).')


class Channel:
    name = ''
    required = ()

    def __init__(self, settings, clock, test_mode=False):
        self.settings = settings
        self.test_mode = test_mode
        self.enabled = str(settings.get('enabled', 'false')).strip().lower() in ('1', 'true', 'yes', 'on')
        kinds = [k.strip() for k in settings.get('kinds', 'camera_offline,disk_low,sd_error,recording_error').split(',') if k.strip()]
        if any(k not in KINDS for k in kinds):
            raise ChannelError('Tipi di evento non validi.')
        self.kinds = set(kinds)
        cameras = [c.strip() for c in settings.get('cameras', '*').split(',') if c.strip()]
        self.cameras = None if cameras == ['*'] else set(cameras)
        self.plate_text = str(settings.get('include_plate_text', 'false')).strip().lower() in ('1', 'true', 'yes', 'on')
        try:
            self.debounce = int(settings.get('debounce_minutes', '5'))
        except ValueError:
            raise ChannelError('Intervallo non valido.') from None
        if not 0 <= self.debounce <= 240:
            raise ChannelError('Intervallo non valido.')
        if self.enabled:
            missing = [key for key in self.required if not str(settings.get(key, '')).strip()]
            if missing:
                raise ChannelError('Mancano: ' + ', '.join(missing) + '.')
            self.validate()
        self.debouncer = push_rules.Debouncer(clock)

    def validate(self):
        pass

    def accepts(self, event, camera_id):
        if not self.enabled or event['kind'] not in self.kinds:
            return False
        if self.cameras is not None and camera_id and camera_id not in self.cameras:
            return False
        return self.debouncer.admit(self.name, camera_id, event['kind'], self.debounce) is not None

    def text(self, event, label, moment):
        title = TITLES.get(event['kind'], 'Evento') + (' · ' + label if label else '')
        body = 'Ore ' + moment.strftime('%H:%M')
        if event['kind'] == 'plate' and self.plate_text and event.get('plate'):
            body = 'Targa ' + event['plate'] + ' · ' + body
        return title, body

    async def send(self, session, title, body, event):
        raise NotImplementedError

    def public(self):
        return {'name': self.name, 'enabled': self.enabled, 'kinds': sorted(self.kinds), 'plate_text': self.plate_text}


class Ntfy(Channel):
    name = 'ntfy'
    required = ('url', 'topic')

    def validate(self):
        self.url = _https(self.settings['url'], lan_http='test' if self.test_mode else True)
        if not re.fullmatch(r'[A-Za-z0-9_-]{1,64}', self.settings['topic']):
            raise ChannelError('Argomento ntfy non valido.')

    async def send(self, session, title, body, event):
        # Titolo nei parametri: le intestazioni HTTP non portano UTF-8 in modo affidabile.
        query = '?title=' + quote(title, safe='') + '&priority=' + ('4' if event['kind'] in ('motion', 'plate') else '3') + '&tags=' + event['kind']
        headers = {}
        token = self.settings.get('token', '').strip()
        if token:
            headers['Authorization'] = 'Bearer ' + token
        async with session.post(self.url + '/' + self.settings['topic'] + query, data=body.encode(), headers=headers) as response:
            await response.read()
            return response.status


class Telegram(Channel):
    name = 'telegram'
    required = ('bot_token', 'chat_id')

    def validate(self):
        if not re.fullmatch(r'\d{5,15}:[A-Za-z0-9_-]{30,64}', self.settings['bot_token']) or not re.fullmatch(r'-?\d{1,20}|@[A-Za-z0-9_]{5,32}', self.settings['chat_id']):
            raise ChannelError('Token o chat Telegram non validi.')
        self.url = _https(self.settings.get('api_url', 'https://api.telegram.org'), lan_http='test' if self.test_mode else False)

    async def send(self, session, title, body, event):
        async with session.post(self.url + '/bot' + self.settings['bot_token'] + '/sendMessage',
                                json={'chat_id': self.settings['chat_id'], 'text': title + '\n' + body}) as response:
            await response.read()
            return response.status


class Pushover(Channel):
    name = 'pushover'
    required = ('app_token', 'user_key')

    def validate(self):
        if not all(re.fullmatch(r'[A-Za-z0-9]{30}', self.settings[k]) for k in self.required):
            raise ChannelError('Chiavi Pushover non valide.')
        self.url = _https(self.settings.get('api_url', 'https://api.pushover.net'), lan_http='test' if self.test_mode else False)

    async def send(self, session, title, body, event):
        async with session.post(self.url + '/1/messages.json', data={'token': self.settings['app_token'], 'user': self.settings['user_key'],
                                                                     'title': title, 'message': body}) as response:
            await response.read()
            return response.status


class HomeAssistant(Channel):
    """Webhook locale: un'automazione di Home Assistant inoltra all'app companion (notify.mobile_app_*)."""
    name = 'homeassistant'
    required = ('webhook_url',)

    def validate(self):
        self.url = _https(self.settings['webhook_url'], lan_http='test' if self.test_mode else True)
        if not re.search(r'/api/webhook/[A-Za-z0-9_-]{8,128}$', self.url):
            raise ChannelError('Webhook Home Assistant non valido.')

    async def send(self, session, title, body, event):
        payload = {'kind': event['kind'], 'title': title, 'message': body, 'ts': event.get('ts', '')}
        async with session.post(self.url, json=payload) as response:
            await response.read()
            return response.status


ADAPTERS = {cls.name: cls for cls in (Ntfy, Telegram, Pushover, HomeAssistant)}


class Channels:
    def __init__(self, sections, *, clock, session_factory=None, test_mode=False):
        self.items = []
        self.problems = {}
        for name, cls in ADAPTERS.items():
            try:
                self.items.append(cls(sections.get(name, {}), clock, test_mode))
            except ChannelError as error:
                self.problems[name] = str(error)
        self.session_factory = session_factory or (lambda: aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=15), trust_env=False))
        self.session = None
        self.tasks = set()

    @property
    def active(self):
        return [c for c in self.items if c.enabled]

    async def start(self):
        pass

    async def close(self):
        for task in list(self.tasks):
            task.cancel()
        await asyncio.gather(*self.tasks, return_exceptions=True)
        if self.session is not None:
            await self.session.close()
            self.session = None

    def dispatch(self, event, label, moment):
        if not self.active:
            return
        if self.session is None:
            self.session = self.session_factory()
        camera_id = (event.get('camera') or '')
        if camera_id.startswith('cam-ip-'):
            camera_id = camera_id[7:].rsplit('-', 1)[0]
        for channel in self.active:
            if len(self.tasks) >= 32 or not channel.accepts(event, camera_id):
                continue
            title, body = channel.text(event, label, moment)
            task = asyncio.create_task(self._send(channel, title, body, event))
            self.tasks.add(task)
            task.add_done_callback(self.tasks.discard)

    async def _send(self, channel, title, body, event):
        for attempt in range(2):
            try:
                status = await channel.send(self.session, title, body, event)
                if 200 <= status < 300:
                    return True
                LOG.warning('push_channel_rejected channel=%s status=%d', channel.name, status)
                if status < 500 and status != 429:
                    return False
            except (aiohttp.ClientError, asyncio.TimeoutError, OSError) as error:
                LOG.info('push_channel_network channel=%s error_class=%s', channel.name, type(error).__name__)
            if attempt == 0:
                await asyncio.sleep(5 if not channel.test_mode else 0)
        return False

    def public(self):
        return [{**c.public(), 'problem': self.problems.get(c.name, '')} for c in self.items] + \
               [{'name': n, 'enabled': False, 'kinds': [], 'plate_text': False, 'problem': p} for n, p in self.problems.items()]
