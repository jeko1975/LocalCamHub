# Copyright (C) 2026 LocalCamHub contributors; SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Iscrizioni Web Push in un file JSON protetto (stessa DACL di server.key).

Ogni iscrizione ricorda il soggetto che ha dato il consenso (PC e utente, con
l'impronta della password come le sessioni): i permessi si rivalutano a ogni invio.
"""
import hashlib
import json
import os
import re
import secrets
import threading
from datetime import datetime, timezone
from urllib.parse import urlsplit

from localcamhub_app.server import push_rules
from localcamhub_app.server import webpush_crypto as crypto

MAX_SUBSCRIPTIONS = 500
MAX_PER_SUBJECT = 10
# Servizi push dei browser (RFC 8030). Solo HTTPS, porta standard, nessuna credenziale.
PUSH_HOSTS = ('fcm.googleapis.com', 'android.googleapis.com', 'updates.push.services.mozilla.com',
              'push.services.mozilla.com', '.push.apple.com', '.notify.windows.com')


class StoreError(ValueError):
    pass


def stamp():
    return datetime.now(timezone.utc).isoformat(timespec='seconds')


def endpoint_id(endpoint):
    return hashlib.sha256(endpoint.encode()).hexdigest()[:24]


def endpoint_host(endpoint):
    """Solo il nome del servizio: l'endpoint completo e' un identificativo del telefono."""
    try:
        return urlsplit(endpoint).hostname or '?'
    except ValueError:
        return '?'


def valid_endpoint(endpoint, hosts=PUSH_HOSTS, test_loopback=False):
    """``test_loopback`` ammette http://127.0.0.1 per il servizio push finto dei test."""
    if not isinstance(endpoint, str) or not 20 <= len(endpoint) <= 1024 or any(ord(c) < 33 or ord(c) > 126 for c in endpoint):
        return False
    try:
        parts = urlsplit(endpoint)
        port = parts.port
    except ValueError:
        return False
    host = parts.hostname or ''
    if test_loopback and parts.scheme == 'http' and host == '127.0.0.1' and parts.username is None and parts.password is None:
        return True
    if parts.scheme != 'https' or port not in (None, 443) or parts.username is not None or parts.password is not None or parts.fragment:
        return False
    return any(host == h or (h.startswith('.') and host.endswith(h) and len(host) > len(h)) for h in hosts)


def subscription_keys(value):
    if not isinstance(value, dict) or set(value) - {'endpoint', 'keys', 'expirationTime'}:
        raise StoreError('Iscrizione del browser non valida.')
    keys = value.get('keys')
    if not isinstance(keys, dict) or set(keys) != {'p256dh', 'auth'}:
        raise StoreError('Chiavi dell iscrizione non valide.')
    try:
        public = crypto.unb64u(keys['p256dh'])
        crypto.load_public(public)
        auth = crypto.unb64u(keys['auth'])
    except crypto.PushCryptoError:
        raise StoreError('Chiavi dell iscrizione non valide.') from None
    if len(auth) != 16:
        raise StoreError('Segreto dell iscrizione non valido.')
    return value.get('endpoint'), crypto.b64u(public), crypto.b64u(auth)


def label(value):
    text = re.sub(r'\s+', ' ', str(value or '')).strip()[:60]
    return text or 'Telefono'


class Store:
    def __init__(self, path, protect=lambda p: None, hosts=PUSH_HOSTS, test_loopback=False):
        self.path = path
        self.protect = protect
        self.hosts = hosts
        self.test_loopback = test_loopback
        self.lock = threading.RLock()
        self.items = {}
        self.fault = False
        if path.exists():
            try:
                if path.is_symlink() or path.stat().st_size > 8 * 1024 * 1024:
                    raise StoreError('File iscrizioni non valido.')
                protect(path)
                data = json.loads(path.read_text('utf-8-sig'))
                if not isinstance(data, dict) or data.get('version') != 1 or not isinstance(data.get('items'), dict):
                    raise StoreError('File iscrizioni non valido.')
                for key, item in data['items'].items():
                    self.validate(key, item)
                self.items = data['items']
            except (OSError, ValueError, TypeError, KeyError):
                # Un file illeggibile non si sovrascrive: si sospende la funzione.
                self.fault = True

    def validate(self, key, item):
        required = {'id', 'endpoint', 'p256dh', 'auth', 'pc_id', 'user_id', 'auth_tag', 'desktop',
                    'label', 'rules', 'created', 'updated', 'renew_hash', 'failures'}
        if not isinstance(item, dict) or set(item) != required or item['id'] != key or key != endpoint_id(item['endpoint']):
            raise StoreError('Iscrizione non valida.')
        if not valid_endpoint(item['endpoint'], self.hosts, self.test_loopback):
            raise StoreError('Servizio push non consentito.')
        subscription_keys({'endpoint': item['endpoint'], 'keys': {'p256dh': item['p256dh'], 'auth': item['auth']}})
        if not re.fullmatch('[a-f0-9]{24}', item['pc_id']) or not re.fullmatch('(?:[a-f0-9]{24})?', item['user_id']):
            raise StoreError('Soggetto non valido.')
        if not re.fullmatch('(?:[a-f0-9]{64})?', item['auth_tag']) or not re.fullmatch('[a-f0-9]{64}', item['renew_hash']):
            raise StoreError('Soggetto non valido.')
        if type(item['desktop']) is not bool or type(item['failures']) is not int:
            raise StoreError('Iscrizione non valida.')
        item['rules'] = push_rules.normalize(item['rules'])

    def save(self):
        if self.fault:
            raise StoreError('File iscrizioni non leggibile: ripristinarlo sul server.')
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temp = self.path.with_name(self.path.name + '.' + secrets.token_hex(8) + '.tmp')
        try:
            temp.touch(exist_ok=False)
            self.protect(temp)
            with temp.open('w', encoding='utf-8', newline='\n') as out:
                json.dump({'version': 1, 'items': self.items}, out, ensure_ascii=True)
                out.flush()
                os.fsync(out.fileno())
            os.replace(temp, self.path)
        finally:
            temp.unlink(missing_ok=True)

    def upsert(self, browser_subscription, subject, rules, name):
        endpoint, public, auth = subscription_keys(browser_subscription)
        if not valid_endpoint(endpoint, self.hosts, self.test_loopback):
            raise StoreError('Servizio push del browser non riconosciuto: iscrizione rifiutata.')
        rules = push_rules.normalize(rules)
        token = secrets.token_urlsafe(32)
        with self.lock:
            key = endpoint_id(endpoint)
            owned = [i for i in self.items.values() if (i['pc_id'], i['user_id']) == (subject['pc_id'], subject['user_id']) and i['id'] != key]
            if len(owned) >= MAX_PER_SUBJECT:
                raise StoreError('Troppi telefoni iscritti per questo utente.')
            if key not in self.items and len(self.items) >= MAX_SUBSCRIPTIONS:
                raise StoreError('Numero massimo di iscrizioni raggiunto.')
            previous = self.items.get(key)
            item = {'id': key, 'endpoint': endpoint, 'p256dh': public, 'auth': auth,
                    'pc_id': subject['pc_id'], 'user_id': subject['user_id'], 'auth_tag': subject['auth_tag'],
                    'desktop': bool(subject['desktop']), 'label': label(name), 'rules': rules,
                    'created': previous['created'] if previous else stamp(), 'updated': stamp(),
                    'renew_hash': hashlib.sha256(token.encode()).hexdigest(), 'failures': 0}
            self.items[key] = item
            try:
                self.save()
            except BaseException:
                if previous:
                    self.items[key] = previous
                else:
                    self.items.pop(key, None)
                raise
            return dict(item), token

    def get(self, key):
        with self.lock:
            item = self.items.get(key)
            return dict(item) if item else None

    def update(self, key, **changes):
        with self.lock:
            item = self.items.get(key)
            if not item:
                return None
            before = dict(item)
            if 'rules' in changes:
                changes['rules'] = push_rules.normalize(changes['rules'])
            if 'label' in changes:
                changes['label'] = label(changes['label'])
            item.update(changes, updated=stamp())
            try:
                self.save()
            except BaseException:
                self.items[key] = before
                raise
            return dict(item)

    def note_failure(self, key, reset=False):
        """Contatore in memoria, salvato solo quando cambia stato (niente scritture per ogni invio)."""
        with self.lock:
            item = self.items.get(key)
            if not item:
                return 0
            value = 0 if reset else item['failures'] + 1
            if value != item['failures']:
                item['failures'] = value
                try:
                    self.save()
                except (OSError, StoreError):
                    pass
            return value

    def remove(self, key):
        with self.lock:
            item = self.items.pop(key, None)
            if item is None:
                return False
            try:
                self.save()
            except BaseException:
                self.items[key] = item
                raise
            return True

    def renew(self, old_endpoint, token, browser_subscription):
        """Rinnovo dal service worker (pushsubscriptionchange) con il token dell'iscrizione."""
        if not isinstance(old_endpoint, str) or not isinstance(token, str) or len(token) > 100:
            raise StoreError('Rinnovo non valido.')
        with self.lock:
            old = self.items.get(endpoint_id(old_endpoint))
            if not old or not secrets.compare_digest(old['renew_hash'], hashlib.sha256(token.encode()).hexdigest()):
                raise StoreError('Rinnovo non autorizzato.')
            subject = {k: old[k] for k in ('pc_id', 'user_id', 'auth_tag', 'desktop')}
            self.items.pop(old['id'])
            try:
                return self.upsert(browser_subscription, subject, old['rules'], old['label'])
            except BaseException:
                self.items.setdefault(old['id'], old)
                raise

    def all(self):
        with self.lock:
            return [dict(i) for i in self.items.values()]
