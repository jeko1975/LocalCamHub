# Copyright (C) 2026 LocalCamHub contributors; SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Server MCP per LocalCamHub: espone a un assistente AI l'API di integrazione /api/v1.

Il server parla solo con l'API HTTPS del gateway, con un token bearer e la verifica TLS
sempre attiva; non legge mai i file del server. Tre livelli separati:

* ``Gateway``: client aiohttp asincrono (solo https, nessun redirect, timeout, risposte
  limitate in dimensione, errori tradotti in ``GatewayError`` senza mai il token);
* ``LocalCamHubTools``: la logica dei tool, testabile senza l'SDK MCP;
* ``build_server``: registra sull'SDK ``mcp`` (importato solo qui) i tool permessi dagli scope.

Uso: ``python localcamhub_mcp.py`` (stdio) oppure ``python localcamhub_mcp.py --http``
(streamable HTTP solo su 127.0.0.1). Configurazione: ``LOCALCAMHUB_URL``,
``LOCALCAMHUB_TOKEN_FILE`` (o ``LOCALCAMHUB_TOKEN``), ``LOCALCAMHUB_CA_FILE``.
Vedi docs/MCP.md.
"""
import argparse
import asyncio
import contextlib
import json
import logging
import os
import re
import ssl
import sys
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Annotated, Any
from urllib.parse import quote, urlsplit

import aiohttp

LOG = logging.getLogger('localcamhub_mcp')

API_PREFIX = '/api/v1'
DEFAULT_HTTP_PORT = 8765
DEFAULT_TIMEOUT = 20.0
MAX_JSON_BYTES = 4 * 1024 * 1024
MAX_JPEG_BYTES = 6 * 1024 * 1024
MAX_ERROR_BYTES = 64 * 1024
MAX_TOKEN_FILE_BYTES = 4096

SCOPES = frozenset({'cameras:read', 'snapshot', 'events:read', 'plates:read', 'recordings:read',
                    'diagnostics:read', 'settings:read', 'ptz'})
TOKEN_RE = re.compile(r'^lch_[0-9a-f]{12}_[A-Za-z0-9_-]{43}$')
# Qualsiasi cosa somigli a un token, anche dentro un testo piu' lungo.
_TOKEN_SEARCH_RE = re.compile(r'lch_[0-9a-f]{12}_[A-Za-z0-9_-]{20,}')
_BEARER_RE = re.compile(r'(?i)\bbearer\s+[A-Za-z0-9._~+/=-]+')
_URL_USERINFO_RE = re.compile(r'(?i)\b([a-z][a-z0-9+.-]*://)[^\s/@]+@')
# Identificativi che finiscono in un segmento di percorso: niente '/', '%', '..' iniziali.
_ID_RE = re.compile(r'^[A-Za-z0-9][A-Za-z0-9_.:~-]{0,199}$')
_PLATE_RE = re.compile(r'^[A-Z0-9]{1,12}$')
_PRESET_RE = re.compile(r'^[^\x00-\x1f\x7f]{1,128}$')
EVENT_TYPES = ('motion', 'plate')
PTZ_ACTIONS = ('move', 'stop', 'preset', 'home')
PTZ_DIRECTIONS = ('up', 'down', 'left', 'right', 'up_left', 'up_right', 'down_left', 'down_right',
                  'zoom_in', 'zoom_out')
REDACTED = '[redacted]'
# Chiavi che non devono mai uscire verso l'AI, anche se l'API non dovrebbe mandarle.
_SENSITIVE_KEY_RE = re.compile(
    r'(?i)(pass(word|wd|phrase)?$|^pwd$|secret|credential|api_?key|private_?key|cookie|'
    r'authori[sz]ation|bearer|(^|_)tokens?$|access_?token|refresh_?token|session_?(id|key))')
_MAX_DEPTH = 64


class GatewayError(Exception):
    """Errore del gateway o della connessione; il messaggio non contiene mai il token."""

    def __init__(self, message, *, status=None, code=None, retry_after=None):
        super().__init__(message)
        self.status = status
        self.code = code
        self.retry_after = retry_after


class ConfigError(ValueError):
    """Configurazione mancante o non valida (messaggio per l'utente, mai con segreti)."""


class McpUnavailableError(RuntimeError):
    """L'extra opzionale ``mcp`` non e' installato."""


# --- validazione e pulizia -------------------------------------------------------------

def validate_base_url(url):
    """Restituisce l'origine ``https://host[:porta]`` o solleva ValueError."""
    if not isinstance(url, str) or not url.strip():
        raise ValueError('LOCALCAMHUB_URL is required, e.g. https://192.168.1.10:9443')
    url = url.strip()
    if any(ch.isspace() or ord(ch) < 32 for ch in url):
        raise ValueError('The gateway URL must not contain spaces or control characters.')
    parts = urlsplit(url)
    if parts.scheme.lower() != 'https':
        raise ValueError('The gateway URL must use https:// (TLS is mandatory).')
    if parts.username is not None or parts.password is not None or '@' in parts.netloc:
        raise ValueError('The gateway URL must not contain credentials.')
    if parts.path not in ('', '/') or parts.query or parts.fragment or url.endswith('?') or url.endswith('#'):
        raise ValueError('Use only the gateway origin (https://host:port), without path, query or fragment.')
    if not parts.hostname:
        raise ValueError('The gateway URL has no host.')
    try:
        port = parts.port
    except ValueError:
        raise ValueError('The gateway URL has an invalid port.') from None
    if port == 0:
        raise ValueError('The gateway URL has an invalid port.')
    return 'https://' + parts.netloc.lower()


def validate_token(token):
    if not isinstance(token, str) or not TOKEN_RE.fullmatch(token):
        # Mai ripetere il valore: potrebbe essere un segreto incollato male.
        raise ValueError('The LocalCamHub token is not in the expected format (lch_<12 hex>_<43 chars>).')
    return token


def scrub_text(text, secrets=()):
    """Toglie token, header Bearer e credenziali negli URL da un testo."""
    if not isinstance(text, str):
        return text
    for secret in secrets:
        if secret:
            text = text.replace(secret, REDACTED)
    text = _TOKEN_SEARCH_RE.sub(REDACTED, text)
    text = _BEARER_RE.sub('Bearer ' + REDACTED, text)
    return _URL_USERINFO_RE.sub(lambda m: m.group(1) + REDACTED + '@', text)


def sanitize(value, secrets=(), *, allow_keys=frozenset(), _depth=0):
    """Copia JSON senza chiavi sensibili (password, secret, token...) ne' token nei valori."""
    if _depth > _MAX_DEPTH:
        return REDACTED
    if isinstance(value, dict):
        out = {}
        for key, item in value.items():
            key = str(key)
            if key not in allow_keys and _SENSITIVE_KEY_RE.search(key):
                out[key] = REDACTED
            else:
                out[key] = sanitize(item, secrets, allow_keys=allow_keys, _depth=_depth + 1)
        return out
    if isinstance(value, list):
        return [sanitize(item, secrets, allow_keys=allow_keys, _depth=_depth + 1) for item in value]
    if isinstance(value, str):
        return scrub_text(value, secrets)
    return value


def _check_id(value, what):
    if not isinstance(value, str) or not _ID_RE.fullmatch(value):
        raise ValueError(f'Invalid {what} id: use the "id" value returned by the other tools.')
    return quote(value, safe='')


def _check_lens(lens):
    if isinstance(lens, bool) or not isinstance(lens, int) or not 1 <= lens <= 16:
        raise ValueError('lens must be an integer between 1 and 16 (1 for single-lens cameras).')
    return lens


def _check_limit(limit, low, high):
    if isinstance(limit, bool) or not isinstance(limit, int) or not low <= limit <= high:
        raise ValueError(f'limit must be an integer between {low} and {high}.')
    return limit


def _check_time(value, name):
    if value is None:
        return None
    if not isinstance(value, str) or not 1 <= len(value.strip()) <= 40:
        raise ValueError(f'{name} must be an ISO 8601 date/time, e.g. 2026-11-27T08:30:00+01:00.')
    value = value.strip()
    try:
        datetime.fromisoformat(value.replace('Z', '+00:00').replace('z', '+00:00'))
    except ValueError:
        raise ValueError(f'{name} must be an ISO 8601 date/time, e.g. 2026-11-27T08:30:00+01:00.') from None
    return value


def _check_types(types):
    if types is None:
        return None
    items = [part.strip().lower() for part in str(types).split(',') if part.strip()]
    if not items or any(item not in EVENT_TYPES for item in items):
        raise ValueError('types must be "motion", "plate" or "motion,plate".')
    return ','.join(dict.fromkeys(items))


def _utc_now():
    return datetime.now(timezone.utc).replace(microsecond=0)


# --- TLS e client ----------------------------------------------------------------------

def make_ssl_context(ca_file=None):
    """Contesto TLS con verifica di catena e nome sempre attiva.

    Con ``ca_file`` (il ``server.crt`` del gateway) si fida solo di quel certificato,
    altrimenti dell'archivio di sistema. Non esiste un modo per disattivare la verifica.
    """
    if ca_file is not None:
        context = ssl.create_default_context(cafile=str(ca_file))
    else:
        context = ssl.create_default_context()
    if context.verify_mode != ssl.CERT_REQUIRED or not context.check_hostname:
        raise RuntimeError('TLS verification is not active.')
    context.minimum_version = max(context.minimum_version, ssl.TLSVersion.TLSv1_2)
    return context


class Gateway:
    """Client asincrono dell'API LocalCamHub /api/v1."""

    def __init__(self, base_url, token, *, ca_file=None, timeout=DEFAULT_TIMEOUT, ssl_context=None):
        self.origin = validate_base_url(base_url)
        self._token = validate_token(token)
        self._ssl = ssl_context if ssl_context is not None else make_ssl_context(ca_file)
        if self._ssl.verify_mode != ssl.CERT_REQUIRED or not self._ssl.check_hostname:
            raise ValueError('TLS verification cannot be disabled.')
        self.timeout = float(timeout)
        self.max_json_bytes = MAX_JSON_BYTES
        self.max_jpeg_bytes = MAX_JPEG_BYTES
        self._session = None
        self._loop = None

    def __repr__(self):
        return f'Gateway({self.origin!r})'

    @property
    def secrets(self):
        return (self._token,)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        await self.close()

    async def close(self):
        session, self._session, self._loop = self._session, None, None
        if session is not None and not session.closed:
            await session.close()

    def _get_session(self):
        loop = asyncio.get_running_loop()
        if self._session is None or self._session.closed or self._loop is not loop:
            # Una sessione per event loop: la sonda iniziale e il server MCP ne usano due diversi.
            self._session = aiohttp.ClientSession(
                connector=aiohttp.TCPConnector(ssl=self._ssl, limit=8),
                timeout=aiohttp.ClientTimeout(total=self.timeout, sock_connect=min(10.0, self.timeout)),
                cookie_jar=aiohttp.DummyCookieJar(), trust_env=False,
                headers={'User-Agent': 'localcamhub-mcp/1'})
            self._loop = loop
        return self._session

    async def get_json(self, path, params=None):
        return await self._request('GET', path, params=params, kind='json')

    async def post_json(self, path, body):
        return await self._request('POST', path, json_body=body, kind='json')

    async def get_jpeg(self, path, params=None):
        return await self._request('GET', path, params=params, kind='jpeg')

    async def token_info(self):
        data = await self.get_json('/token')
        if not isinstance(data, dict):
            raise GatewayError('Unexpected /token response from the gateway.')
        scopes = data.get('scopes')
        if not isinstance(scopes, list):
            raise GatewayError('Unexpected /token response from the gateway.')
        return {
            'id': str(data.get('id', '')),
            'name': str(data.get('name', '')),
            'scopes': sorted({s for s in scopes if isinstance(s, str) and s in SCOPES}),
            'expires': data.get('expires'),
            'plates_enabled': data.get('plates_enabled') is not False,
        }

    async def _request(self, method, path, *, params=None, json_body=None, kind):
        if not path.startswith('/') or '?' in path or '#' in path:
            raise ValueError('Invalid API path.')
        url = self.origin + API_PREFIX + path
        headers = {'Authorization': 'Bearer ' + self._token,
                   'Accept': 'image/jpeg' if kind == 'jpeg' else 'application/json'}
        limit = self.max_jpeg_bytes if kind == 'jpeg' else self.max_json_bytes
        try:
            session = self._get_session()
            async with session.request(method, url, params=params, json=json_body, headers=headers,
                                       allow_redirects=False) as resp:
                if 300 <= resp.status < 400:
                    raise GatewayError(f'The gateway answered with a redirect ({resp.status}); '
                                       'redirects are not followed. Check LOCALCAMHUB_URL.', status=resp.status)
                if resp.status >= 400:
                    body = await self._read_limited(resp, MAX_ERROR_BYTES, tolerant=True)
                    raise self._api_error(resp.status, body, resp.headers.get('Retry-After'))
                body = await self._read_limited(resp, limit)
                content_type = resp.content_type
        except GatewayError:
            raise
        except aiohttp.ClientConnectorCertificateError:
            raise GatewayError(
                f'TLS certificate verification failed for {self.origin}: the certificate is not trusted '
                'or does not match the host. Set LOCALCAMHUB_CA_FILE to the gateway server.crt and use '
                'the host/IP written in that certificate.') from None
        except aiohttp.ClientSSLError:
            raise GatewayError(f'TLS handshake with {self.origin} failed.') from None
        except (asyncio.TimeoutError, TimeoutError):
            raise GatewayError(f'The gateway {self.origin} did not answer in time.') from None
        except aiohttp.ClientError as exc:
            raise GatewayError(f'Cannot reach the gateway {self.origin} ({type(exc).__name__}).') from None
        if kind == 'jpeg':
            if content_type != 'image/jpeg' or not body.startswith(b'\xff\xd8\xff'):
                raise GatewayError('The gateway did not return a JPEG image.')
            return body
        if content_type != 'application/json':
            raise GatewayError('The gateway did not return JSON.')
        try:
            return json.loads(body.decode('utf-8'))
        except (UnicodeDecodeError, ValueError, RecursionError):
            raise GatewayError('The gateway returned invalid JSON.') from None

    async def _read_limited(self, resp, limit, *, tolerant=False):
        length = resp.content_length
        if length is not None and length > limit and not tolerant:
            raise GatewayError(f'The gateway response is too large (limit {limit} bytes).')
        chunks, total = [], 0
        async for chunk in resp.content.iter_chunked(65536):
            total += len(chunk)
            if total > limit:
                if tolerant:
                    break
                raise GatewayError(f'The gateway response is too large (limit {limit} bytes).')
            chunks.append(chunk)
        return b''.join(chunks)

    def _api_error(self, status, body, retry_after):
        code, message = 'http_error', ''
        try:
            error = json.loads(body.decode('utf-8', 'replace')).get('error') or {}
            code = re.sub(r'[^a-z0-9_]', '', str(error.get('code') or code).lower())[:64] or 'http_error'
            message = ' '.join(str(error.get('message') or '').split())[:300]
        except (ValueError, AttributeError, RecursionError):
            pass
        message = scrub_text(message, self.secrets)
        hints = {
            400: 'The request was rejected as invalid.',
            401: 'The LocalCamHub token is missing, invalid, expired or revoked.',
            403: 'This token is not allowed to do that (missing scope or camera permission).',
            404: 'Not found.',
            429: 'Too many requests.',
            501: 'Not supported by this camera or gateway.',
            503: 'The gateway or the camera is temporarily unavailable.',
        }
        text = f'LocalCamHub API error {status} {code}: {message or hints.get(status, "request failed.")}'
        if code == 'insufficient_scope':
            text += ' Create a token with the required scope in the panel (Users and PCs > Integrations).'
        seconds = None
        if retry_after is not None:
            try:
                seconds = max(0, int(str(retry_after).strip()))
            except ValueError:
                seconds = None
        if status == 429:
            text += f' Retry after {seconds} seconds.' if seconds is not None else ' Retry later.'
        return GatewayError(text, status=status, code=code, retry_after=seconds)


# --- logica dei tool -------------------------------------------------------------------

@dataclass(frozen=True)
class ToolSpec:
    name: str
    title: str
    scopes: tuple
    read_only: bool
    description: str


TOOL_SPECS = (
    ToolSpec('list_cameras', 'List cameras', ('cameras:read',), True,
             'List the cameras on the LocalCamHub gateway: id, label, model, number of lenses, readiness of '
             'each channel, capabilities and what this token may do on each camera ("permissions"). '
             'Use the camera "id" with the other tools.'),
    ToolSpec('camera_status', 'Gateway and camera status', ('cameras:read',), True,
             'Gateway health: engine state, gateway time and how many cameras are ready. If "camera" is '
             'given, also returns that camera with the readiness of each channel.'),
    ToolSpec('get_snapshot', 'Camera snapshot', ('snapshot',), True,
             'Take a current still image from a camera lens and return it as a JPEG image.'),
    ToolSpec('recent_events', 'Recent events', ('events:read',), True,
             'List motion and licence-plate events. Default: last 24 hours; the window can be at most '
             '7 days. Plate events need the plates:read scope too.'),
    ToolSpec('search_plate', 'Search licence plates', ('plates:read',), True,
             'Search the licence-plate history for plates containing the given text (letters and digits, '
             '1-12 characters; spaces and dashes are ignored). Default: last 7 days; at most 31 days.'),
    ToolSpec('get_plate_image', 'Plate image', ('plates:read',), True,
             'Return the JPEG image saved with a plate read: use an "id" from search_plate whose "image" '
             'is true.'),
    ToolSpec('list_clips', 'List recorded clips', ('recordings:read',), True,
             'List the recorded video clips of a camera in a time window (at most 7 days; default: last '
             '24 hours). Returns metadata and the API download path; clips are never downloaded here.'),
    ToolSpec('diagnostics', 'Gateway diagnostics', ('diagnostics:read',), True,
             'Gateway diagnostics (versions, services, storage, recent errors) as JSON, with secrets removed.'),
    ToolSpec('camera_settings', 'Camera settings (read-only)', ('settings:read',), True,
             'Read the current settings of a camera lens (image, video, audio, network...) grouped as the '
             'gateway reports them. Read-only: nothing is changed.'),
    ToolSpec('ptz_info', 'PTZ abilities and presets', ('ptz',), True,
             'Describe the pan/tilt/zoom abilities and the presets of a camera lens. Read-only.'),
    ToolSpec('ptz_control', 'Move the camera (PTZ)', ('ptz',), False,
             'PHYSICALLY MOVES the camera. Use only when the user explicitly asks to move it. '
             'action="move": short movement, needs "direction" (up, down, left, right, up_left, up_right, '
             'down_left, down_right, zoom_in, zoom_out), "speed" 0.1-1 and "duration" 0.1-0.5 seconds; '
             'action="stop": stop moving; action="preset": go to "preset" (a preset token from ptz_info); '
             'action="home": go to the home position.'),
)
PTZ_TOOLS = frozenset({'ptz_info', 'ptz_control'})
PLATE_TOOLS = frozenset({'search_plate', 'get_plate_image'})


def allowed_tools(token_info):
    """Nomi dei tool da registrare.

    ``token_info`` e' la risposta (ridotta) di ``GET /token``; ``None`` se la sonda e' fallita:
    allora si registrano i tool di sola lettura, che falliranno con un errore chiaro, e mai PTZ.
    """
    if token_info is None:
        return [spec.name for spec in TOOL_SPECS if spec.name not in PTZ_TOOLS]
    scopes = set(token_info.get('scopes') or ())
    plates_enabled = token_info.get('plates_enabled') is not False
    names = []
    for spec in TOOL_SPECS:
        if not set(spec.scopes) <= scopes:
            continue
        if spec.name in PLATE_TOOLS and not plates_enabled:
            continue
        names.append(spec.name)
    return names


def cameras_resource_allowed(token_info):
    return token_info is None or 'cameras:read' in (token_info.get('scopes') or ())


class LocalCamHubTools:
    """Implementazione dei tool sopra ``Gateway``; restituisce JSON pulito o byte JPEG."""

    def __init__(self, gateway, token_info=None):
        self.gateway = gateway
        scopes = set((token_info or {}).get('scopes') or ())
        plates = 'plates:read' in scopes and (token_info or {}).get('plates_enabled') is not False
        self.default_event_types = 'motion,plate' if plates else 'motion'

    def _clean(self, data, **kwargs):
        return sanitize(data, self.gateway.secrets, **kwargs)

    async def list_cameras(self):
        data = await self.gateway.get_json('/cameras')
        items = data.get('items') if isinstance(data, dict) else None
        return {'cameras': self._clean(items if isinstance(items, list) else [])}

    async def camera_status(self, camera=None):
        cam = _check_id(camera, 'camera') if camera is not None else None
        result = {'status': self._clean(await self.gateway.get_json('/status'))}
        if cam is not None:
            result['camera'] = self._clean(await self.gateway.get_json(f'/cameras/{cam}'))
        return result

    async def get_snapshot(self, camera, lens=1):
        cam = _check_id(camera, 'camera')
        return await self.gateway.get_jpeg(f'/cameras/{cam}/snapshot', {'lens': str(_check_lens(lens))})

    async def recent_events(self, types=None, camera=None, since=None, until=None, limit=50):
        params = {'types': _check_types(types) or self.default_event_types,
                  'limit': str(_check_limit(limit, 1, 200))}
        if camera is not None:
            _check_id(camera, 'camera')
            params['camera'] = camera
        for key, value in (('since', _check_time(since, 'since')), ('until', _check_time(until, 'until'))):
            if value is not None:
                params[key] = value
        data = await self.gateway.get_json('/events', params)
        items = data.get('items') if isinstance(data, dict) else None
        return {'events': self._clean(items if isinstance(items, list) else [])}

    async def search_plate(self, query, start=None, end=None, camera=None, limit=50):
        text = re.sub(r'[\s-]', '', str(query or '')).upper()
        if not _PLATE_RE.fullmatch(text):
            raise ValueError('query must be 1-12 letters or digits (A-Z, 0-9).')
        body = {'query': text, 'limit': _check_limit(limit, 1, 200)}
        for key, value in (('start', _check_time(start, 'start')), ('end', _check_time(end, 'end'))):
            if value is not None:
                body[key] = value
        if camera is not None:
            _check_id(camera, 'camera')
            body['camera'] = camera
        data = await self.gateway.post_json('/plates/search', body)
        data = data if isinstance(data, dict) else {}
        items = data.get('items')
        return {'plates': self._clean(items if isinstance(items, list) else []),
                'truncated': bool(data.get('truncated'))}

    async def get_plate_image(self, plate_id):
        return await self.gateway.get_jpeg(f'/plates/{_check_id(plate_id, "plate read")}/image')

    async def list_clips(self, camera, start=None, end=None, limit=100):
        cam = _check_id(camera, 'camera')
        start, end = _check_time(start, 'start'), _check_time(end, 'end')
        if end is None:
            end = _utc_now().isoformat()
        if start is None:
            try:
                end_dt = datetime.fromisoformat(end.replace('Z', '+00:00').replace('z', '+00:00'))
            except ValueError:
                end_dt = _utc_now()
            start = (end_dt - timedelta(hours=24)).isoformat()
        data = await self.gateway.get_json(f'/cameras/{cam}/recordings',
                                           {'start': start, 'end': end, 'limit': str(_check_limit(limit, 1, 1000))})
        data = data if isinstance(data, dict) else {}
        items = data.get('items')
        return {'start': start, 'end': end, 'clips': self._clean(items if isinstance(items, list) else []),
                'truncated': bool(data.get('truncated')),
                'note': 'Clips are not downloaded by this tool. "download" is the API path; it requires a '
                        'token with recordings:read.'}

    async def diagnostics(self):
        return {'diagnostics': self._clean(await self.gateway.get_json('/diagnostics'))}

    async def camera_settings(self, camera, lens=1):
        cam = _check_id(camera, 'camera')
        return {'settings': self._clean(await self.gateway.get_json(
            f'/cameras/{cam}/settings', {'lens': str(_check_lens(lens))}))}

    async def ptz_info(self, camera, lens=1):
        cam = _check_id(camera, 'camera')
        data = await self.gateway.get_json(f'/cameras/{cam}/ptz', {'lens': str(_check_lens(lens))})
        # I token ONVIF dei preset servono a ptz_control e non sono segreti.
        return {'ptz': self._clean(data, allow_keys=frozenset({'token', 'preset_token'}))}

    async def ptz_control(self, camera, action, lens=1, direction=None, speed=0.3, duration=0.25, preset=None):
        cam = _check_id(camera, 'camera')
        action = str(action or '').strip().lower()
        if action not in PTZ_ACTIONS:
            raise ValueError('action must be one of: move, stop, preset, home.')
        body = {'action': action, 'lens': _check_lens(lens)}
        if action == 'move':
            if direction not in PTZ_DIRECTIONS:
                raise ValueError('direction must be one of: ' + ', '.join(PTZ_DIRECTIONS) + '.')
            for name, value, low, high in (('speed', speed, 0.1, 1.0), ('duration', duration, 0.1, 0.5)):
                if isinstance(value, bool) or not isinstance(value, (int, float)) or not low <= value <= high:
                    raise ValueError(f'{name} must be a number between {low} and {high}.')
            body.update(direction=direction, speed=float(speed), duration=float(duration))
        elif action == 'preset':
            if not isinstance(preset, str) or not _PRESET_RE.fullmatch(preset):
                raise ValueError('preset must be a preset token returned by ptz_info.')
            body['preset'] = preset
        data = await self.gateway.post_json(f'/cameras/{cam}/ptz', body)
        data = data if isinstance(data, dict) else {}
        return {'ok': bool(data.get('ok')), 'message': scrub_text(str(data.get('message') or ''), self.gateway.secrets)}

    async def cameras_json(self):
        return json.dumps(await self.list_cameras(), ensure_ascii=False, indent=2)


async def probe_token(gateway):
    """``GET /token`` all'avvio: scope del token, oppure ``None`` se non si riesce a leggerli."""
    try:
        info = await gateway.token_info()
        LOG.info('Token "%s": scopes %s', scrub_text(info['name'], gateway.secrets), ', '.join(info['scopes']) or '-')
        return info
    except GatewayError as exc:
        LOG.warning('Cannot read the token scopes (%s). Registering read-only tools only, no PTZ.', exc)
        return None
    finally:
        await gateway.close()


# --- SDK MCP (import lazy) -------------------------------------------------------------

@dataclass(frozen=True)
class _Sdk:
    server_cls: Any
    image_cls: Any
    tool_error: Any
    annotations_cls: Any
    security_cls: Any
    resource_error: Any
    major: int


def load_sdk():
    """Importa l'SDK ufficiale ``mcp`` (2.x ``MCPServer`` oppure 1.x ``FastMCP``)."""
    try:
        try:
            from mcp.server.mcpserver import MCPServer as server_cls, Image as image_cls
            from mcp.server.mcpserver.exceptions import ResourceError as resource_error, ToolError as tool_error
            major = 2
        except ImportError:
            from mcp.server.fastmcp import FastMCP as server_cls, Image as image_cls
            from mcp.server.fastmcp.exceptions import ResourceError as resource_error, ToolError as tool_error
            major = 1
        from mcp.types import ToolAnnotations as annotations_cls
        try:
            from mcp.server.transport_security import TransportSecuritySettings as security_cls
        except ImportError:
            security_cls = None
    except ImportError:
        raise McpUnavailableError(
            'The MCP SDK is not installed. Install the optional extra: pip install "localcamhub[mcp]" '
            '(or: pip install mcp).') from None
    return _Sdk(server_cls, image_cls, tool_error, annotations_cls, security_cls, resource_error, major)


def _transport_security(sdk, port):
    if sdk.security_cls is None:
        return None
    return sdk.security_cls(enable_dns_rebinding_protection=True,
                            allowed_hosts=[f'127.0.0.1:{port}', f'localhost:{port}'],
                            allowed_origins=[f'http://127.0.0.1:{port}', f'http://localhost:{port}'])


SERVER_INSTRUCTIONS = (
    'Access to a LocalCamHub IP-camera gateway on the local network. Start with list_cameras to get '
    'camera ids. Times are ISO 8601 (e.g. 2026-11-27T08:30:00+01:00). Tools only read data, except '
    'ptz_control, which physically moves a camera: use it only on explicit request.')


def build_server(gateway, token_info, *, sdk=None, port=DEFAULT_HTTP_PORT):
    """Crea il server MCP con i soli tool permessi dagli scope di ``token_info``."""
    sdk = sdk or load_sdk()
    from pydantic import Field

    tools = LocalCamHubTools(gateway, token_info)
    enabled = set(allowed_tools(token_info))

    @contextlib.asynccontextmanager
    async def lifespan(_server):
        try:
            yield {}
        finally:
            await gateway.close()

    kwargs = {'instructions': SERVER_INSTRUCTIONS, 'lifespan': lifespan,
              'log_level': 'INFO' if LOG.isEnabledFor(logging.INFO) else 'WARNING'}
    if sdk.major == 1:
        kwargs.update(host='127.0.0.1', port=port)
        security = _transport_security(sdk, port)
        if security is not None:
            kwargs['transport_security'] = security
    server = sdk.server_cls('LocalCamHub', **kwargs)
    specs = {spec.name: spec for spec in TOOL_SPECS}

    async def run(coro):
        try:
            return await coro
        except (GatewayError, ValueError) as exc:
            raise sdk.tool_error(scrub_text(str(exc), gateway.secrets)) from None

    def register(name, structured=True):
        spec = specs[name]
        annotations = sdk.annotations_cls(
            title=spec.title, readOnlyHint=spec.read_only, destructiveHint=not spec.read_only,
            idempotentHint=spec.read_only, openWorldHint=False)
        options = {'name': name, 'description': spec.description, 'annotations': annotations}
        if not structured:
            options['structured_output'] = False

        def decorator(fn):
            if name in enabled:
                server.tool(**options)(fn)
            return fn
        return decorator

    Camera = Annotated[str, Field(description='Camera id, as returned by list_cameras ("id").')]
    OptCamera = Annotated[str | None, Field(description='Optional camera id from list_cameras.')]
    Lens = Annotated[int, Field(ge=1, le=16, description='Lens/channel number; 1 for single-lens cameras.')]
    Start = Annotated[str | None, Field(description='Window start, ISO 8601 date/time (optional).')]
    End = Annotated[str | None, Field(description='Window end, ISO 8601 date/time (optional).')]

    @register('list_cameras')
    async def list_cameras() -> dict[str, Any]:
        return await run(tools.list_cameras())

    @register('camera_status')
    async def camera_status(camera: OptCamera = None) -> dict[str, Any]:
        return await run(tools.camera_status(camera))

    @register('get_snapshot', structured=False)
    async def get_snapshot(camera: Camera, lens: Lens = 1):
        return sdk.image_cls(data=await run(tools.get_snapshot(camera, lens)), format='jpeg')

    @register('recent_events')
    async def recent_events(
            types: Annotated[str | None, Field(description='"motion", "plate" or "motion,plate". Default: '
                                                           'every type this token may read.')] = None,
            camera: OptCamera = None,
            since: Annotated[str | None, Field(description='Start, ISO 8601. Default: 24 hours ago.')] = None,
            until: Annotated[str | None, Field(description='End, ISO 8601. Default: now.')] = None,
            limit: Annotated[int, Field(ge=1, le=200, description='Maximum number of events (1-200).')] = 50,
    ) -> dict[str, Any]:
        return await run(tools.recent_events(types, camera, since, until, limit))

    @register('search_plate')
    async def search_plate(
            query: Annotated[str, Field(description='Plate text or part of it, e.g. "AB12" (A-Z, 0-9).')],
            start: Start = None, end: End = None, camera: OptCamera = None,
            limit: Annotated[int, Field(ge=1, le=200, description='Maximum number of results (1-200).')] = 50,
    ) -> dict[str, Any]:
        return await run(tools.search_plate(query, start, end, camera, limit))

    @register('get_plate_image', structured=False)
    async def get_plate_image(
            plate_id: Annotated[str, Field(description='The "id" of a plate read from search_plate.')]):
        return sdk.image_cls(data=await run(tools.get_plate_image(plate_id)), format='jpeg')

    @register('list_clips')
    async def list_clips(
            camera: Camera, start: Start = None, end: End = None,
            limit: Annotated[int, Field(ge=1, le=1000, description='Maximum number of clips (1-1000).')] = 100,
    ) -> dict[str, Any]:
        return await run(tools.list_clips(camera, start, end, limit))

    @register('diagnostics')
    async def diagnostics() -> dict[str, Any]:
        return await run(tools.diagnostics())

    @register('camera_settings')
    async def camera_settings(camera: Camera, lens: Lens = 1) -> dict[str, Any]:
        return await run(tools.camera_settings(camera, lens))

    @register('ptz_info')
    async def ptz_info(camera: Camera, lens: Lens = 1) -> dict[str, Any]:
        return await run(tools.ptz_info(camera, lens))

    @register('ptz_control')
    async def ptz_control(
            camera: Camera,
            action: Annotated[str, Field(description='"move", "stop", "preset" or "home".')],
            lens: Lens = 1,
            direction: Annotated[str | None, Field(description='For move: up, down, left, right, up_left, '
                                                               'up_right, down_left, down_right, zoom_in, '
                                                               'zoom_out.')] = None,
            speed: Annotated[float, Field(ge=0.1, le=1.0, description='For move: speed 0.1-1.')] = 0.3,
            duration: Annotated[float, Field(ge=0.1, le=0.5, description='For move: seconds 0.1-0.5.')] = 0.25,
            preset: Annotated[str | None, Field(description='For preset: preset token from ptz_info.')] = None,
    ) -> dict[str, Any]:
        return await run(tools.ptz_control(camera, action, lens, direction, speed, duration, preset))

    if cameras_resource_allowed(token_info):
        @server.resource('localcamhub://cameras', name='cameras', title='LocalCamHub cameras',
                         description='JSON list of the cameras visible to this token.',
                         mime_type='application/json')
        async def cameras_resource() -> str:
            try:
                return await tools.cameras_json()
            except (GatewayError, ValueError) as exc:
                raise sdk.resource_error(scrub_text(str(exc), gateway.secrets)) from None

    return server


def serve(server, *, http=False, port=DEFAULT_HTTP_PORT, sdk=None):
    """Avvia il trasporto: stdio di default, streamable HTTP solo su 127.0.0.1."""
    sdk = sdk or load_sdk()
    if not http:
        server.run('stdio')
        return
    LOG.warning('Streamable HTTP on http://127.0.0.1:%d/mcp: any program or user on this PC can use it.', port)
    if sdk.major == 1:
        server.run('streamable-http')
    else:
        server.run('streamable-http', host='127.0.0.1', port=port,
                   transport_security=_transport_security(sdk, port))


# --- configurazione e avvio ------------------------------------------------------------

@dataclass(frozen=True)
class Config:
    url: str
    token: str = field(repr=False)
    ca_file: Path | None = None
    http: bool = False
    port: int = DEFAULT_HTTP_PORT
    timeout: float = DEFAULT_TIMEOUT


def _expand_path(value):
    return Path(os.path.expandvars(os.path.expanduser(str(value).strip().strip('"'))))


def read_token_file(path):
    path = _expand_path(path)
    try:
        if not path.is_file():
            raise ConfigError(f'Token file not found: {path}')
        if path.stat().st_size > MAX_TOKEN_FILE_BYTES:
            raise ConfigError(f'Token file too large: {path}')
        token = path.read_text(encoding='utf-8-sig').strip()
    except OSError as exc:
        raise ConfigError(f'Cannot read the token file {path} ({type(exc).__name__}).') from None
    except UnicodeDecodeError:
        raise ConfigError(f'The token file {path} is not UTF-8 text.') from None
    try:
        return validate_token(token)
    except ValueError as exc:
        raise ConfigError(f'{exc} File: {path}') from None


def parse_args(argv=None):
    parser = argparse.ArgumentParser(
        prog='localcamhub_mcp', allow_abbrev=False,
        description='MCP server for the LocalCamHub /api/v1 integration API. The token is read from '
                    'LOCALCAMHUB_TOKEN_FILE (preferred) or LOCALCAMHUB_TOKEN, never from the command line.')
    parser.add_argument('--url', help='Gateway origin, e.g. https://192.168.1.10:9443 (default: LOCALCAMHUB_URL)')
    parser.add_argument('--ca-file', help='Gateway server.crt to trust (default: LOCALCAMHUB_CA_FILE, '
                                          'otherwise the system certificate store)')
    parser.add_argument('--token-file', help='File containing the token (default: LOCALCAMHUB_TOKEN_FILE)')
    parser.add_argument('--http', action='store_true',
                        help='Serve streamable HTTP on 127.0.0.1 instead of stdio (anyone on this PC can use it)')
    parser.add_argument('--port', type=int, default=None, help=f'HTTP port on 127.0.0.1 (default {DEFAULT_HTTP_PORT})')
    parser.add_argument('--timeout', type=float, default=DEFAULT_TIMEOUT, help='API timeout in seconds (default 20)')
    parser.add_argument('-v', '--verbose', action='store_true', help='Log more details on stderr')
    return parser.parse_args(argv)


def load_config(args, environ=None):
    environ = os.environ if environ is None else environ
    try:
        url = validate_base_url(args.url or environ.get('LOCALCAMHUB_URL', ''))
    except ValueError as exc:
        raise ConfigError(str(exc)) from None
    token_file = args.token_file or environ.get('LOCALCAMHUB_TOKEN_FILE')
    if token_file:
        token = read_token_file(token_file)
    elif environ.get('LOCALCAMHUB_TOKEN'):
        try:
            token = validate_token(environ['LOCALCAMHUB_TOKEN'].strip())
        except ValueError as exc:
            raise ConfigError(f'{exc} Variable: LOCALCAMHUB_TOKEN') from None
    else:
        raise ConfigError('No token: set LOCALCAMHUB_TOKEN_FILE (preferred) or LOCALCAMHUB_TOKEN.')
    ca_value = args.ca_file or environ.get('LOCALCAMHUB_CA_FILE')
    ca_file = None
    if ca_value:
        ca_file = _expand_path(ca_value)
        if not ca_file.is_file():
            raise ConfigError(f'CA certificate not found: {ca_file}')
    port = DEFAULT_HTTP_PORT if args.port is None else args.port
    if not 1024 <= port <= 65535:
        raise ConfigError('--port must be between 1024 and 65535.')
    if not 1 <= args.timeout <= 300:
        raise ConfigError('--timeout must be between 1 and 300 seconds.')
    return Config(url=url, token=token, ca_file=ca_file, http=bool(args.http), port=port, timeout=args.timeout)


def main(argv=None):
    argv = sys.argv[1:] if argv is None else list(argv)
    # stdout e' il canale del protocollo MCP: i messaggi vanno solo su stderr.
    logging.basicConfig(stream=sys.stderr, format='localcamhub-mcp: %(levelname)s %(message)s',
                        level=logging.INFO if '-v' in argv or '--verbose' in argv else logging.WARNING)
    if any(_TOKEN_SEARCH_RE.search(arg) or arg.startswith('--token=') or arg == '--token' for arg in argv):
        print('localcamhub-mcp: do not pass the token on the command line (it would be visible in the '
              'process list); use LOCALCAMHUB_TOKEN_FILE.', file=sys.stderr)
        return 2
    args = parse_args(argv)
    try:
        config = load_config(args)
        sdk = load_sdk()
        gateway = Gateway(config.url, config.token, ca_file=config.ca_file, timeout=config.timeout)
    except (ConfigError, McpUnavailableError) as exc:
        print(f'localcamhub-mcp: {exc}', file=sys.stderr)
        return 2
    except (ssl.SSLError, OSError) as exc:
        print(f'localcamhub-mcp: cannot load the CA certificate ({type(exc).__name__}).', file=sys.stderr)
        return 2
    token_info = asyncio.run(probe_token(gateway))
    server = build_server(gateway, token_info, sdk=sdk, port=config.port)
    serve(server, http=config.http, port=config.port, sdk=sdk)
    return 0


if __name__ == '__main__':
    sys.exit(main())
