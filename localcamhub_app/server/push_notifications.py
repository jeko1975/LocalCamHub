# Copyright (C) 2026 LocalCamHub contributors; SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Notifiche push sul telefono (Web Push standard) dagli eventi di LocalCamHub.

Flusso: ``app['event_bus']`` (bus dell'API v1, ``api_v1.EventBus``) -> regole
dell'iscrizione -> permessi del soggetto ->
antirimbalzo -> coda ``push_sender``. I permessi si rivalutano anche subito prima
dell'invio e a ogni richiesta di anteprima. Vedi docs/PUSH_NOTIFICATIONS.md.

File di esercizio (fuori dal repository, protetti):
  push_vapid.json          coppia di chiavi VAPID del server
  push_subscriptions.json  iscrizioni e regole
  push.ini                 impostazioni facoltative (modello: examples/push.ini.example)
"""
import asyncio
import configparser
import hashlib
import io
import logging
import re
import secrets
import shutil
import time
import uuid
from collections import OrderedDict
from datetime import datetime, timezone
from urllib.parse import quote

from aiohttp import web

from localcamhub_app.cameras import ip_cameras
from localcamhub_app.server import push_channels
from localcamhub_app.server import push_rules
from localcamhub_app.server import push_sender
from localcamhub_app.server import push_store
from localcamhub_app.server import webpush_crypto as crypto

LOG = logging.getLogger('localcamhub.push')
TOKEN_RE = re.compile(r'^[A-Za-z0-9_-]{43}$')
DEFAULTS = {'enabled': True, 'subject': 'mailto:localcamhub@localcamhub.invalid', 'disk_low_percent': 10,
            'disk_low_gb': 5, 'probe_seconds': 60, 'preview_minutes': 15, 'recording_error_seconds': 180}
TITLES = {'motion': 'Movimento', 'plate': 'Targa riconosciuta', 'camera_offline': 'Telecamera non raggiungibile',
          'camera_online': 'Telecamera di nuovo raggiungibile', 'sd_error': 'Errore nella copia delle microSD',
          'recording_error': 'Registrazione continua sospesa', 'disk_low': 'Disco dell archivio quasi pieno',
          'archive_error': 'Errore archivio', 'test': 'Notifica di prova'}
URGENCY = {'motion': 'high', 'plate': 'high', 'camera_offline': 'normal', 'camera_online': 'low',
           'sd_error': 'normal', 'recording_error': 'normal', 'disk_low': 'normal', 'test': 'normal'}
GLOBAL_KINDS = ('sd_error', 'disk_low')
# Movimento e targhe piu' vecchi di cosi' non si notificano: il bus API v1 riporta anche
# le letture delle ricerche su registrazioni passate (backfill, microSD).
MAX_EVENT_AGE = 15 * 60


def load_settings(path):
    """push.ini facoltativo. Un file non valido disattiva la funzione, non la indovina."""
    settings = dict(DEFAULTS)
    sections = {}
    if not path.exists():
        return settings, sections, ''
    parser = configparser.ConfigParser(interpolation=None)
    try:
        parser.read(path, encoding='utf-8-sig')
        if parser.has_section('push'):
            row = parser['push']
            settings['enabled'] = row.getboolean('enabled', True)
            subject = row.get('subject', DEFAULTS['subject']).strip()
            if not re.fullmatch(r'(?:mailto:[^@\s]{1,64}@[A-Za-z0-9.-]{1,120}|https://[A-Za-z0-9.-]{1,120}(?:/\S{0,60})?)', subject):
                raise ValueError('subject')
            settings['subject'] = subject
            for key, low, high in (('disk_low_percent', 1, 50), ('disk_low_gb', 1, 10000), ('probe_seconds', 30, 3600),
                                   ('preview_minutes', 1, 60), ('recording_error_seconds', 60, 3600)):
                value = row.getint(key, DEFAULTS[key])
                if not low <= value <= high:
                    raise ValueError(key)
                settings[key] = value
        sections = {name: dict(parser[name]) for name in parser.sections() if name != 'push'}
        return settings, sections, ''
    except (OSError, ValueError, configparser.Error):
        return {**settings, 'enabled': False}, {}, 'push.ini non valido: notifiche disattivate.'


def thumbnail(data, size=(320, 240)):
    """JPEG piccolo e senza metadati: l'anteprima viaggia solo in LAN su richiesta."""
    from PIL import Image
    with Image.open(io.BytesIO(data)) as image:
        if image.width * image.height > 32 * 1024 ** 2:
            raise ValueError('Immagine troppo grande.')
        image = image.convert('RGB')
        image.thumbnail(size)
        out = io.BytesIO()
        image.save(out, 'JPEG', quality=60, optimize=True)
    return out.getvalue()


async def tcp_probe(host, port, timeout=3):
    try:
        _, writer = await asyncio.wait_for(asyncio.open_connection(host, port), timeout)
    except (OSError, asyncio.TimeoutError):
        return False
    writer.close()
    try:
        await asyncio.wait_for(writer.wait_closed(), 1)
    except (OSError, asyncio.TimeoutError):
        pass
    return True


class LocalBus:
    """Ripiego con la stessa interfaccia di ``api_v1.EventBus`` quando l'API v1 non c'e'.

    ``listeners``: funzioni sincrone chiamate nel loop; ``publish`` dal loop,
    ``publish_threadsafe`` da altri thread. Nessun aggancio proprio: senza API v1
    arrivano solo gli eventi delle sonde di questo modulo.
    """

    def __init__(self, loop):
        self.loop = loop
        self.listeners = []

    def publish(self, event):
        event = dict(event)
        event.setdefault('time', datetime.now(timezone.utc).isoformat(timespec='seconds'))
        for listener in list(self.listeners):
            try:
                listener(event)
            except Exception as error:
                LOG.warning('push_bus_listener_failed error_class=%s', type(error).__name__)
        return event

    def publish_threadsafe(self, event):
        self.loop.call_soon_threadsafe(self.publish, event)


def snapshot_capture(row, lens):
    from localcamhub_app.cameras import camera_snapshot
    return camera_snapshot.capture(row, lens)


class Service:
    def __init__(self, app, base, access, protect, rows, *, hosts=push_store.PUSH_HOSTS, clock=time.time,
                 session_factory=None, probe=tcp_probe, snapshot=snapshot_capture, local_now=None, backoff=push_sender.BACKOFF,
                 channels_test_mode=False, test_loopback=False):
        self.app = app
        self.base = base
        self.access = access
        self.rows = rows
        self.clock = clock
        self.probe = probe
        self.snapshot = snapshot
        self.local_now = local_now or push_rules.server_now
        settings_path = base / 'push.ini'
        if settings_path.exists():
            # Puo' contenere token dei canali esterni: stessa protezione di ip_cameras.ini.
            try:
                protect(settings_path)
            except OSError:
                pass
        self.settings, sections, self.problem = load_settings(settings_path)
        self.store = push_store.Store(base / 'push_subscriptions.json', protect, hosts, test_loopback)
        if self.store.fault:
            self.problem = 'File push_subscriptions.json non leggibile: notifiche sospese, il file non viene sovrascritto.'
        self.keys = None
        try:
            self.keys = crypto.VapidKeys.load_or_create(base / 'push_vapid.json', protect)
        except (OSError, ValueError):
            self.problem = 'Chiavi VAPID non leggibili: notifiche disattivate.'
        self.sender = push_sender.Sender(self.store, self.keys, self.settings['subject'], self.subject_valid,
                                         session_factory=session_factory, clock=clock, backoff=backoff)
        self.channels = push_channels.Channels(sections, clock=clock, session_factory=session_factory, test_mode=channels_test_mode)
        self.debouncer = push_rules.Debouncer(clock)
        self.previews = OrderedDict()
        self.tokens = {}
        self.camera_state = {}
        self.archive_state = {'running': False, 'reported': set(), 'retry_since': {}, 'disk_low': False}
        self.tasks = []
        self.pending = set()
        self.bus = None

    # --- stato ------------------------------------------------------------
    @property
    def available(self):
        return bool(self.settings['enabled'] and self.keys and not self.store.fault and not self.problem)

    # --- permessi ---------------------------------------------------------
    def _synthetic(self, item):
        now = self.access.registry.clock()
        return {'id': 'push:' + item['id'], 'pc_id': item['pc_id'], 'user_id': item['user_id'],
                'auth_tag': item['auth_tag'], 'desktop': item['desktop'], 'started': now, 'last': now,
                'approval': 'approved'}

    def subject_valid(self, item):
        """Il soggetto e' ancora abilitato: PC attivo, utente attivo, stessa password, login se richiesto."""
        registry = self.access.registry
        with registry.lock:
            session = self._synthetic(item)
            if registry.state(session) != 'allowed':
                return False
            if registry.data.get('web_require_login', True) and not (item['desktop'] or item['user_id']):
                return False
            return True

    def authorize(self, item, resource=None, kind='test'):
        registry = self.access.registry
        with registry.lock:
            if not self.subject_valid(item):
                return False
            session = self._synthetic(item)
            _, user = registry.subject(session)
            manager = bool(user and user.get('access_admin', False) and user.get('password_hash'))
            if kind == 'test':
                return True
            if kind in GLOBAL_KINDS:
                return manager
            if not resource:
                return False
            if kind == 'plate':
                return registry.plates_enabled(session) and registry.permits(session, resource, 'recordings')
            if kind == 'recording_error':
                return manager or registry.permits(session, resource, 'configure')
            return registry.permits(session, resource, 'view')

    # --- eventi -----------------------------------------------------------
    @staticmethod
    def normalize(event):
        """Evento del bus API v1 ({type, time, camera=id, lens, ...}) in forma interna."""
        camera = str(event.get('camera') or '')
        lens = str(event.get('lens') or '1')
        if camera.startswith(ip_cameras.PREFIX):
            # Nome di canale cam-ip-<id>-<obiettivo>, accettato per compatibilita'.
            camera, _, lens = camera[len(ip_cameras.PREFIX):].rpartition('-')
        return {**event, 'kind': event.get('type') or event.get('kind') or '', 'ts': event.get('time') or event.get('ts') or '',
                'camera': camera, 'lens': lens if lens.isdigit() and 1 <= int(lens) <= 4 else '1',
                'event': event.get('event_id') or event.get('event') or ''}

    def describe(self, event):
        camera, lens = event.get('camera') or '', int(event.get('lens') or 1)
        if not camera or not ip_cameras.ID_RE.fullmatch(camera):
            return None, '', '', lens
        try:
            rows = self.rows()
        except Exception:
            rows = {}
        channel = ip_cameras.channels(rows).get(ip_cameras.PREFIX + camera + '-' + str(lens))
        row = rows.get(camera)
        label = channel['label'] if channel else row['label'] if row else str(event.get('label') or camera)[:100]
        return 'ip:' + camera, label, camera, lens

    def local_time(self, ts):
        try:
            moment = datetime.fromisoformat(str(ts).replace('Z', '+00:00'))
            if moment.tzinfo is None:
                moment = moment.replace(tzinfo=timezone.utc)
        except ValueError:
            moment = datetime.now(timezone.utc)
        return moment.astimezone(self.local_now().tzinfo)

    def listener(self, event):
        """Ascoltatore sincrono del bus: il lavoro vero gira in un task del loop."""
        if not self.available or len(self.pending) >= 256:
            return
        task = asyncio.get_running_loop().create_task(self.on_event(event))
        self.pending.add(task)
        task.add_done_callback(self.pending.discard)

    async def on_event(self, event):
        if not self.available:
            return
        event = self.normalize(event)
        kind = event['kind']
        group = push_rules.EVENT_GROUP.get(kind)
        if group is None:
            return
        resource, label, camera_id, lens = self.describe(event)
        if kind not in GLOBAL_KINDS and not resource:
            return
        moment = self.local_time(event.get('ts'))
        if kind in ('motion', 'plate') and self.clock() - moment.timestamp() > MAX_EVENT_AGE:
            return
        probe = {'kind': kind, 'resource': resource, 'plate': event.get('plate', '')}
        recipients = []
        for item in self.store.all():
            if not push_rules.matches(item['rules'], probe, moment) or not self.authorize(item, resource, kind):
                continue
            grouped = self.debouncer.admit(item['id'], resource, kind, item['rules']['debounce_minutes'])
            if grouped is not None:
                recipients.append((item, grouped))
        self.channels.dispatch(event, label, moment)
        if not recipients:
            return
        event_id = uuid.uuid4().hex[:16]
        wants = [item for item, _ in recipients if self.preview_wanted(item, kind)]
        preview = await self.prepare_preview(event, camera_id, lens) if wants else None
        for item, grouped in recipients:
            message = self.message(event, event_id, label, resource, moment, grouped, item)
            if preview and self.preview_wanted(item, kind):
                message['preview'] = '/api/push/preview/' + self.preview_token(event_id, preview, item, resource, kind)
            self.sender.enqueue(item['id'], message, check=lambda current, r=resource, k=kind: self.authorize(current, r, k),
                                urgency=URGENCY.get(kind, 'normal'), ttl=3600 if kind in ('motion', 'plate') else 6 * 3600,
                                topic=hashlib.sha256((kind + (resource or '')).encode()).hexdigest()[:32])

    @staticmethod
    def preview_wanted(item, kind):
        rules = item['rules']
        # Il ritaglio della targa mostra la targa: anteprima solo con l'opzione esplicita del testo.
        return rules['preview'] and (kind == 'motion' or kind == 'plate' and rules['plate_text'])

    def message(self, event, event_id, label, resource, moment, grouped, item):
        kind = event['kind']
        title = TITLES.get(kind, 'Evento')
        if label and kind not in GLOBAL_KINDS:
            title += ' · ' + label
        hour = moment.strftime('%H:%M')
        if kind == 'plate':
            body = ('Targa ' + event.get('plate', '') if item['rules']['plate_text'] else 'Apri LocalCamHub per i dettagli') + ' · ore ' + hour
        elif kind == 'disk_low':
            free, total = event.get('free_bytes', 0), event.get('total_bytes', 0) or 1
            body = 'Liberi %.1f GB su %.0f GB (%d%%) · ore %s' % (free / 1024 ** 3, total / 1024 ** 3, round(100 * free / total), hour)
        elif kind == 'sd_error':
            body = '%d video da riprovare al prossimo orario · ore %s' % (int(event.get('errors', 0)), hour)
        else:
            body = 'Ore ' + hour
        if grouped:
            body += ' · altri %d eventi raggruppati' % grouped
        link = {'k': kind, 'c': resource or '', 't': event.get('ts', ''), 'l': label}
        if kind == 'plate' and isinstance(event.get('event'), str) and re.fullmatch('[a-f0-9]{32}', event['event']):
            link['e'] = event['event']
        fragment = '&'.join(key + '=' + quote(str(value), safe='') for key, value in link.items())
        return {'v': 1, 'id': event_id, 'kind': kind, 'title': title[:120], 'body': body[:200], 'ts': event.get('ts', ''),
                'camera': resource or '', 'tag': (kind if kind in GLOBAL_KINDS else push_rules.EVENT_GROUP[kind] + ':' + (resource or '')),
                'url': '/video.html#lch-push&' + fragment}

    # --- anteprime ----------------------------------------------------------
    async def prepare_preview(self, event, camera_id, lens):
        try:
            if event['kind'] == 'plate':
                raw = await asyncio.to_thread(self.plate_image, event.get('event'), event.get('image'))
            else:
                row = self.rows().get(camera_id)
                if not row:
                    return None
                raw = await asyncio.wait_for(asyncio.to_thread(self.snapshot, row, lens), 10)
            return await asyncio.to_thread(thumbnail, raw) if raw else None
        except Exception as error:
            LOG.info('push_preview_unavailable kind=%s error_class=%s', event['kind'], type(error).__name__)
            return None

    def plate_image(self, event_id, image=''):
        archive = self.app.get('recording_archive')
        plates = self.app.get('plate_recognition')
        if archive is None:
            return None
        if not image and plates is not None and isinstance(event_id, str) and re.fullmatch('[a-f0-9]{32}', event_id):
            with plates.database() as db:
                row = db.execute('SELECT image FROM plate_media WHERE id=?', (event_id,)).fetchone()
            image = row[0] if row else ''
        path = archive.snapshot_path(image) if image else None
        return path.read_bytes() if path else None

    def preview_token(self, event_id, data, item, resource, kind):
        now = self.clock()
        expires = now + self.settings['preview_minutes'] * 60
        self.previews[event_id] = (data, expires)
        self.previews.move_to_end(event_id)
        while len(self.previews) > 64:
            self.previews.popitem(last=False)
        self.tokens = {k: v for k, v in self.tokens.items() if v['expires'] > now and v['event'] in self.previews}
        token = secrets.token_urlsafe(32)
        self.tokens[hashlib.sha256(token.encode()).hexdigest()] = {'event': event_id, 'id': item['id'], 'resource': resource,
                                                                   'kind': kind, 'expires': expires}
        while len(self.tokens) > 2000:
            self.tokens.pop(next(iter(self.tokens)))
        return token

    async def preview(self, request):
        token = request.match_info['token']
        if not TOKEN_RE.fullmatch(token):
            raise web.HTTPNotFound()
        grant = self.tokens.get(hashlib.sha256(token.encode()).hexdigest())
        stored = self.previews.get(grant['event']) if grant else None
        if not grant or not stored or grant['expires'] <= self.clock() or stored[1] <= self.clock():
            raise web.HTTPNotFound()
        item = self.store.get(grant['id'])
        # Revoca dopo l'invio: il link dell'anteprima smette di funzionare subito.
        if not item or not self.preview_wanted(item, grant['kind']) or not self.authorize(item, grant['resource'], grant['kind']):
            raise web.HTTPForbidden(text='Anteprima non piu disponibile.')
        return web.Response(body=stored[0], content_type='image/jpeg', headers={'Referrer-Policy': 'no-referrer'})

    # --- sonde stato telecamere e archivio --------------------------------
    def publish(self, kind, camera='', lens='1', **fields):
        if self.bus is None:
            return
        event = {'type': kind, 'time': datetime.now(timezone.utc).isoformat(timespec='seconds'), **fields}
        if camera:
            event.update(camera=camera, lens=str(lens))
        self.bus.publish(event)

    def wants(self, group):
        return any(item['rules']['events'][group]['enabled'] for item in self.store.all())

    async def probe_cameras(self):
        if not self.wants('camera_status') or not self.available:
            return
        try:
            rows = self.rows()
        except Exception:
            return
        targets = {key: row for key, row in rows.items() if row.get('enabled') and row.get('host')}
        for key in set(self.camera_state) - set(targets):
            self.camera_state.pop(key)
        slots = asyncio.Semaphore(8)

        async def check(key, row):
            async with slots:
                return key, await self.probe(row['host'], int(row.get('port') or 554))
        for key, online in await asyncio.gather(*(check(k, r) for k, r in targets.items())):
            state = self.camera_state.setdefault(key, {'online': None, 'fails': 0})
            if online:
                if state['online'] is False:
                    self.publish('camera_online', key, label=targets[key]['label'])
                state.update(online=True, fails=0)
            else:
                state['fails'] += 1
                # Due sonde fallite di fila: un singolo timeout non e' un guasto.
                if state['fails'] >= 2 and state['online'] is not False:
                    if state['online'] is True:
                        self.publish('camera_offline', key, label=targets[key]['label'])
                    state['online'] = False

    def check_archive(self):
        archive = self.app.get('recording_archive')
        if archive is None:
            return
        state = self.archive_state
        status = dict(archive.state)
        if state['running'] and not status.get('running') and status.get('errors'):
            self.publish('sd_error', errors=int(status['errors']))
        state['running'] = bool(status.get('running'))
        recorder = self.app.get('recording_recorder')
        now = self.clock()
        if recorder is not None:
            current = {name: item.get('state') for name, item in list(recorder.states.items())}
            for name, value in current.items():
                if value == 'retry':
                    since = state['retry_since'].setdefault(name, now)
                    if now - since >= self.settings['recording_error_seconds'] and name not in state['reported']:
                        state['reported'].add(name)
                        key, _, lens = name[len(ip_cameras.PREFIX):].rpartition('-')
                        self.publish('recording_error', key, lens)
                elif value == 'recording':
                    state['retry_since'].pop(name, None)
                    state['reported'].discard(name)
            for name in set(state['retry_since']) - set(current):
                state['retry_since'].pop(name, None)
                state['reported'].discard(name)
        directory = (archive.config or {}).get('directory') if isinstance(getattr(archive, 'config', None), dict) else ''
        if directory:
            try:
                usage = shutil.disk_usage(directory)
            except OSError:
                return
            limit = max(self.settings['disk_low_gb'] * 1024 ** 3, usage.total * self.settings['disk_low_percent'] / 100)
            if usage.free < limit and not state['disk_low']:
                state['disk_low'] = True
                self.publish('disk_low', free_bytes=usage.free, total_bytes=usage.total)
            elif usage.free > limit * 1.1:
                state['disk_low'] = False

    async def monitor(self):
        last_probe = None
        while True:
            try:
                self.check_archive()
                now = time.monotonic()
                if last_probe is None or now - last_probe >= self.settings['probe_seconds']:
                    last_probe = now
                    await self.probe_cameras()
            except Exception as error:
                LOG.warning('push_monitor_failed error_class=%s', type(error).__name__)
            await asyncio.sleep(min(30, self.settings['probe_seconds']))

    # --- rotte --------------------------------------------------------------
    def public(self, item):
        return {'id': item['id'], 'label': item['label'], 'created': item['created'], 'updated': item['updated'],
                'rules': item['rules'], 'service': push_store.endpoint_host(item['endpoint']), 'failures': item['failures']}

    def require_subject(self, request):
        self.access.require(request)
        session = self.access.session(request)
        if not session:
            raise web.HTTPForbidden(text='Collegare questo dispositivo prima di attivare le notifiche.')
        return {'pc_id': session['pc_id'], 'user_id': session['user_id'], 'auth_tag': session.get('auth_tag', ''),
                'desktop': bool(session.get('desktop'))}

    def owned(self, subject, key):
        item = self.store.get(key) if isinstance(key, str) else None
        if not item or (item['pc_id'], item['user_id']) != (subject['pc_id'], subject['user_id']):
            raise web.HTTPNotFound(text='Iscrizione non trovata su questo dispositivo.')
        return item

    def check_cameras(self, request, rules):
        for resource in rules['cameras']:
            if resource != '*' and not self.access.allowed(request, resource):
                raise web.HTTPBadRequest(text='Telecamera non consentita per questo utente.')

    def cameras(self, request):
        result = []
        try:
            rows = self.rows()
        except Exception:
            rows = {}
        for key, row in rows.items():
            resource = 'ip:' + key
            if self.access.allowed(request, resource):
                result.append({'id': resource, 'label': row['label'], 'plates': self.access.allowed(request, resource, 'plates')})
        return result

    async def body(self, request):
        return await self.access.body(request, 32 * 1024)

    async def state(self, request):
        body = await self.body(request)
        subject = self.require_subject(request)
        endpoint = body.get('endpoint')
        current = None
        if isinstance(endpoint, str) and len(endpoint) <= 1024:
            item = self.store.get(push_store.endpoint_id(endpoint))
            if item and (item['pc_id'], item['user_id']) == (subject['pc_id'], subject['user_id']):
                current = self.public(item)
        own = [self.public(i) for i in self.store.all() if (i['pc_id'], i['user_id']) == (subject['pc_id'], subject['user_id'])]
        return web.json_response({'available': self.available, 'problem': self.problem, 'public_key': self.keys.public_b64 if self.keys else '',
                                  'current': current, 'subscriptions': own, 'cameras': self.cameras(request),
                                  'manager': self.access.can_manage(request), 'defaults': push_rules.default_rules(),
                                  'server_time': self.local_now().strftime('%H:%M')})

    async def subscribe(self, request):
        body = await self.body(request)
        subject = self.require_subject(request)
        if not self.available:
            raise web.HTTPServiceUnavailable(text=self.problem or 'Notifiche push disattivate sul server.')
        if body.get('consent') is not True:
            raise web.HTTPBadRequest(text='Serve il consenso esplicito per ricevere notifiche.')
        try:
            rules = push_rules.normalize(body.get('rules'))
            self.check_cameras(request, rules)
            item, token = await asyncio.to_thread(self.store.upsert, body.get('subscription'), subject, rules, body.get('label'))
        except (push_rules.RuleError, push_store.StoreError) as error:
            raise web.HTTPBadRequest(text=str(error)) from None
        except OSError:
            raise web.HTTPServiceUnavailable(text='Impossibile salvare l iscrizione sul server.') from None
        self.debouncer.forget(item['id'])
        LOG.info('push_subscribed subscription=%s service=%s', item['id'], push_store.endpoint_host(item['endpoint']))
        return web.json_response({'item': self.public(item), 'renew_token': token})

    async def rules(self, request):
        body = await self.body(request)
        subject = self.require_subject(request)
        item = self.owned(subject, body.get('id'))
        try:
            rules = push_rules.normalize(body.get('rules'))
            self.check_cameras(request, rules)
            changes = {'rules': rules}
            if 'label' in body:
                changes['label'] = body['label']
            item = await asyncio.to_thread(self.store.update, item['id'], **changes)
        except (push_rules.RuleError, push_store.StoreError) as error:
            raise web.HTTPBadRequest(text=str(error)) from None
        except OSError:
            raise web.HTTPServiceUnavailable(text='Impossibile salvare le regole.') from None
        if item is None:
            raise web.HTTPNotFound(text='Iscrizione non trovata.')
        self.debouncer.forget(item['id'])
        return web.json_response({'item': self.public(item)})

    async def unsubscribe_route(self, request):
        body = await self.body(request)
        subject = self.require_subject(request)
        item = self.owned(subject, body.get('id'))
        try:
            await asyncio.to_thread(self.store.remove, item['id'])
        except (OSError, push_store.StoreError):
            raise web.HTTPServiceUnavailable(text='Impossibile rimuovere l iscrizione.') from None
        self.debouncer.forget(item['id'])
        return web.json_response({'removed': True})

    async def test(self, request):
        body = await self.body(request)
        subject = self.require_subject(request)
        item = self.owned(subject, body.get('id'))
        if not self.available:
            raise web.HTTPServiceUnavailable(text=self.problem or 'Notifiche push disattivate sul server.')
        moment = self.local_now()
        self.sender.enqueue(item['id'], {'v': 1, 'id': uuid.uuid4().hex[:16], 'kind': 'test', 'title': TITLES['test'],
                                         'body': 'LocalCamHub raggiunge questo telefono · ore ' + moment.strftime('%H:%M'),
                                         'ts': moment.astimezone(timezone.utc).isoformat(timespec='seconds'), 'camera': '',
                                         'tag': 'test', 'url': '/video.html#lch-push&k=test'}, ttl=600)
        return web.json_response({'queued': True})

    async def renew(self, request):
        """Chiamata dal service worker: nessuna sessione, solo il token dell'iscrizione."""
        body = await self.body(request)
        try:
            item, token = await asyncio.to_thread(self.store.renew, body.get('old_endpoint'), body.get('renew_token'), body.get('subscription'))
        except push_store.StoreError as error:
            raise web.HTTPForbidden(text=str(error)) from None
        except OSError:
            raise web.HTTPServiceUnavailable(text='Rinnovo non salvato.') from None
        if not self.subject_valid(item):
            await asyncio.to_thread(self.store.remove, item['id'])
            raise web.HTTPForbidden(text='Accesso revocato: iscrizione rimossa.')
        return web.json_response({'renew_token': token, 'id': item['id']})

    async def admin(self, request):
        if not self.access.can_manage(request):
            raise web.HTTPForbidden(text='Accedi come amministratore per gestire le notifiche.')
        if request.method == 'POST':
            body = await self.body(request)
            if body.get('action') != 'delete' or not isinstance(body.get('id'), str):
                raise web.HTTPBadRequest(text='Operazione non valida.')
            try:
                await asyncio.to_thread(self.store.remove, body['id'])
            except (OSError, push_store.StoreError):
                raise web.HTTPServiceUnavailable(text='Impossibile rimuovere l iscrizione.') from None
            self.debouncer.forget(body['id'])
        registry = self.access.registry
        items = []
        with registry.lock:
            for item in self.store.all():
                device = registry.data['devices'].get(item['pc_id'])
                user = registry.data['users'].get(item['user_id'])
                items.append({**self.public(item), 'pc': device['name'] if device else '(PC rimosso)',
                              'user': user['login'] if user else '', 'active': self.subject_valid(item)})
        return web.json_response({'available': self.available, 'problem': self.problem, 'items': items,
                                  'channels': self.channels.public(), 'stats': dict(self.sender.stats)})

    def install(self):
        router = self.app.router
        router.add_post('/api/push/state', self.state)
        router.add_post('/api/push/subscribe', self.subscribe)
        router.add_post('/api/push/rules', self.rules)
        router.add_post('/api/push/unsubscribe', self.unsubscribe_route)
        router.add_post('/api/push/test', self.test)
        router.add_post('/api/push/renew', self.renew)
        router.add_get('/api/push/admin', self.admin)
        router.add_post('/api/push/admin', self.admin)
        router.add_get('/api/push/preview/{token}', self.preview)

        async def context(app):
            # Bus dell'API v1 se installato; altrimenti un ripiego con la stessa interfaccia.
            self.bus = app.get('event_bus')
            if self.bus is None:
                self.bus = app['event_bus'] = LocalBus(asyncio.get_running_loop())
            self.bus.listeners.append(self.listener)
            await self.sender.start()
            await self.channels.start()
            self.tasks = [asyncio.create_task(self.monitor())]
            try:
                yield
            finally:
                if self.listener in self.bus.listeners:
                    self.bus.listeners.remove(self.listener)
                for task in [*self.tasks, *self.pending]:
                    task.cancel()
                await asyncio.gather(*self.tasks, *self.pending, return_exceptions=True)
                await self.sender.close()
                await self.channels.close()
        self.app.cleanup_ctx.append(context)
        return self


def install(app, base, access, protect, rows, **options):
    service = Service(app, base, access, protect, rows, **options).install()
    app['push_notifications'] = service
    return service
