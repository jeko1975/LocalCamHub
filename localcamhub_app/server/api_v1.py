# Copyright (C) 2026 LocalCamHub contributors; SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""API di integrazione v1 (/api/v1/...).

Autenticazione separata dalle rotte esistenti: solo token bearer creati
dall'amministratore (api_tokens.Store). Cookie, sessioni PC e regole Origin
delle rotte esistenti restano invariati. Ogni richiesta controlla lo scope del
token e il permesso per telecamera dell'utente a cui il token e' legato.

Errori sempre JSON: {"error": {"status", "code", "message"}}. Il log di audit
registra token, indirizzo, rotta e stato: mai segreti, query string o testo targa.
"""
from __future__ import annotations

import asyncio
from collections import deque
from datetime import datetime, timedelta, timezone
import functools
import hashlib
import hmac
import ipaddress
import json
import logging
import math
import os
from pathlib import Path
import re
import secrets
import shutil
import socket
import ssl
import threading
import time
from urllib.parse import urlsplit
import uuid

import aiohttp
from aiohttp import web
from aiohttp.abc import AbstractResolver

from localcamhub_app.server import api_tokens
from localcamhub_app.cameras import ip_cameras

LOG = logging.getLogger('localcamhub.api')
API_VERSION = '1'
CAMERA_RE = re.compile(r'^[a-z0-9_-]{1,48}$')
FILE_RE = re.compile(r'^[a-f0-9]{64}$')
PLATE_ID_RE = re.compile(r'^[A-Za-z0-9_-]{1,128}$')
EVENT_TYPES = ('motion', 'plate')
PTZ_DIRECTIONS = ('up', 'down', 'left', 'right', 'up_left', 'up_right', 'down_left', 'down_right', 'zoom_in', 'zoom_out')
SECRET_KEY_RE = re.compile(r'(?i)pass|secret|psk|credential|token|cookie')
STREAM_HEADERS = {'Cache-Control': 'no-store', 'X-Content-Type-Options': 'nosniff'}


# -- errori --------------------------------------------------------------------------
class ApiError(Exception):
    def __init__(self, status, code, message, headers=None):
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message
        self.headers = headers or {}

    def response(self):
        return error_response(self.status, self.code, self.message, self.headers)


def error_response(status, code, message, headers=None):
    return web.json_response({'error': {'status': status, 'code': code, 'message': message}},
                             status=status, headers=headers)


def utc(value: datetime) -> str:
    return value.astimezone(timezone.utc).isoformat(timespec='seconds')


def parse_time(value, name):
    try:
        if not isinstance(value, str) or len(value) > 40:
            raise ValueError()
        result = datetime.fromisoformat(value.replace('Z', '+00:00'))
        if result.tzinfo is None:
            raise ValueError()
        return result
    except ValueError:
        raise ApiError(400, 'invalid_request', 'Parametro %s non valido: data ISO 8601 con fuso orario.' % name) from None


def window(source, default, maximum, now):
    """Intervallo [start, end) da query o corpo JSON; default verso il passato."""
    end = parse_time(source['end'], 'end') if source.get('end') else now
    start = parse_time(source['start'], 'start') if source.get('start') else end - default
    if not timedelta(0) < end - start <= maximum:
        raise ApiError(400, 'invalid_request', 'Intervallo non valido: massimo %d giorni, inizio prima della fine.' % maximum.days)
    return start, end


def integer(value, name, low, high, default):
    if value is None or value == '':
        return default
    try:
        result = int(value) if isinstance(value, str) and re.fullmatch(r'\d{1,6}', value) else value
        if type(result) is not int or not low <= result <= high:
            raise ValueError()
        return result
    except ValueError:
        raise ApiError(400, 'invalid_request', 'Parametro %s non valido: intero da %d a %d.' % (name, low, high)) from None


def scrub(value):
    """Rimuove chiavi che potrebbero contenere credenziali dalle risposte delle telecamere."""
    if isinstance(value, dict):
        return {k: scrub(v) for k, v in value.items() if not str(k).startswith('_') and not SECRET_KEY_RE.search(str(k))}
    if isinstance(value, list):
        return [scrub(v) for v in value]
    return value


# -- limiti di frequenza ---------------------------------------------------------------
class RateLimiter:
    """Secchio di gettoni per token e categoria; limita anche i fallimenti per indirizzo."""
    LIMITS = {'default': (120, 60.0), 'snapshot': (20, 60.0), 'download': (20, 60.0), 'search': (30, 60.0),
              'ptz': (60, 60.0), 'stream': (10, 60.0), 'settings': (6, 60.0), 'live': (120, 60.0)}
    FAILURES = (10, 300.0)

    def __init__(self, clock=time.monotonic, limits=None):
        self.clock = clock
        self.limits = dict(self.LIMITS, **(limits or {}))
        self.buckets = {}
        self.failures = {}

    def take(self, key, bucket='default'):
        capacity, period = self.limits[bucket]
        rate = capacity / period
        now = self.clock()
        if len(self.buckets) > 20000:
            self.buckets = {k: v for k, v in self.buckets.items() if now - v[1] < period}
        tokens, last = self.buckets.get((key, bucket), (float(capacity), now))
        tokens = min(float(capacity), tokens + (now - last) * rate)
        if tokens < 1:
            retry = max(1, math.ceil((1 - tokens) / rate))
            self.buckets[(key, bucket)] = (tokens, now)
            raise ApiError(429, 'rate_limited', 'Troppe richieste: riprovare tra %d secondi.' % retry, {'Retry-After': str(retry)})
        self.buckets[(key, bucket)] = (tokens - 1, now)

    def blocked(self, address):
        limit, period = self.FAILURES
        start, count = self.failures.get(address, (0.0, 0))
        if self.clock() - start >= period:
            return 0
        return math.ceil(period - (self.clock() - start)) if count >= limit else 0

    def failed(self, address):
        limit, period = self.FAILURES
        now = self.clock()
        if len(self.failures) > 5000:
            self.failures = {k: v for k, v in self.failures.items() if now - v[0] < period}
        start, count = self.failures.get(address, (now, 0))
        if now - start >= period:
            start, count = now, 0
        self.failures[address] = (start, count + 1)


# -- audit -------------------------------------------------------------------------------
class Audit:
    """Righe JSON in un file protetto con rotazione. Solo campi scelti: niente segreti."""
    FIELDS = ('kind', 'token', 'ip', 'method', 'route', 'camera', 'status', 'ms', 'action', 'webhook', 'event', 'attempt', 'code')

    def __init__(self, path, protect, max_bytes=5 * 1024 * 1024, backups=3):
        self.path = Path(path)
        self.protect = protect
        self.max_bytes = max_bytes
        self.backups = backups
        self.lock = threading.Lock()

    def write(self, **fields):
        record = {'time': datetime.now(timezone.utc).isoformat(timespec='seconds')}
        record.update({k: v for k, v in fields.items() if k in self.FIELDS and v not in (None, '')})
        line = json.dumps(record, ensure_ascii=True, sort_keys=True) + '\n'
        try:
            with self.lock:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                if self.path.exists() and self.path.stat().st_size + len(line) > self.max_bytes:
                    for index in range(self.backups - 1, 0, -1):
                        older = self.path.with_name(self.path.name + '.' + str(index))
                        if older.exists():
                            os.replace(older, self.path.with_name(self.path.name + '.' + str(index + 1)))
                    os.replace(self.path, self.path.with_name(self.path.name + '.1'))
                if not self.path.exists():
                    self.path.touch(exist_ok=False)
                    self.protect(self.path)
                with self.path.open('a', encoding='utf-8', newline='\n') as out:
                    out.write(line)
        except OSError as error:
            LOG.warning('api_audit_write_failed error_class=%s', type(error).__name__)


# -- eventi in tempo reale ---------------------------------------------------------------
class EventBus:
    """Ultimi eventi in memoria, abbonati SSE e ascoltatori (webhook)."""

    def __init__(self, maxlen=1000):
        self.items = deque(maxlen=maxlen)
        self.boot = secrets.token_hex(4)
        self.seq = 0
        self.subscribers = {}
        self.listeners = []
        self.loop = None
        self.closed = False

    def publish(self, event):
        if self.closed:
            return
        self.seq += 1
        event = dict(event, id=self.boot + '-' + str(self.seq))
        self.items.append(event)
        for queue, owner in list(self.subscribers.items()):
            try:
                queue.put_nowait(event)
            except asyncio.QueueFull:
                # Abbonato troppo lento: si chiude, il client riprende con Last-Event-ID.
                self.subscribers.pop(queue, None)
                self.wake(queue)
        for listener in list(self.listeners):
            try:
                listener(event)
            except Exception as error:
                LOG.warning('api_event_listener_failed error_class=%s', type(error).__name__)
        return event

    def publish_threadsafe(self, event):
        loop = self.loop
        if loop is None or loop.is_closed():
            return
        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            running = None
        if running is loop:
            self.publish(event)
        else:
            loop.call_soon_threadsafe(self.publish, event)

    @staticmethod
    def wake(queue):
        try:
            queue.put_nowait(None)
        except asyncio.QueueFull:
            try:
                queue.get_nowait()
                queue.put_nowait(None)
            except (asyncio.QueueEmpty, asyncio.QueueFull):
                pass

    def subscribe(self, owner, size=200):
        queue = asyncio.Queue(maxsize=size)
        self.subscribers[queue] = owner
        return queue

    def unsubscribe(self, queue):
        self.subscribers.pop(queue, None)

    def count(self, owner=None):
        return sum(1 for o in self.subscribers.values() if owner is None or o == owner)

    def after(self, last_id):
        """Eventi successivi a Last-Event-ID se appartiene a questo avvio e e' ancora in memoria."""
        if not isinstance(last_id, str) or not re.fullmatch(r'[a-f0-9]{8}-\d{1,12}', last_id):
            return []
        boot, number = last_id.split('-')
        if boot != self.boot:
            return []
        number = int(number)
        return [e for e in self.items if int(e['id'].split('-')[1]) > number]

    def close(self):
        self.closed = True
        for queue in list(self.subscribers):
            self.wake(queue)
        self.subscribers.clear()


def camera_of(name):
    """cam-ip-<camera>-<obiettivo> -> (camera, obiettivo)."""
    if not isinstance(name, str) or not name.startswith(ip_cameras.PREFIX):
        return None, None
    camera, _, lens = name[len(ip_cameras.PREFIX):].rpartition('-')
    return (camera, lens) if CAMERA_RE.fullmatch(camera or '') and lens.isdigit() else (None, None)


def media_sections(sdp):
    """Sezioni m= con tipo, porta e direzione (quella di sessione se manca)."""
    session, sections, current = None, [], None
    for line in sdp.replace('\r\n', '\n').split('\n'):
        line = line.strip()
        if line.startswith('m='):
            parts = line[2:].split()
            current = {'kind': parts[0] if parts else '', 'port': parts[1] if len(parts) > 1 else '', 'direction': None}
            sections.append(current)
        elif line in ('a=sendrecv', 'a=sendonly', 'a=recvonly', 'a=inactive'):
            if current is None:
                session = line[2:]
            else:
                current['direction'] = line[2:]
    for section in sections:
        section['direction'] = section['direction'] or session or 'sendrecv'
    return sections


def check_offer(sdp):
    """Offerta WHEP: il client riceve soltanto. Audio ammesso solo recvonly/inattivo."""
    sections = media_sections(sdp)
    for s in sections:
        if s['kind'] not in ('video', 'audio', 'application'):
            raise ApiError(400, 'invalid_request', 'Offerta SDP con sezioni non supportate.')
        if s['kind'] in ('video', 'audio') and s['port'] != '0' and s['direction'] not in ('recvonly', 'inactive'):
            raise ApiError(403, 'forbidden', 'La diretta v1 e\' solo in ricezione: il client non puo\' inviare audio o video.')
    if not any(s['kind'] == 'video' and s['direction'] == 'recvonly' and s['port'] != '0' for s in sections):
        raise ApiError(400, 'invalid_request', 'Offerta SDP non valida: serve una sezione video in sola ricezione.')


def answer_sends_audio(sdp):
    return any(s['kind'] == 'audio' and s['port'] != '0' and s['direction'] in ('sendonly', 'sendrecv') for s in media_sections(sdp))


def visible(event, principal):
    if not principal.has('events:read'):
        return False
    if event['type'] == 'plate':
        return principal.has('plates:read') and principal.permits(event['camera'], 'plates')
    return principal.permits(event['camera'], 'view')


# -- webhook -----------------------------------------------------------------------------
class SafeResolver(AbstractResolver):
    """Risolve i nomi dei webhook e scarta loopback, link-local, multicast e il server."""

    def __init__(self, server_ip='', inner=None):
        self.server_ip = server_ip
        self.inner = inner or aiohttp.ThreadedResolver()

    async def resolve(self, host, port=0, family=socket.AF_INET):
        infos = await self.inner.resolve(host, port, family)
        if not infos or any(api_tokens.blocked_address(i['host'], self.server_ip) for i in infos):
            raise OSError('Destinazione webhook non consentita.')
        return infos

    async def close(self):
        await self.inner.close()


def sign(secret, timestamp, body: bytes) -> str:
    return 'v1=' + hmac.new(secret.encode('utf-8'), str(timestamp).encode('ascii') + b'.' + body, hashlib.sha256).hexdigest()


class Webhooks:
    """Consegne firmate HMAC-SHA256, coda limitata per webhook, tentativi con attesa crescente."""
    RETRIES = (1, 5, 25)

    def __init__(self, store, registry, audit, server_ip='', session_factory=None, sleep=asyncio.sleep, clock=time.time):
        self.store = store
        self.registry = registry
        self.audit = audit
        self.server_ip = server_ip
        self.session_factory = session_factory or self.default_session
        self.sleep = sleep
        self.clock = clock
        self.queues = {}
        self.workers = {}
        self.session = None
        self.stats = {}
        self.closed = False

    def default_session(self):
        connector = aiohttp.TCPConnector(resolver=SafeResolver(self.server_ip), ssl=ssl.create_default_context(), limit=8)
        return aiohttp.ClientSession(connector=connector, trust_env=False, timeout=aiohttp.ClientTimeout(total=10))

    def enqueue(self, event):
        if self.closed:
            return
        for hook in self.store.webhooks():
            if not hook['enabled'] or event['type'] not in hook['events']:
                continue
            token = self.store.current(hook['token_id'], self.registry)
            if not token or not visible(event, api_tokens.Principal(token, self.registry)):
                continue
            queue = self.queues.setdefault(hook['id'], asyncio.Queue(maxsize=200))
            try:
                queue.put_nowait(event)
            except asyncio.QueueFull:
                self.count(hook['id'], 'dropped')
                continue
            worker = self.workers.get(hook['id'])
            if worker is None or worker.done():
                self.workers[hook['id']] = asyncio.get_running_loop().create_task(self.run(hook['id']))

    def count(self, ident, key):
        stats = self.stats.setdefault(ident, {'delivered': 0, 'failed': 0, 'dropped': 0, 'last_status': None})
        stats[key] += 1

    async def run(self, ident):
        queue = self.queues[ident]
        while not self.closed:
            try:
                event = await asyncio.wait_for(queue.get(), 60)
            except asyncio.TimeoutError:
                if queue.empty():
                    return
                continue
            await self.deliver(ident, event)

    async def deliver(self, ident, event):
        for attempt in range(len(self.RETRIES) + 1):
            hook = next((h for h in self.store.webhooks() if h['id'] == ident), None)
            token = self.store.current(hook['token_id'], self.registry) if hook else None
            # Revoca, disattivazione o permessi cambiati fermano anche i tentativi in coda.
            if not hook or not hook['enabled'] or not token or not visible(event, api_tokens.Principal(token, self.registry)):
                return False
            body = json.dumps({'id': uuid.uuid4().hex, 'webhook': ident, 'type': event['type'],
                               'created': datetime.now(timezone.utc).isoformat(timespec='seconds'), 'event': event},
                              ensure_ascii=True, separators=(',', ':')).encode('utf-8')
            timestamp = int(self.clock())
            headers = {'Content-Type': 'application/json', 'User-Agent': 'LocalCamHub-Webhook/1',
                       'X-LocalCamHub-Event': event['type'], 'X-LocalCamHub-Delivery': json.loads(body)['id'],
                       'X-LocalCamHub-Timestamp': str(timestamp), 'X-LocalCamHub-Signature': sign(hook['secret'], timestamp, body)}
            status = 0
            try:
                if self.session is None or self.session.closed:
                    self.session = self.session_factory()
                async with self.session.post(hook['url'], data=body, headers=headers, allow_redirects=False) as response:
                    status = response.status
                    await response.read()
            except (aiohttp.ClientError, asyncio.TimeoutError, OSError, ValueError):
                status = 0
            self.stats.setdefault(ident, {'delivered': 0, 'failed': 0, 'dropped': 0, 'last_status': None})['last_status'] = status
            self.audit.write(kind='webhook', webhook=ident, token=hook['token_id'], event=event['type'], status=status, attempt=attempt + 1,
                             camera=event.get('camera'))
            if 200 <= status < 300:
                self.count(ident, 'delivered')
                return True
            if attempt < len(self.RETRIES) and not self.closed and (status == 0 or status == 429 or status >= 500):
                await self.sleep(self.RETRIES[attempt])
                continue
            self.count(ident, 'failed')
            return False

    async def close(self):
        self.closed = True
        for task in self.workers.values():
            task.cancel()
        await asyncio.gather(*self.workers.values(), return_exceptions=True)
        if self.session is not None and not self.session.closed:
            await self.session.close()


# -- OpenAPI -----------------------------------------------------------------------------
ROUTES = []


def describe(method, path, summary, scope=None, params=(), body=None, produces='application/json', tag='integrazione'):
    ROUTES.append({'method': method, 'path': path, 'summary': summary, 'scope': scope, 'params': params,
                   'body': body, 'produces': produces, 'tag': tag})


P_CAMERA = ('camera', 'path', 'string', 'Identificativo della telecamera IP.')
P_LENS = ('lens', 'query', 'integer', 'Obiettivo da 1 a 4 (predefinito 1).')
P_START = ('start', 'query', 'string', 'Inizio ISO 8601 con fuso orario.')
P_END = ('end', 'query', 'string', 'Fine ISO 8601 con fuso orario (predefinita: adesso).')
P_LIMIT = ('limit', 'query', 'integer', 'Numero massimo di elementi.')

describe('GET', '/api/v1/token', 'Informazioni sul token in uso: utente, scope, scadenza.')
describe('GET', '/api/v1/status', 'Stato del gateway e numero di telecamere pronte.', 'cameras:read')
describe('GET', '/api/v1/cameras', 'Telecamere IP visibili al token, con canali e permessi.', 'cameras:read')
describe('GET', '/api/v1/cameras/{camera}', 'Dettaglio e stato di una telecamera.', 'cameras:read', (P_CAMERA,))
describe('GET', '/api/v1/cameras/{camera}/snapshot', 'Immagine JPEG istantanea dalla telecamera.', 'snapshot', (P_CAMERA, P_LENS), produces='image/jpeg')
describe('POST', '/api/v1/cameras/{camera}/webrtc', 'Diretta WebRTC (WHEP): offerta SDP in sola ricezione, risposta 201 con SDP completa e Location. Solo video: audio ammesso solo recvonly o inattivo e mai inviato.',
         'live:view', (P_CAMERA, P_LENS), body={'(corpo)': 'offerta SDP, Content-Type application/sdp'}, produces='application/sdp')
describe('PATCH', '/api/v1/webrtc/{session}', 'Trickle ICE facoltativo per una diretta aperta (application/trickle-ice-sdpfrag).', 'live:view',
         (('session', 'path', 'string', 'Ultima parte della Location restituita.'),), body={'(corpo)': 'frammento ICE'}, produces='application/trickle-ice-sdpfrag')
describe('DELETE', '/api/v1/webrtc/{session}', 'Chiude una diretta aperta con lo stesso token.', 'live:view',
         (('session', 'path', 'string', 'Ultima parte della Location restituita.'),))
describe('GET', '/api/v1/events','Eventi recenti di movimento e targhe (le targhe richiedono anche plates:read).', 'events:read',
         (('types', 'query', 'string', 'Elenco separato da virgole: motion,plate.'), ('camera', 'query', 'string', 'Filtra una telecamera.'),
          ('since', 'query', 'string', 'Inizio ISO 8601 (predefinito: 24 ore fa).'), ('until', 'query', 'string', 'Fine ISO 8601.'), P_LIMIT))
describe('GET', '/api/v1/events/stream', 'Flusso Server-Sent Events degli eventi in tempo reale. Riprende con Last-Event-ID.', 'events:read',
         (('types', 'query', 'string', 'motion,plate'), ('camera', 'query', 'string', 'Filtra una telecamera.')), produces='text/event-stream')
describe('POST', '/api/v1/plates/search', 'Ricerca di una targa (anche parziale) nello storico.', 'plates:read',
         body={'query': 'string, 1-12 lettere o cifre', 'start': 'ISO 8601 (predefinito 7 giorni fa)', 'end': 'ISO 8601', 'camera': 'string', 'limit': 'integer 1-200'})
describe('GET', '/api/v1/plates/{event}/image', 'Fotografia JPEG di una lettura targa.', 'plates:read',
         (('event', 'path', 'string', 'Identificativo della lettura.'),), produces='image/jpeg')
describe('GET', '/api/v1/cameras/{camera}/recordings', 'Registrazioni archiviate sul server in un intervallo (massimo 7 giorni).', 'recordings:read',
         (P_CAMERA, P_START, P_END, P_LIMIT))
describe('GET', '/api/v1/recordings/{recording}', 'Scarica una registrazione archiviata.', 'recordings:read',
         (('recording', 'path', 'string', 'Identificativo dalla lista registrazioni.'),), produces='video/mp4')
describe('GET', '/api/v1/diagnostics', 'Stato di archivio, registrazione, targhe e API.', 'diagnostics:read')
describe('GET', '/api/v1/cameras/{camera}/settings', 'Impostazioni interne della telecamera in sola lettura.', 'settings:read', (P_CAMERA, P_LENS))
describe('GET', '/api/v1/cameras/{camera}/ptz', 'Capacita PTZ e preset di un obiettivo.', 'ptz', (P_CAMERA, P_LENS))
describe('POST', '/api/v1/cameras/{camera}/ptz', 'Muove la telecamera: move, stop, preset, home. Azione fisica.', 'ptz', (P_CAMERA,),
         body={'action': 'move|stop|preset|home', 'lens': 'integer 1-4', 'direction': '|'.join(PTZ_DIRECTIONS),
               'speed': 'number 0.1-1', 'duration': 'number 0.1-0.5', 'preset': 'string'})


def openapi(server=''):
    paths = {}
    error = {'$ref': '#/components/schemas/Error'}
    for route in ROUTES:
        operation = {'summary': route['summary'], 'tags': [route['tag']],
                     'responses': {'200': {'description': 'OK', 'content': {route['produces']: {}}},
                                   '400': {'description': 'Richiesta non valida', 'content': {'application/json': {'schema': error}}},
                                   '401': {'description': 'Token assente, scaduto o revocato', 'content': {'application/json': {'schema': error}}},
                                   '403': {'description': 'Scope o permesso per telecamera mancante', 'content': {'application/json': {'schema': error}}},
                                   '404': {'description': 'Non trovato', 'content': {'application/json': {'schema': error}}},
                                   '429': {'description': 'Troppe richieste (Retry-After)', 'content': {'application/json': {'schema': error}}}},
                     'security': [{'bearer': []}]}
        if route['scope']:
            operation['x-required-scope'] = route['scope']
            operation['description'] = 'Richiede lo scope `%s`.' % route['scope']
        if route['params']:
            operation['parameters'] = [{'name': n, 'in': where, 'required': where == 'path', 'schema': {'type': kind}, 'description': d}
                                       for n, where, kind, d in route['params']]
        if route['body'] and '(corpo)' in route['body']:
            raw = 'application/sdp' if route['method'] == 'POST' else 'application/trickle-ice-sdpfrag'
            operation['requestBody'] = {'required': True, 'description': route['body']['(corpo)'], 'content': {raw: {'schema': {'type': 'string'}}}}
        elif route['body']:
            operation['requestBody'] = {'required': True, 'content': {'application/json': {'schema': {
                'type': 'object', 'properties': {k: {'description': v} for k, v in route['body'].items()}}}}}
        if route['method'] == 'POST' and route['produces'] == 'application/sdp':
            operation['responses']['201'] = operation['responses'].pop('200')
            operation['responses']['201']['description'] = 'Diretta creata: Location /api/v1/webrtc/{session}'
        if route['method'] == 'DELETE':
            operation['responses']['204'] = {'description': 'Chiusa'}
            operation['responses'].pop('200')
        paths.setdefault(route['path'], {})[route['method'].lower()] = operation
    spec = {'openapi': '3.1.0',
            'info': {'title': 'LocalCamHub API di integrazione', 'version': API_VERSION,
                     'description': 'Token bearer creati in Utenti e PC > Integrazioni. Ogni token ha scope espliciti ed eredita i permessi per telecamera dell utente scelto. Nessuna rotta v1 modifica impostazioni o cancella dati.'},
            'paths': paths,
            'components': {'securitySchemes': {'bearer': {'type': 'http', 'scheme': 'bearer'}},
                           'schemas': {'Error': {'type': 'object', 'required': ['error'], 'properties': {'error': {
                               'type': 'object', 'required': ['status', 'code', 'message'],
                               'properties': {'status': {'type': 'integer'}, 'code': {'type': 'string'}, 'message': {'type': 'string'}}}}}}},
            'x-scopes': {k: v['label'] for k, v in api_tokens.SCOPES.items()},
            'x-webhooks': {'signature': 'X-LocalCamHub-Signature: v1=HMAC-SHA256(segreto, timestamp + "." + corpo)',
                           'headers': ['X-LocalCamHub-Event', 'X-LocalCamHub-Delivery', 'X-LocalCamHub-Timestamp', 'X-LocalCamHub-Signature']}}
    if server:
        spec['servers'] = [{'url': server}]
    return spec


# -- servizio ----------------------------------------------------------------------------
class Api:
    def __init__(self, app, base, config, rows, access, protect, *, snapshot=None, control=None, clock=time.time, limiter=None):
        self.app = app
        self.base = Path(base)
        self.config = config
        self.rows = rows
        self.access = access
        self.registry = access.registry
        self.clock = clock
        self.store = api_tokens.Store(self.base / 'api_integrations.json', protect, clock=clock, server_ip=config.get('ip', ''))
        self.audit = Audit(self.base / 'log' / 'api_audit.log', protect)
        self.limiter = limiter or RateLimiter()
        self.bus = EventBus()
        self.webhooks = Webhooks(self.store, self.registry, self.audit, config.get('ip', ''))
        self.bus.listeners.append(self.webhooks.enqueue)
        self.snapshot_fn = snapshot
        self.control_fn = control
        self.camera_slots = asyncio.Semaphore(2)
        self.camera_locks = {}
        self.downloads = {}
        self.stop = threading.Event()
        self.plate_cursor = None
        # Sessioni WebRTC v1: identificativo opaco -> risorsa del motore, legata al token.
        self.live = {}
        # Identificativo stabile del server per le integrazioni: deriva dal certificato
        # pubblico (cambia solo con la rotazione del certificato), mai da dati privati.
        certificate = self.base / 'server.crt'
        try:
            seed = certificate.read_bytes() if certificate.is_file() else str(self.base.resolve()).encode('utf-8')
        except OSError:
            seed = str(self.base).encode('utf-8')
        self.server_id = hashlib.sha256(b'localcamhub-server:' + seed).hexdigest()[:32]
        app['api_v1'] = self
        # Bus condiviso: altri moduli (es. notifiche) si iscrivono con bus.listeners.append(fn).
        app['event_bus'] = self.bus

    # -- dipendenze opzionali, sostituibili nei test -----------------------------------------
    def snapshot(self, row, lens):
        if self.snapshot_fn is None:
            from localcamhub_app.cameras import camera_snapshot
            self.snapshot_fn = camera_snapshot.capture
        return self.snapshot_fn(row, lens)

    def control(self, row, request, retry=False):
        if self.control_fn is None:
            from localcamhub_app.cameras import sd_recordings
            worker = sd_recordings.retry_worker if retry else sd_recordings._worker
            return worker('control', row, stop=self.stop, request=request)
        return self.control_fn(row, request, retry)

    @property
    def archive(self):
        return self.app.get('recording_archive')

    @property
    def plates(self):
        return self.app.get('plate_recognition')

    # -- autenticazione ----------------------------------------------------------------------
    def authenticate(self, request):
        address = request.remote or ''
        retry = self.limiter.blocked(address)
        if retry:
            raise ApiError(429, 'rate_limited', 'Troppi tentativi con token non validi: riprovare piu tardi.', {'Retry-After': str(retry)})
        header = request.headers.get('Authorization', '')
        scheme, _, value = header.partition(' ')
        token = self.store.authenticate(value.strip(), self.registry) if scheme.lower() == 'bearer' else None
        if token is None:
            self.limiter.failed(address)
            raise ApiError(401, 'unauthorized', 'Token di integrazione assente, non valido, scaduto o revocato.',
                           {'WWW-Authenticate': 'Bearer realm="localcamhub"'})
        return api_tokens.Principal(token, self.registry)

    def endpoint(self, scope=None, bucket='default', public=False):
        def wrap(handler):
            @functools.wraps(handler)
            async def run(request):
                started = time.monotonic()
                principal = None
                try:
                    origin = request.headers.get('Origin')
                    if origin is not None and origin != 'https://' + request.host:
                        raise ApiError(403, 'forbidden', 'Origine non autorizzata: l\'API v1 non e\' per pagine di altri siti.')
                    if 'token' in request.query or 'access_token' in request.query:
                        raise ApiError(400, 'invalid_request', 'Il token va solo nell\'intestazione Authorization, mai nell\'indirizzo.')
                    if not public:
                        principal = self.authenticate(request)
                        if scope and not principal.has(scope):
                            raise ApiError(403, 'insufficient_scope', 'Il token non ha lo scope %s.' % scope,
                                           {'WWW-Authenticate': 'Bearer error="insufficient_scope", scope="%s"' % scope})
                        self.limiter.take(principal.id, bucket)
                    response = await handler(request, principal) if not public else await handler(request)
                except ApiError as error:
                    response = error.response()
                except web.HTTPException as error:
                    response = error_response(error.status, 'http_error', error.text or error.reason)
                except (aiohttp.ClientError, asyncio.TimeoutError):
                    response = error_response(503, 'unavailable', 'Servizio interno non disponibile: riprovare.')
                except Exception as error:
                    LOG.warning('api_internal_error route=%s error_class=%s', request.match_info.route.resource.canonical if request.match_info.route.resource else '', type(error).__name__)
                    response = error_response(500, 'internal_error', 'Errore interno del gateway.')
                resource = request.match_info.route.resource
                self.audit.write(kind='request', token=principal.id if principal else None, ip=request.remote, method=request.method,
                                 route=resource.canonical if resource else '', camera=request.match_info.get('camera'),
                                 status=response.status, ms=int((time.monotonic() - started) * 1000))
                return response
            return run
        return wrap

    # -- telecamere --------------------------------------------------------------------------
    def camera_rows(self):
        try:
            return self.rows()
        except web.HTTPException:
            raise ApiError(503, 'unavailable', 'Configurazione telecamere non disponibile sul server.') from None

    def camera(self, principal, camera, scope=None):
        if not isinstance(camera, str) or not CAMERA_RE.fullmatch(camera):
            raise ApiError(404, 'not_found', 'Telecamera non trovata.')
        row = self.camera_rows().get(camera)
        # Una telecamera non visibile all'utente non si distingue da una inesistente.
        if not row or not principal.permits(camera, 'view'):
            raise ApiError(404, 'not_found', 'Telecamera non trovata.')
        if scope and not principal.allows(scope, camera):
            raise ApiError(403, 'forbidden', 'L\'utente del token non ha il permesso richiesto su questa telecamera.')
        return row

    @staticmethod
    def lens(request, row):
        lenses = len(row['paths'].split(','))
        return integer(request.query.get('lens'), 'lens', 1, min(4, lenses), 1)

    async def ready_paths(self):
        backend = self.app.get('backend')
        if backend is None:
            return None
        from localcamhub_app.server import video_engine
        try:
            async with backend.get(video_engine.http(self.config, 'api_port') + '/v3/paths/list?itemsPerPage=1000') as response:
                if response.status != 200:
                    return None
                data = await response.json()
            return {p['name'] for p in data.get('items', []) if p.get('ready') and isinstance(p.get('name'), str)}
        except (aiohttp.ClientError, asyncio.TimeoutError, ValueError, KeyError, TypeError):
            return None

    def public_camera(self, key, row, principal, ready):
        paths = [p.strip() for p in row['paths'].split(',')]
        channels = []
        for index in range(1, len(paths) + 1):
            name = ip_cameras.PREFIX + key + '-' + str(index)
            channels.append({'lens': index, 'label': row['label'] + (' - obiettivo ' + str(index) if len(paths) > 1 else ''),
                             'ready': (name in ready) if ready is not None else None})
        return {'id': key, 'label': row['label'], 'provider': row.get('provider', 'hikvision'), 'model': row.get('model', ''),
                'enabled': bool(row['enabled']), 'configured': bool(row['host'] and row['username'] and row['password']),
                'lenses': len(paths), 'capabilities': ip_cameras.capabilities(row), 'channels': channels,
                'permissions': {'snapshot': principal.allows('snapshot', key), 'events': principal.allows('events:read', key),
                                'recordings': principal.allows('recordings:read', key), 'plates': principal.allows('plates:read', key),
                                'ptz': principal.allows('ptz', key), 'settings': principal.allows('settings:read', key),
                                'live': principal.allows('live:view', key)}}

    async def token_info(self, request, principal):
        user = principal.user() or {}
        token = principal.token
        return web.json_response({'id': token['id'], 'name': token['name'], 'user': {'name': user.get('name', ''), 'login': user.get('login', '')},
                                  'scopes': sorted(principal.scopes), 'expires': api_tokens.stamp(token['expires']),
                                  'plates_enabled': principal.plates_enabled(), 'api_version': API_VERSION, 'server_id': self.server_id})

    async def status(self, request, principal):
        rows = {k: r for k, r in self.camera_rows().items() if principal.permits(k, 'view')}
        ready = await self.ready_paths()
        cameras = [self.public_camera(k, r, principal, ready) for k, r in rows.items()]
        return web.json_response({'service': 'LOCALCAMHUB_V1', 'api_version': API_VERSION, 'server_id': self.server_id, 'time': utc(datetime.now(timezone.utc)),
                                  'engine': 'ok' if ready is not None else 'unavailable',
                                  'cameras': {'total': len(cameras), 'ready': sum(any(c['ready'] for c in cam['channels']) for cam in cameras)}})

    async def cameras(self, request, principal):
        ready = await self.ready_paths()
        items = [self.public_camera(k, r, principal, ready) for k, r in self.camera_rows().items() if principal.permits(k, 'view')]
        return web.json_response({'items': items})

    async def camera_detail(self, request, principal):
        key = request.match_info['camera']
        row = self.camera(principal, key)
        return web.json_response(self.public_camera(key, row, principal, await self.ready_paths()))

    async def camera_snapshot(self, request, principal):
        key = request.match_info['camera']
        row = self.camera(principal, key, 'snapshot')
        lens = self.lens(request, row)
        if not (row['enabled'] and row['host'] and row['password']):
            raise ApiError(503, 'unavailable', 'Telecamera disabilitata o senza credenziali sul server.')
        from localcamhub_app.cameras import sd_recordings
        if self.camera_slots.locked():
            raise ApiError(429, 'rate_limited', 'Immagini in corso: riprovare tra poco.', {'Retry-After': '2'})
        async with self.camera_slots:
            try:
                data = await asyncio.wait_for(asyncio.to_thread(self.snapshot, row, lens), 25)
            except asyncio.TimeoutError:
                raise ApiError(504, 'camera_timeout', 'La telecamera non ha risposto in tempo.') from None
            except sd_recordings.RecordingError as error:
                raise ApiError(502, 'camera_error', str(error)) from None
            except ValueError:
                raise ApiError(400, 'invalid_request', 'Obiettivo non valido.') from None
        return web.Response(body=data, content_type='image/jpeg', headers={'Content-Disposition': 'inline; filename="%s-%d.jpg"' % (key, lens)})

    # -- diretta WebRTC (WHEP) --------------------------------------------------------------
    LIVE_PER_TOKEN = 8
    LIVE_TOTAL = 64

    def engine_url(self, path):
        from localcamhub_app.server import video_engine
        return video_engine.http(self.config, 'webrtc_port') + path

    async def close_live(self, sid):
        """Chiude la sessione nel motore; resta tracciata (e si riprova) se il motore non risponde."""
        item = self.live.get(sid)
        backend = self.app.get('backend')
        if not item:
            return True
        if backend is None:
            return False
        headers = {'If-Match': item['etag']} if item.get('etag') else {}
        try:
            async with backend.request('DELETE', self.engine_url(item['resource']), headers=headers, allow_redirects=False) as response:
                await response.read()
                if response.status not in (200, 204, 404):
                    return False
        except (aiohttp.ClientError, asyncio.TimeoutError, OSError):
            return False
        self.live.pop(sid, None)
        return True

    def live_allowed(self, item):
        token = self.store.current(item['token'], self.registry)
        if not token or not api_tokens.Principal(token, self.registry).allows('live:view', item['camera']):
            return False
        try:
            channel = ip_cameras.channels(self.rows()).get(item['name'])
        except web.HTTPException:
            return False
        return bool(channel and ip_cameras.connectable(channel))

    async def reconcile_live(self):
        for sid, item in list(self.live.items()):
            if not self.live_allowed(item):
                await self.close_live(sid)

    async def watch_live(self, interval=2.0):
        while True:
            try:
                if self.live:
                    await self.reconcile_live()
            except asyncio.CancelledError:
                raise
            except Exception as error:
                LOG.warning('api_live_reconcile_failed error_class=%s', type(error).__name__)
            await asyncio.sleep(interval)

    async def live_offer(self, request, principal):
        key = request.match_info['camera']
        row = self.camera(principal, key, 'live:view')
        lens = self.lens(request, row)
        name = ip_cameras.PREFIX + key + '-' + str(lens)
        channel = ip_cameras.channels(self.camera_rows()).get(name)
        backend = self.app.get('backend')
        if not channel or not ip_cameras.connectable(channel) or name not in self.app.get('camera_applied', {}) or backend is None:
            raise ApiError(503, 'unavailable', 'Telecamera IP non collegata al motore video.')
        if request.content_type != 'application/sdp':
            raise ApiError(400, 'invalid_request', 'Inviare l\'offerta WHEP con Content-Type application/sdp.')
        if request.content_length and request.content_length > 65536:
            raise ApiError(400, 'invalid_request', 'Offerta SDP troppo grande.')
        raw = await request.read()
        try:
            if len(raw) > 65536:
                raise ValueError()
            offer = raw.decode('utf-8')
        except (ValueError, UnicodeDecodeError):
            raise ApiError(400, 'invalid_request', 'Offerta SDP non valida.') from None
        check_offer(offer)
        if len(self.live) >= self.LIVE_TOTAL:
            await self.reconcile_live()
            if len(self.live) >= self.LIVE_TOTAL:
                raise ApiError(429, 'rate_limited', 'Troppe dirette aperte sul gateway.', {'Retry-After': '30'})
        if row['mode'] == 'compatible':
            try:
                await self.app['camera_feeds'].ensure(name, channel, backend)
            except RuntimeError as error:
                raise ApiError(503, 'unavailable', str(error)) from None
        async with backend.request('POST', self.engine_url('/' + name + '/whep'), data=raw, headers={'Content-Type': 'application/sdp'},
                                   allow_redirects=False) as response:
            answer = await response.read()
            status = response.status
            location = urlsplit(response.headers.get('Location', '')).path
            etag = response.headers.get('ETag')
        if status != 201:
            raise ApiError(502, 'camera_error', 'Video IP non disponibile o codec non compatibile.')
        if not location.startswith('/' + name + '/whep/') or not re.fullmatch(r'/[a-z0-9_-]+/whep/[A-Za-z0-9_-]{1,80}', location):
            raise ApiError(502, 'camera_error', 'Sessione del motore video non riconosciuta.')
        sid = secrets.token_urlsafe(24)
        self.live[sid] = {'token': principal.id, 'camera': key, 'name': name, 'resource': location, 'etag': etag, 'created': time.monotonic()}
        if answer_sends_audio(answer.decode('utf-8', 'replace')):
            # Le telecamere IP sono solo video verso i client v1: nessun audio in uscita.
            await self.close_live(sid)
            raise ApiError(502, 'camera_error', 'Il motore ha proposto audio in uscita: diretta rifiutata.')
        # Dalla piu' vecchia: a parita' di orario (orologio monotono a risoluzione grossa su Windows)
        # vale l'ordine di apertura, non l'identificativo casuale della sessione.
        own = [k for k, v in sorted(((k, v) for k, v in self.live.items() if v['token'] == principal.id), key=lambda item: item[1]['created'])]
        while len(own) > self.LIVE_PER_TOKEN:
            await self.close_live(own.pop(0))
        # Permessi riletti dopo l'attesa del motore: una revoca nel frattempo chiude subito.
        if not self.live_allowed(self.live[sid]):
            await self.close_live(sid)
            raise ApiError(403, 'forbidden', 'Permesso revocato durante il collegamento.')
        headers = {'Location': '/api/v1/webrtc/' + sid, 'Content-Type': 'application/sdp', 'Accept-Patch': 'application/trickle-ice-sdpfrag'}
        if etag:
            headers['ETag'] = etag
        return web.Response(status=201, body=answer, headers=headers)

    async def live_session(self, request, principal):
        sid = request.match_info['session']
        item = self.live.get(sid) if re.fullmatch(r'[A-Za-z0-9_-]{32}', sid) else None
        if not item or item['token'] != principal.id:
            raise ApiError(404, 'not_found', 'Sessione di diretta non trovata o gia chiusa.')
        if request.method == 'DELETE':
            if not await self.close_live(sid):
                raise ApiError(503, 'unavailable', 'Motore video non raggiungibile: la sessione verra chiusa al prossimo tentativo.')
            return web.Response(status=204)
        if not self.live_allowed(item):
            await self.close_live(sid)
            raise ApiError(404, 'not_found', 'Sessione di diretta non trovata o gia chiusa.')
        if request.content_type != 'application/trickle-ice-sdpfrag':
            raise ApiError(400, 'invalid_request', 'Usare Content-Type application/trickle-ice-sdpfrag.')
        if request.content_length and request.content_length > 16384:
            raise ApiError(400, 'invalid_request', 'Frammento ICE troppo grande.')
        body = await request.read()
        if len(body) > 16384:
            raise ApiError(400, 'invalid_request', 'Frammento ICE troppo grande.')
        headers = {'Content-Type': 'application/trickle-ice-sdpfrag'}
        match = request.headers.get('If-Match') or item.get('etag')
        if match:
            headers['If-Match'] = match
        async with self.app['backend'].request('PATCH', self.engine_url(item['resource']), data=body, headers=headers, allow_redirects=False) as response:
            data = await response.read()
            status = response.status
            returned = {k: v for k, v in response.headers.items() if k.lower() in ('content-type', 'etag')}
        if status >= 400:
            raise ApiError(502 if status >= 500 else 400, 'camera_error' if status >= 500 else 'invalid_request', 'Frammento ICE rifiutato dal motore video.')
        return web.Response(status=status, body=data, headers=returned)

    # -- eventi ------------------------------------------------------------------------------
    def requested_types(self, request, principal):
        raw = request.query.get('types', '')
        types = [t for t in raw.split(',') if t] if raw else [t for t in EVENT_TYPES if t != 'plate' or principal.has('plates:read')]
        if not types or any(t not in EVENT_TYPES for t in types) or len(set(types)) != len(types):
            raise ApiError(400, 'invalid_request', 'Parametro types non valido: motion, plate.')
        if 'plate' in types and not principal.has('plates:read'):
            raise ApiError(403, 'insufficient_scope', 'Gli eventi targa richiedono anche lo scope plates:read.')
        return types

    def requested_camera(self, request, principal):
        camera = request.query.get('camera', '')
        if camera:
            self.camera(principal, camera)
        return camera

    def plate_rows(self, cameras, start, end, search='', limit=50):
        service = self.plates
        if service is None or not cameras:
            return []
        marks = ','.join('?' for _ in cameras)
        sql = ('SELECT p.id,p.camera,p.time,p.plate,p.confidence,m.lens,m.image FROM plates p LEFT JOIN plate_media m ON m.id=p.id '
               'WHERE p.camera IN (' + marks + ') AND p.time>=? AND p.time<?')
        params = [*cameras, utc(start), utc(end)]
        if search:
            sql += ' AND instr(p.plate,?)>0'
            params.append(search)
        sql += ' ORDER BY p.time DESC,p.id LIMIT ?'
        params.append(limit)
        with service.database() as db:
            return db.execute(sql, params).fetchall()

    def plate_event(self, row, labels):
        ident, camera, stamp, plate, confidence, lens, image = row
        return {'id': 'plate-' + str(ident), 'type': 'plate', 'time': stamp, 'camera': camera, 'lens': str(lens or '1'),
                'label': labels.get(camera, camera), 'plate': plate, 'confidence': confidence, 'event_id': ident}

    async def events(self, request, principal):
        types = self.requested_types(request, principal)
        camera = self.requested_camera(request, principal)
        now = datetime.now(timezone.utc)
        source = {'start': request.query.get('since'), 'end': request.query.get('until')}
        start, end = window(source, timedelta(hours=24), timedelta(days=7), now)
        limit = integer(request.query.get('limit'), 'limit', 1, 200, 50)
        rows = self.camera_rows()
        labels = {k: r['label'] for k, r in rows.items()}
        items = []
        if 'motion' in types:
            for event in self.bus.items:
                if event['type'] != 'motion' or camera and event['camera'] != camera or not visible(event, principal):
                    continue
                when = datetime.fromisoformat(event['time'])
                if start <= when < end:
                    items.append(event)
        if 'plate' in types:
            cameras = [k for k in rows if (not camera or k == camera) and principal.permits(k, 'plates')]
            found = await asyncio.to_thread(self.plate_rows, cameras, start, end, '', limit)
            items.extend(self.plate_event(r, labels) for r in found)
        items.sort(key=lambda e: (e['time'], e['id']), reverse=True)
        return web.json_response({'items': items[:limit], 'since': utc(start), 'until': utc(end),
                                  'note': 'Gli eventi di movimento sono quelli rilevati dall avvio del servizio sulle telecamere con analisi del movimento.'})

    async def stream(self, request, principal):
        types = self.requested_types(request, principal)
        camera = self.requested_camera(request, principal)
        if self.bus.count(principal.id) >= 4 or self.bus.count() >= 32:
            raise ApiError(429, 'rate_limited', 'Troppi flussi di eventi aperti per questo token.', {'Retry-After': '30'})
        queue = self.bus.subscribe(principal.id)
        backlog = self.bus.after(request.headers.get('Last-Event-ID'))
        response = web.StreamResponse(headers={'Content-Type': 'text/event-stream; charset=utf-8', 'X-Accel-Buffering': 'no', **STREAM_HEADERS})
        try:
            await response.prepare(request)
            await response.write(b'retry: 5000\n: localcamhub v1\n\n')
            pending = deque(backlog)
            while True:
                if pending:
                    event = pending.popleft()
                else:
                    try:
                        event = await asyncio.wait_for(queue.get(), 15)
                    except asyncio.TimeoutError:
                        if not self.store.current(principal.id, self.registry):
                            break
                        await response.write(b': keepalive\n\n')
                        continue
                if event is None:
                    break
                token = self.store.current(principal.id, self.registry)
                if token is None:
                    break
                principal = api_tokens.Principal(token, self.registry)
                if event['type'] not in types or camera and event['camera'] != camera or not visible(event, principal):
                    continue
                await response.write(('id: %s\nevent: %s\ndata: %s\n\n' % (event['id'], event['type'], json.dumps(event, ensure_ascii=True))).encode('utf-8'))
        except (ConnectionResetError, ConnectionError):
            pass
        finally:
            self.bus.unsubscribe(queue)
        try:
            await response.write_eof()
        except (ConnectionResetError, ConnectionError, RuntimeError):
            pass
        return response

    def motion(self, name, start, end):
        """Aggancio da motion_recording: segmento appena analizzato con movimento."""
        camera, lens = camera_of(name)
        if not camera:
            return
        row = (self.app.get('last_good_camera_rows') or {}).get(camera) or {}
        when = start if isinstance(start, datetime) else datetime.fromisoformat(str(start).replace('Z', '+00:00'))
        finish = end if isinstance(end, datetime) else datetime.fromisoformat(str(end).replace('Z', '+00:00'))
        self.bus.publish_threadsafe({'type': 'motion', 'time': utc(when), 'camera': camera, 'lens': lens,
                                     'label': row.get('label', camera), 'start': utc(when), 'end': utc(finish)})

    def plate_tail(self):
        service = self.plates
        if service is None:
            return []
        with service.database() as db:
            if self.plate_cursor is None:
                self.plate_cursor = db.execute('SELECT COALESCE(MAX(rowid),0) FROM plates').fetchone()[0]
                return []
            found = db.execute('SELECT p.rowid,p.id,p.camera,p.time,p.plate,p.confidence,m.lens,m.image FROM plates p '
                               'LEFT JOIN plate_media m ON m.id=p.id WHERE p.rowid>? ORDER BY p.rowid LIMIT 200', (self.plate_cursor,)).fetchall()
        if found:
            self.plate_cursor = found[-1][0]
        return [r[1:] for r in found]

    async def watch_plates(self, interval=2.0):
        while True:
            try:
                rows = await asyncio.to_thread(self.plate_tail)
                if rows:
                    labels = {k: r['label'] for k, r in (self.app.get('last_good_camera_rows') or {}).items()}
                    for row in rows:
                        self.bus.publish(self.plate_event(row, labels))
            except asyncio.CancelledError:
                raise
            except Exception as error:
                LOG.warning('api_plate_watch_failed error_class=%s', type(error).__name__)
            await asyncio.sleep(interval)

    # -- targhe ------------------------------------------------------------------------------
    async def plate_search(self, request, principal):
        if request.content_length and request.content_length > 4096:
            raise ApiError(400, 'invalid_request', 'Richiesta troppo grande.')
        try:
            body = await request.json()
            if not isinstance(body, dict) or set(body) - {'query', 'start', 'end', 'camera', 'limit'}:
                raise ValueError()
        except (ValueError, TypeError):
            raise ApiError(400, 'invalid_request', 'Corpo JSON non valido.') from None
        query = body.get('query')
        if not isinstance(query, str) or not re.fullmatch(r'[A-Za-z0-9 -]{1,32}', query):
            raise ApiError(400, 'invalid_request', 'Inserire da 1 a 12 lettere o cifre della targa.')
        search = re.sub('[ -]', '', query).upper()
        if not 1 <= len(search) <= 12:
            raise ApiError(400, 'invalid_request', 'Inserire da 1 a 12 lettere o cifre della targa.')
        if not principal.plates_enabled():
            raise ApiError(403, 'forbidden', 'Targhe riconosciute non abilitate per l utente del token.')
        camera = body.get('camera') or ''
        if camera:
            self.camera(principal, camera, 'plates:read')
        start, end = window(body, timedelta(days=7), timedelta(days=31), datetime.now(timezone.utc))
        limit = integer(body.get('limit'), 'limit', 1, 200, 50)
        rows = self.camera_rows()
        cameras = [k for k in rows if (not camera or k == camera) and principal.permits(k, 'plates')]
        found = await asyncio.to_thread(self.plate_rows, cameras, start, end, search, limit + 1)
        labels = {k: r['label'] for k, r in rows.items()}
        items = [{'id': r[0], 'camera': r[1], 'label': labels.get(r[1], r[1]), 'lens': str(r[5] or '1'), 'time': r[2],
                  'plate': r[3], 'confidence': r[4], 'image': bool(r[6])} for r in found[:limit]]
        return web.json_response({'items': items, 'truncated': len(found) > limit, 'start': utc(start), 'end': utc(end)})

    async def plate_image(self, request, principal):
        ident = request.match_info['event']
        service = self.plates
        if not PLATE_ID_RE.fullmatch(ident) or service is None:
            raise ApiError(404, 'not_found', 'Lettura non trovata.')
        row = await asyncio.to_thread(service.event, ident)
        if not row or not principal.permits(row[1], 'plates'):
            raise ApiError(404, 'not_found', 'Lettura non trovata.')
        archive = self.archive
        path = await asyncio.to_thread(archive.snapshot_path, row[5]) if archive and row[5] else None
        if not path:
            raise ApiError(404, 'not_found', 'Immagine non disponibile o rimossa dalla rotazione.')
        return web.FileResponse(path, headers={'Content-Type': 'image/jpeg', **STREAM_HEADERS})

    # -- registrazioni -----------------------------------------------------------------------
    def recording_rows(self, camera, start, end, limit):
        archive = self.archive
        if archive is None or not archive.config.get('directory'):
            return []
        with archive.database() as db:
            return db.execute("SELECT f.id,f.start,f.end,f.size,l.lens,l.format,s.lens,f.path FROM files f LEFT JOIN live_files l ON f.id=l.id "
                              "LEFT JOIN periodic_sd_files s ON s.id=f.id WHERE f.camera=? AND f.removed=0 AND (f.path LIKE '%.mp4' OR f.path LIKE '%.mkv') "
                              "AND f.start<? AND f.end>? ORDER BY f.start DESC LIMIT ?", (camera, utc(end), utc(start), limit)).fetchall()

    async def recordings(self, request, principal):
        key = request.match_info['camera']
        self.camera(principal, key, 'recordings:read')
        start, end = window(request.query, timedelta(hours=24), timedelta(days=7), datetime.now(timezone.utc))
        limit = integer(request.query.get('limit'), 'limit', 1, 1000, 100)
        found = await asyncio.to_thread(self.recording_rows, key, start, end, limit + 1)
        items = [{'id': ident, 'camera': key, 'start': begin, 'end': finish, 'size': size,
                  'lens': str(live_lens or sd_lens or ''), 'format': fmt or path.rsplit('.', 1)[-1],
                  'source': 'continuous' if fmt else 'sd_copy', 'download': '/api/v1/recordings/' + ident}
                 for ident, begin, finish, size, live_lens, fmt, sd_lens, path in found[:limit] if FILE_RE.fullmatch(ident or '')]
        return web.json_response({'items': items, 'truncated': len(found) > limit, 'start': utc(start), 'end': utc(end)})

    def open_recording(self, ident):
        archive = self.archive
        if archive is None or not archive.config.get('directory'):
            return None
        from localcamhub_app.server import camera_archive
        with archive.config_lock, archive.storage_lock:
            with archive.database() as db:
                row = db.execute("SELECT camera,path FROM files WHERE id=? AND removed=0 AND (path LIKE '%.mp4' OR path LIKE '%.mkv')", (ident,)).fetchone()
            if not row:
                return None
            try:
                source = archive.owned_path(Path(archive.config['directory']), row[1])
            except camera_archive.ArchiveError:
                return None
            if not source.is_file():
                return None
            # La lettura in corso protegge il file dalla rotazione fino a fine invio.
            return row[0], source, archive.acquire_read_lease(ident)

    async def recording(self, request, principal):
        ident = request.match_info['recording']
        if not FILE_RE.fullmatch(ident):
            raise ApiError(404, 'not_found', 'Registrazione non trovata.')
        found = await asyncio.to_thread(self.open_recording, ident)
        if not found:
            raise ApiError(404, 'not_found', 'Registrazione non trovata o rimossa dalla rotazione.')
        camera, source, lease = found
        try:
            if not principal.permits(camera, 'view'):
                raise ApiError(404, 'not_found', 'Registrazione non trovata o rimossa dalla rotazione.')
            if not principal.permits(camera, 'recordings'):
                raise ApiError(403, 'forbidden', 'L\'utente del token non ha il permesso Registrazioni su questa telecamera.')
            if self.downloads.get(principal.id, 0) >= 2:
                raise ApiError(429, 'rate_limited', 'Al massimo due scaricamenti contemporanei per token.', {'Retry-After': '10'})
            self.downloads[principal.id] = self.downloads.get(principal.id, 0) + 1
            try:
                size = source.stat().st_size
                response = web.StreamResponse(headers={'Content-Type': 'video/mp4' if source.suffix == '.mp4' else 'video/x-matroska',
                                                       'Content-Length': str(size), **STREAM_HEADERS,
                                                       'Content-Disposition': 'attachment; filename="%s-%s%s"' % (camera, ident[:12], source.suffix)})
                await response.prepare(request)
                with source.open('rb') as handle:
                    while True:
                        chunk = await asyncio.to_thread(handle.read, 256 * 1024)
                        if not chunk:
                            break
                        await response.write(chunk)
                await response.write_eof()
                return response
            finally:
                self.downloads[principal.id] -= 1
        finally:
            self.archive.release_read_lease(lease)

    # -- diagnostica -------------------------------------------------------------------------
    async def diagnostics(self, request, principal):
        ready = await self.ready_paths()
        rows = self.camera_rows()
        allowed = {k for k in rows if principal.permits(k, 'view')}
        result = {'time': utc(datetime.now(timezone.utc)), 'api_version': API_VERSION, 'engine': 'ok' if ready is not None else 'unavailable',
                  'cameras': {'visible': len(allowed), 'ready_channels': sum(1 for n in (ready or ()) if camera_of(n)[0] in allowed)},
                  'api': {'event_streams': self.bus.count(principal.id), 'buffered_events': len(self.bus.items),
                          'webhooks': {h['id']: dict(self.webhooks.stats.get(h['id'], {'delivered': 0, 'failed': 0, 'dropped': 0, 'last_status': None}))
                                       for h in self.store.webhooks() if h['token_id'] == principal.id}}}
        archive = self.archive
        if archive is not None:
            config = archive.config
            state = {k: v for k, v in archive.state.items() if k != 'camera'}
            storage = None
            if config.get('directory'):
                try:
                    usage = await asyncio.to_thread(shutil.disk_usage, config['directory'])
                    storage = {'total_bytes': usage.total, 'free_bytes': usage.free}
                except OSError:
                    storage = None
            result['archive'] = {'configured': bool(config.get('directory')), 'sd_copy_enabled': bool(config.get('enabled')),
                                 'continuous_enabled': bool(config.get('live_enabled')), 'max_gb': config.get('max_gb'),
                                 'live_max_gb': config.get('live_max_gb'), 'state': state, 'storage': storage,
                                 'continuous_cameras': [n for n in config.get('live_cameras', []) if camera_of(n)[0] in allowed],
                                 'motion_cameras': [n for n in config.get('live_motion_cameras', []) if camera_of(n)[0] in allowed]}
        service = self.plates
        if service is not None:
            result['plates'] = {'state': {k: v for k, v in dict(service.state).items() if k in ('message', 'analysed', 'detections')},
                                'worker_installed': (service.base / 'plate-worker' / 'plate_worker.exe').is_file(),
                                'cameras': [n for n, c in service.config.get('cameras', {}).items() if c.get('enabled') and camera_of(n)[0] in allowed]}
        return web.json_response(result)

    # -- impostazioni e PTZ ------------------------------------------------------------------
    def lock_for(self, camera):
        return self.camera_locks.setdefault(camera, asyncio.Lock())

    async def run_control(self, row, request_body, retry, timeout):
        from localcamhub_app.cameras import sd_recordings
        try:
            return await asyncio.wait_for(asyncio.to_thread(self.control, row, request_body, retry), timeout)
        except asyncio.TimeoutError:
            raise ApiError(504, 'camera_timeout', 'La telecamera non ha risposto in tempo.') from None
        except sd_recordings.RecordingError as error:
            raise ApiError(502, 'camera_error', str(error)) from None
        except ValueError as error:
            raise ApiError(400, 'invalid_request', str(error) or 'Comando non valido.') from None

    def controllable(self, row):
        if not (row['enabled'] and row['host'] and row['password']):
            raise ApiError(503, 'unavailable', 'Telecamera disabilitata o senza credenziali sul server.')

    async def settings(self, request, principal):
        key = request.match_info['camera']
        row = self.camera(principal, key, 'settings:read')
        lens = self.lens(request, row)
        self.controllable(row)
        if row.get('provider', 'hikvision') != 'hikvision':
            raise ApiError(501, 'not_supported', 'Impostazioni interne non disponibili per questo tipo di telecamera.')
        lock = self.lock_for(key)
        if lock.locked():
            raise ApiError(429, 'camera_busy', 'Telecamera occupata da un altro comando.', {'Retry-After': '5'})
        async with lock:
            result = await self.run_control(row, {'action': 'read', 'lens': lens}, True, 150)
        return web.json_response(scrub(result))

    async def ptz_info(self, request, principal):
        key = request.match_info['camera']
        row = self.camera(principal, key, 'ptz')
        lens = self.lens(request, row)
        self.controllable(row)
        lock = self.lock_for(key)
        if lock.locked():
            raise ApiError(429, 'camera_busy', 'Telecamera occupata da un altro comando.', {'Retry-After': '2'})
        async with lock:
            result = await self.run_control(row, {'action': 'ptz_info', 'lens': lens}, True, 100)
        return web.json_response(scrub(result))

    async def ptz(self, request, principal):
        key = request.match_info['camera']
        row = self.camera(principal, key, 'ptz')
        self.controllable(row)
        if request.content_length and request.content_length > 4096:
            raise ApiError(400, 'invalid_request', 'Richiesta troppo grande.')
        try:
            body = await request.json()
            if not isinstance(body, dict) or set(body) - {'action', 'lens', 'direction', 'speed', 'duration', 'preset'}:
                raise ValueError()
        except (ValueError, TypeError):
            raise ApiError(400, 'invalid_request', 'Corpo JSON non valido.') from None
        lenses = min(4, len(row['paths'].split(',')))
        lens = body.get('lens', 1)
        if type(lens) is not int or not 1 <= lens <= lenses:
            raise ApiError(400, 'invalid_request', 'Obiettivo non valido.')
        action = body.get('action')
        if action == 'move':
            speed, duration = body.get('speed', 0.3), body.get('duration', 0.25)
            if body.get('direction') not in PTZ_DIRECTIONS or type(speed) not in (int, float) or not 0.1 <= speed <= 1 or type(duration) not in (int, float) or not 0.1 <= duration <= 0.5:
                raise ApiError(400, 'invalid_request', 'Direzione, velocita (0.1-1) o durata (0.1-0.5 s) non valida.')
            command = {'action': 'ptz', 'lens': lens, 'direction': body['direction'], 'speed': float(speed), 'duration': float(duration)}
        elif action == 'stop':
            command = {'action': 'stop', 'lens': lens}
        elif action == 'preset':
            preset = body.get('preset')
            if not isinstance(preset, str) or not re.fullmatch(r'[A-Za-z0-9_.:-]{1,128}', preset):
                raise ApiError(400, 'invalid_request', 'Preset non valido.')
            command = {'action': 'preset', 'lens': lens, 'command': 'goto', 'id': preset, 'name': 'preset'}
        elif action == 'home':
            command = {'action': 'preset', 'lens': lens, 'command': 'home', 'id': '', 'name': 'home'}
        else:
            raise ApiError(400, 'invalid_request', 'Azione non valida: move, stop, preset, home.')
        lock = self.lock_for(key)
        if action != 'stop' and lock.locked():
            raise ApiError(429, 'camera_busy', 'Telecamera occupata da un altro comando.', {'Retry-After': '1'})
        if action == 'stop':
            result = await self.run_control(row, command, False, 60)
        else:
            async with lock:
                result = await self.run_control(row, command, False, 60)
        return web.json_response({'ok': True, 'message': scrub(result).get('message', 'Comando completato.') if isinstance(result, dict) else 'Comando completato.'})

    # -- documentazione ----------------------------------------------------------------------
    async def openapi_document(self, request):
        return web.json_response(openapi('https://' + request.host))

    # -- pannello amministratore (sessione esistente, non token) -------------------------------
    def require_manager(self, request):
        local = self.access.is_admin(request)
        actor = None if local else self.access.session(request)
        if not local and actor is None or not self.access.can_manage(request):
            raise web.HTTPForbidden(text='Accedi con un amministratore per gestire le integrazioni.')
        return actor

    async def manage(self, request):
        self.require_manager(request)
        extra = {}
        if request.method == 'POST':
            body = await self.access.body(request, 64 * 1024)
            action = body.get('action')
            try:
                if action == 'token_create':
                    token, item = await asyncio.to_thread(self.store.create, body, self.registry)
                    extra = {'created_token': token, 'token_id': item['id']}
                elif action == 'token_revoke':
                    await asyncio.to_thread(self.store.revoke, body)
                elif action == 'token_delete':
                    await asyncio.to_thread(self.store.delete, body)
                elif action == 'destinations':
                    await asyncio.to_thread(self.store.set_destinations, body)
                elif action == 'webhook_save':
                    secret, item = await asyncio.to_thread(self.store.save_webhook, body)
                    extra = {'webhook_id': item['id']}
                    if secret:
                        extra['webhook_secret'] = secret
                elif action == 'webhook_delete':
                    await asyncio.to_thread(self.store.delete_webhook, body)
                else:
                    raise api_tokens.TokenError('Operazione non valida.')
            except api_tokens.TokenError as error:
                raise web.HTTPBadRequest(text=str(error)) from None
            except OSError:
                raise web.HTTPServiceUnavailable(text='Impossibile salvare il file protetto delle integrazioni.') from None
            # Il controllo si ripete dopo il salvataggio: un accesso revocato non riceve segreti.
            self.require_manager(request)
            self.audit.write(kind='admin', action=action, ip=request.remote, token=extra.get('token_id') or body.get('id') if action.startswith('token') else None,
                             webhook=extra.get('webhook_id') or body.get('id') if action.startswith('webhook') else None)
        try:
            result = self.store.snapshot(self.registry)
        except api_tokens.TokenError as error:
            raise web.HTTPServiceUnavailable(text=str(error)) from None
        result['webhook_stats'] = {k: dict(v) for k, v in self.webhooks.stats.items()}
        result.update(extra)
        return web.json_response(result, headers={'Cache-Control': 'no-store'})

    # -- installazione -----------------------------------------------------------------------
    def install(self):
        router = self.app.router
        e = self.endpoint
        router.add_get('/api/v1/openapi.json', e(public=True)(self.openapi_document))
        router.add_get('/api/v1/token', e()(self.token_info))
        router.add_get('/api/v1/status', e('cameras:read')(self.status))
        router.add_get('/api/v1/cameras', e('cameras:read')(self.cameras))
        router.add_get('/api/v1/cameras/{camera}', e('cameras:read')(self.camera_detail))
        router.add_get('/api/v1/cameras/{camera}/snapshot', e('snapshot', 'snapshot')(self.camera_snapshot))
        router.add_post('/api/v1/cameras/{camera}/webrtc', e('live:view', 'live')(self.live_offer))
        router.add_route('PATCH', '/api/v1/webrtc/{session}', e('live:view', 'live')(self.live_session))
        router.add_delete('/api/v1/webrtc/{session}', e('live:view')(self.live_session))
        router.add_get('/api/v1/events', e('events:read')(self.events))
        router.add_get('/api/v1/events/stream', e('events:read', 'stream')(self.stream))
        router.add_post('/api/v1/plates/search', e('plates:read', 'search')(self.plate_search))
        router.add_get('/api/v1/plates/{event}/image', e('plates:read')(self.plate_image))
        router.add_get('/api/v1/cameras/{camera}/recordings', e('recordings:read')(self.recordings))
        router.add_get('/api/v1/recordings/{recording}', e('recordings:read', 'download')(self.recording))
        router.add_get('/api/v1/diagnostics', e('diagnostics:read')(self.diagnostics))
        router.add_get('/api/v1/cameras/{camera}/settings', e('settings:read', 'settings')(self.settings))
        router.add_get('/api/v1/cameras/{camera}/ptz', e('ptz', 'ptz')(self.ptz_info))
        router.add_post('/api/v1/cameras/{camera}/ptz', e('ptz', 'ptz')(self.ptz))

        async def unknown(request):
            return error_response(404, 'not_found', 'Rotta API v1 inesistente.')
        router.add_route('*', '/api/v1/{tail:.*}', unknown)
        router.add_get('/api/access/integrations', self.manage)
        router.add_post('/api/access/integrations', self.manage)

        async def context(app):
            self.bus.loop = asyncio.get_running_loop()
            archive = self.archive
            if archive is not None:
                archive.on_motion_event = self.motion
            watcher = asyncio.create_task(self.watch_plates())
            live = asyncio.create_task(self.watch_live())
            try:
                yield
            finally:
                self.stop.set()
                self.bus.close()
                watcher.cancel()
                live.cancel()
                await asyncio.gather(watcher, live, return_exceptions=True)
                # Il backend del motore si chiude dopo: le dirette v1 si chiudono prima.
                for sid in list(self.live):
                    try:
                        await asyncio.wait_for(self.close_live(sid), 2)
                    except asyncio.TimeoutError:
                        pass
                await self.webhooks.close()
        self.app.cleanup_ctx.append(context)
        return self


def install(app, base, config, rows, access, protect, **options):
    return Api(app, base, config, rows, access, protect, **options).install()
