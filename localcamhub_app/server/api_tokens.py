# Copyright (C) 2026 LocalCamHub contributors; SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Token di integrazione e webhook dell'API v1.

Ogni token e' legato a un utente esistente del registro accessi: i permessi per
telecamera restano quelli dell'utente, gli scope li restringono ulteriormente.
Il file protetto conserva soltanto l'hash SHA-256 dei token; il segreto in chiaro
viene mostrato una sola volta alla creazione. I segreti dei webhook servono a
firmare le consegne e restano quindi nel file protetto, mai nelle risposte.
"""
from __future__ import annotations

from copy import deepcopy
from datetime import datetime, timezone
import hashlib
import hmac
import ipaddress
import json
import os
from pathlib import Path
import re
import secrets
import threading
import time
from urllib.parse import urlsplit

# Scope espliciti. right = permesso per telecamera richiesto in aggiunta allo scope.
SCOPES = {
    'cameras:read': {'label': 'Elenco telecamere e stato', 'right': 'view', 'default': True},
    'snapshot': {'label': 'Immagini istantanee JPEG', 'right': 'view', 'default': True},
    'live:view': {'label': 'Diretta video WebRTC (WHEP), solo video', 'right': 'view', 'default': False},
    'events:read': {'label': 'Eventi di movimento e flusso in tempo reale', 'right': 'view', 'default': True},
    'plates:read': {'label': 'Ricerca targhe ed eventi targa', 'right': 'plates', 'default': False},
    'recordings:read': {'label': 'Elenco e scarico delle registrazioni', 'right': 'recordings', 'default': False},
    'diagnostics:read': {'label': 'Stato archivio e diagnostica', 'right': None, 'default': True},
    'settings:read': {'label': 'Impostazioni delle telecamere in sola lettura', 'right': 'configure', 'default': False},
    'ptz': {'label': 'Controllo PTZ: muove le telecamere', 'right': 'ptz', 'default': False},
}
# Nessuna rotta v1 scrive impostazioni o cancella dati. Una futura rotta del genere
# dovra' avere uno scope dedicato, spento di default, aggiunto qui sopra.
WEBHOOK_EVENTS = ('motion', 'plate')
TOKEN_RE = re.compile(r'^lch_([a-f0-9]{12})_([A-Za-z0-9_-]{43})$')
ID_RE = re.compile(r'^[a-f0-9]{12}$')
USER_RE = re.compile(r'^[a-f0-9]{24}$')
MAX_TOKENS = 200
MAX_WEBHOOKS = 32
MAX_DESTINATIONS = 32
MAX_DAYS = 730


class TokenError(ValueError):
    pass


def stamp(value: float) -> str:
    return datetime.fromtimestamp(value, timezone.utc).isoformat(timespec='seconds')


def digest(value: str) -> str:
    return hashlib.sha256(value.encode('utf-8')).hexdigest()


def text(value, maximum=80) -> str:
    if not isinstance(value, str) or not value.strip() or len(value) > maximum or any(ord(c) < 32 for c in value):
        raise TokenError('Nome non valido.')
    return value.strip()


def blocked_address(address, server_ip='') -> bool:
    """Destinazioni mai consentite: loopback, link-local, multicast, il server stesso."""
    try:
        ip = ipaddress.ip_address(address)
    except ValueError:
        return True
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped:
        ip = ip.ipv4_mapped
    if ip.is_loopback or ip.is_link_local or ip.is_multicast or ip.is_unspecified or ip.is_reserved:
        return True
    if isinstance(ip, ipaddress.IPv4Address) and int(ip) == 0xffffffff:
        return True
    return bool(server_ip) and str(ip) == str(server_ip)


def destination(value, server_ip='') -> str:
    """Origine consentita per i webhook: https://host[:porta], oppure http solo verso IP privato LAN."""
    if not isinstance(value, str) or len(value) > 300 or any(ord(c) < 33 or ord(c) == 127 for c in value):
        raise TokenError('Destinazione non valida.')
    parts = urlsplit(value.strip().rstrip('/'))
    try:
        port = parts.port
    except ValueError:
        raise TokenError('Porta della destinazione non valida.') from None
    if parts.scheme not in ('https', 'http') or not parts.hostname or parts.username is not None or parts.password is not None:
        raise TokenError('Indicare una destinazione https://host[:porta].')
    if parts.path or parts.query or parts.fragment:
        raise TokenError('La destinazione e\' solo schema, host e porta: il percorso si indica nel webhook.')
    host = parts.hostname.lower()
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        ip = None
        if not re.fullmatch(r'(?=.{1,253}$)([a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)(\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)*', host) or host == 'localhost' or host.endswith('.localhost'):
            raise TokenError('Nome host della destinazione non valido.')
    if ip is not None and blocked_address(ip, server_ip):
        raise TokenError('Destinazione non consentita: loopback, link-local, multicast o il server stesso.')
    if parts.scheme == 'http' and (ip is None or not ip.is_private):
        raise TokenError('http e\' ammesso solo verso un indirizzo IP privato della LAN; altrimenti usare https.')
    return parts.scheme + '://' + (('[' + host + ']') if ip is not None and ip.version == 6 else host) + (':' + str(port) if port else '')


def origin_of(url: str) -> str:
    parts = urlsplit(url)
    host = parts.hostname or ''
    if ':' in host:
        host = '[' + host + ']'
    return parts.scheme + '://' + host + (':' + str(parts.port) if parts.port else '')


def webhook_url(value, destinations, server_ip='') -> str:
    if not isinstance(value, str) or len(value) > 2048 or any(ord(c) < 33 or ord(c) == 127 for c in value):
        raise TokenError('Indirizzo webhook non valido.')
    parts = urlsplit(value)
    if parts.username is not None or parts.password is not None or parts.fragment:
        raise TokenError('Indirizzo webhook non valido: niente credenziali o frammenti nell\'URL.')
    try:
        origin = destination(origin_of(value), server_ip)
    except (TokenError, ValueError):
        raise TokenError('Indirizzo webhook non valido.') from None
    if origin not in destinations:
        raise TokenError('Destinazione non consentita: aggiungerla prima tra le destinazioni consentite.')
    return value


class Store:
    """File JSON protetto con token (solo hash), webhook e destinazioni consentite."""

    def __init__(self, path, protect=lambda p: None, clock=time.time, server_ip=''):
        self.path = Path(path)
        self.protect = protect
        self.clock = clock
        self.server_ip = server_ip
        self.lock = threading.RLock()
        self.fault = False
        self.usage = {}
        self.data = {'version': 1, 'revision': 0, 'tokens': {}, 'webhooks': {}, 'destinations': []}
        if self.path.exists():
            try:
                if self.path.is_symlink() or self.path.stat().st_size > 2 * 1024 * 1024:
                    raise TokenError('File integrazioni non valido.')
                self.protect(self.path)
                data = json.loads(self.path.read_text('utf-8-sig'))
                self.validate(data)
                self.data = data
            except (OSError, ValueError, TypeError, KeyError):
                # Un file illeggibile disattiva l'API: nessun token e' accettato.
                self.fault = True

    # -- validazione e salvataggio -------------------------------------------------
    def validate(self, data):
        if not isinstance(data, dict) or data.get('version') != 1 or type(data.get('revision')) is not int:
            raise TokenError('File integrazioni non valido.')
        tokens, hooks, destinations = data['tokens'], data['webhooks'], data['destinations']
        if not isinstance(tokens, dict) or len(tokens) > MAX_TOKENS or not isinstance(hooks, dict) or len(hooks) > MAX_WEBHOOKS:
            raise TokenError('File integrazioni non valido.')
        if not isinstance(destinations, list) or len(destinations) > MAX_DESTINATIONS or len(set(destinations)) != len(destinations):
            raise TokenError('Destinazioni non valide.')
        for item in destinations:
            if destination(item, self.server_ip) != item:
                raise TokenError('Destinazioni non valide.')
        for key, item in tokens.items():
            if set(item) != {'id', 'name', 'user_id', 'scopes', 'hash', 'created', 'expires', 'revoked'}:
                raise TokenError('Token non valido.')
            if item['id'] != key or not ID_RE.fullmatch(key) or not USER_RE.fullmatch(item['user_id']) or not re.fullmatch('[a-f0-9]{64}', item['hash']):
                raise TokenError('Token non valido.')
            text(item['name'])
            if not isinstance(item['scopes'], list) or not item['scopes'] or any(s not in SCOPES for s in item['scopes']) or len(set(item['scopes'])) != len(item['scopes']):
                raise TokenError('Scope non validi.')
            for field in ('created', 'expires'):
                if type(item[field]) not in (int, float) or item[field] <= 0:
                    raise TokenError('Token non valido.')
            if item['revoked'] is not None and (type(item['revoked']) not in (int, float) or item['revoked'] <= 0):
                raise TokenError('Token non valido.')
        for key, hook in hooks.items():
            if set(hook) != {'id', 'name', 'url', 'token_id', 'events', 'secret', 'enabled', 'created'}:
                raise TokenError('Webhook non valido.')
            if hook['id'] != key or not ID_RE.fullmatch(key) or hook['token_id'] not in tokens or type(hook['enabled']) is not bool:
                raise TokenError('Webhook non valido.')
            text(hook['name'])
            webhook_url(hook['url'], destinations, self.server_ip)
            if not isinstance(hook['events'], list) or not hook['events'] or any(e not in WEBHOOK_EVENTS for e in hook['events']) or len(set(hook['events'])) != len(hook['events']):
                raise TokenError('Eventi del webhook non validi.')
            if not isinstance(hook['secret'], str) or not re.fullmatch(r'whsec_[A-Za-z0-9_-]{43}', hook['secret']):
                raise TokenError('Webhook non valido.')

    def save(self, data):
        if self.fault:
            raise TokenError('File integrazioni non leggibile: ripristinare il file protetto sul server.')
        data['revision'] += 1
        self.validate(data)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temp = self.path.with_name(self.path.name + '.' + secrets.token_hex(8) + '.tmp')
        try:
            # Il file temporaneo si protegge PRIMA di scriverci hash e segreti.
            temp.touch(exist_ok=False)
            self.protect(temp)
            with temp.open('w', encoding='utf-8', newline='\n') as out:
                json.dump(data, out, ensure_ascii=True)
                out.flush()
                os.fsync(out.fileno())
            os.replace(temp, self.path)
            self.data = data
        finally:
            temp.unlink(missing_ok=True)

    def check_revision(self, body):
        if body.get('revision') != self.data['revision']:
            raise TokenError('Il pannello e\' cambiato: rileggere prima di salvare.')

    # -- token ----------------------------------------------------------------------
    def state(self, item) -> str:
        if item['revoked'] is not None:
            return 'revoked'
        if item['expires'] <= self.clock():
            return 'expired'
        return 'active'

    def create(self, body, registry):
        with self.lock:
            self.check_revision(body)
            name = text(body.get('name'))
            user_id = body.get('user_id')
            with registry.lock:
                user = registry.data['users'].get(user_id) if isinstance(user_id, str) else None
                if registry.fault or not user:
                    raise TokenError('Scegliere un utente esistente: il token ne eredita i permessi per telecamera.')
            scopes = body.get('scopes')
            if not isinstance(scopes, list) or not scopes or any(type(s) is not str or s not in SCOPES for s in scopes) or len(set(scopes)) != len(scopes):
                raise TokenError('Scegliere almeno uno scope valido.')
            days = body.get('days')
            if type(days) is not int or not 1 <= days <= MAX_DAYS:
                raise TokenError('Scadenza non valida: da 1 a %d giorni.' % MAX_DAYS)
            data = deepcopy(self.data)
            if len(data['tokens']) >= MAX_TOKENS:
                raise TokenError('Troppi token: eliminare quelli revocati o scaduti.')
            ident = secrets.token_hex(6)
            while ident in data['tokens']:
                ident = secrets.token_hex(6)
            token = 'lch_' + ident + '_' + secrets.token_urlsafe(32)
            now = self.clock()
            data['tokens'][ident] = {'id': ident, 'name': name, 'user_id': user_id,
                                     'scopes': [s for s in SCOPES if s in scopes], 'hash': digest(token),
                                     'created': now, 'expires': now + days * 86400, 'revoked': None}
            self.save(data)
            return token, self.public_token(data['tokens'][ident])

    def revoke(self, body):
        with self.lock:
            self.check_revision(body)
            data = deepcopy(self.data)
            item = data['tokens'].get(body.get('id'))
            if not item:
                raise TokenError('Token non trovato.')
            if item['revoked'] is None:
                item['revoked'] = self.clock()
            for hook in data['webhooks'].values():
                if hook['token_id'] == item['id']:
                    hook['enabled'] = False
            self.save(data)

    def delete(self, body):
        with self.lock:
            self.check_revision(body)
            data = deepcopy(self.data)
            item = data['tokens'].get(body.get('id'))
            if not item:
                raise TokenError('Token non trovato.')
            if self.state(item) == 'active':
                raise TokenError('Revocare il token prima di eliminarlo dall\'elenco.')
            if any(h['token_id'] == item['id'] for h in data['webhooks'].values()):
                raise TokenError('Eliminare prima i webhook legati a questo token.')
            del data['tokens'][item['id']]
            self.save(data)

    def authenticate(self, raw, registry):
        """Restituisce il token valido o None. Mai eccezioni con il segreto."""
        if self.fault or not isinstance(raw, str):
            return None
        match = TOKEN_RE.fullmatch(raw)
        if not match:
            return None
        with self.lock:
            item = self.data['tokens'].get(match.group(1))
            if not item or not hmac.compare_digest(item['hash'], digest(raw)):
                return None
            if self.state(item) != 'active':
                return None
            with registry.lock:
                user = registry.data['users'].get(item['user_id'])
                if registry.fault or not user or not user['enabled']:
                    return None
            self.usage[item['id']] = self.clock()
            return deepcopy(item)

    def current(self, ident, registry):
        """Rilegge lo stato attuale di un token gia' autenticato (flussi lunghi, webhook)."""
        with self.lock:
            item = self.data['tokens'].get(ident)
            if self.fault or not item or self.state(item) != 'active':
                return None
            with registry.lock:
                user = registry.data['users'].get(item['user_id'])
                if registry.fault or not user or not user['enabled']:
                    return None
            return deepcopy(item)

    def public_token(self, item):
        result = {k: v for k, v in item.items() if k != 'hash'}
        result.update(state=self.state(item), created=stamp(item['created']), expires=stamp(item['expires']),
                      revoked=stamp(item['revoked']) if item['revoked'] else None,
                      last_used=stamp(self.usage[item['id']]) if item['id'] in self.usage else None)
        return result

    # -- webhook e destinazioni -------------------------------------------------------
    def set_destinations(self, body):
        with self.lock:
            self.check_revision(body)
            values = body.get('destinations')
            if not isinstance(values, list) or len(values) > MAX_DESTINATIONS:
                raise TokenError('Destinazioni non valide.')
            result = []
            for value in values:
                item = destination(value, self.server_ip)
                if item not in result:
                    result.append(item)
            data = deepcopy(self.data)
            data['destinations'] = result
            for hook in data['webhooks'].values():
                if origin_of(hook['url']) not in result:
                    raise TokenError('Un webhook usa una destinazione rimossa: eliminarlo prima.')
            self.save(data)

    def save_webhook(self, body):
        with self.lock:
            self.check_revision(body)
            data = deepcopy(self.data)
            ident = body.get('id') or ''
            old = data['webhooks'].get(ident) if ident else None
            if ident and not old:
                raise TokenError('Webhook non trovato.')
            token = data['tokens'].get(body.get('token_id'))
            if not token or self.state(token) != 'active':
                raise TokenError('Scegliere un token attivo: il webhook ne eredita scope e permessi.')
            if 'events:read' not in token['scopes']:
                raise TokenError('Il token scelto deve avere lo scope events:read.')
            events = body.get('events')
            if not isinstance(events, list) or not events or any(e not in WEBHOOK_EVENTS for e in events) or len(set(events)) != len(events):
                raise TokenError('Scegliere gli eventi da inviare.')
            if 'plate' in events and 'plates:read' not in token['scopes']:
                raise TokenError('Per gli eventi targa il token deve avere lo scope plates:read.')
            enabled = body.get('enabled', True)
            if type(enabled) is not bool:
                raise TokenError('Stato non valido.')
            if not old and len(data['webhooks']) >= MAX_WEBHOOKS:
                raise TokenError('Troppi webhook.')
            secret = None
            if not old or body.get('rotate_secret') is True:
                secret = 'whsec_' + secrets.token_urlsafe(32)
            if not old:
                ident = secrets.token_hex(6)
                while ident in data['webhooks']:
                    ident = secrets.token_hex(6)
            hook = {'id': ident, 'name': text(body.get('name')),
                    'url': webhook_url(body.get('url'), data['destinations'], self.server_ip),
                    'token_id': token['id'], 'events': [e for e in WEBHOOK_EVENTS if e in events],
                    'secret': secret or old['secret'], 'enabled': enabled,
                    'created': old['created'] if old else self.clock()}
            data['webhooks'][ident] = hook
            self.save(data)
            return secret, self.public_webhook(hook)

    def delete_webhook(self, body):
        with self.lock:
            self.check_revision(body)
            data = deepcopy(self.data)
            if body.get('id') not in data['webhooks']:
                raise TokenError('Webhook non trovato.')
            del data['webhooks'][body['id']]
            self.save(data)

    def webhooks(self):
        with self.lock:
            return [deepcopy(h) for h in self.data['webhooks'].values()]

    @staticmethod
    def public_webhook(hook):
        result = {k: v for k, v in hook.items() if k != 'secret'}
        result['created'] = stamp(hook['created'])
        return result

    def snapshot(self, registry):
        with self.lock:
            if self.fault:
                raise TokenError('File integrazioni non leggibile: ripristinare il file protetto sul server.')
            with registry.lock:
                users = [{'id': u['id'], 'name': u['name'], 'login': u['login'], 'enabled': u['enabled'],
                          'plates_enabled': u.get('plates_enabled', False)} for u in registry.data['users'].values()]
            return {'revision': self.data['revision'],
                    'tokens': [self.public_token(t) for t in self.data['tokens'].values()],
                    'webhooks': [self.public_webhook(h) for h in self.data['webhooks'].values()],
                    'destinations': list(self.data['destinations']),
                    'scopes': [{'id': k, 'label': v['label'], 'default': v['default']} for k, v in SCOPES.items()],
                    'webhook_events': list(WEBHOOK_EVENTS), 'users': users, 'max_days': MAX_DAYS}


class Principal:
    """Token autenticato: scope del token AND permessi per telecamera dell'utente."""

    def __init__(self, token, registry):
        self.token = token
        self.registry = registry
        self.id = token['id']
        self.user_id = token['user_id']
        self.scopes = frozenset(token['scopes'])

    def has(self, scope) -> bool:
        return scope in self.scopes

    def user(self):
        with self.registry.lock:
            user = self.registry.data['users'].get(self.user_id)
            return deepcopy(user) if user and user['enabled'] and not self.registry.fault else None

    def plates_enabled(self) -> bool:
        user = self.user()
        return bool(user and user.get('plates_enabled', False))

    def permits(self, camera, right='view') -> bool:
        """Stessa regola di Registry.permits, senza PC: ACL dell'utente o predefinite."""
        if right == 'plates':
            return self.plates_enabled() and self.permits(camera, 'recordings')
        if not isinstance(camera, str) or not re.fullmatch(r'[a-z0-9_-]{1,48}', camera):
            return False
        with self.registry.lock:
            if self.registry.fault:
                return False
            user = self.registry.data['users'].get(self.user_id)
            if not user or not user['enabled']:
                return False
            policy = user['acl'] if user.get('acl') is not None else self.registry.data['default_acl']
            rights = policy['cameras'].get('ip:' + camera, policy['all'])
            return 'view' in rights and right in rights

    def allows(self, scope, camera) -> bool:
        right = SCOPES[scope]['right']
        return self.has(scope) and (right is None or self.permits(camera, right))
