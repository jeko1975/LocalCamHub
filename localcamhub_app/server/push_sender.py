# Copyright (C) 2026 LocalCamHub contributors; SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Coda di invio Web Push con tentativi limitati e pulizia delle iscrizioni scadute.

* Permessi ricontrollati subito prima di ogni tentativo (revoca durante l'invio).
* 404/410: iscrizione scaduta, rimossa. 413 o 4xx definitivi: messaggio scartato.
* 429/5xx/rete: al massimo ``MAX_ATTEMPTS`` tentativi con attesa crescente.
* I log riportano solo l'identificativo interno e il nome del servizio push.
"""
import asyncio
import json
import logging
import time

import aiohttp

from localcamhub_app.server import push_store
from localcamhub_app.server import webpush_crypto as crypto

LOG = logging.getLogger('localcamhub.push')
MAX_ATTEMPTS = 3
BACKOFF = (5, 30, 120)
MAX_QUEUE = 500
MAX_FAILURES = 5


class Sender:
    def __init__(self, store, keys, subject, authorize, *, session_factory=None, clock=time.time,
                 backoff=BACKOFF, workers=2, sleep=asyncio.sleep):
        self.store = store
        self.keys = keys
        self.subject = subject
        self.authorize = authorize
        self.session_factory = session_factory or (lambda: aiohttp.ClientSession(
            timeout=aiohttp.ClientTimeout(total=20), trust_env=False))
        self.clock = clock
        self.backoff = backoff
        self.workers = workers
        self.sleep = sleep
        self.queue = asyncio.Queue(maxsize=MAX_QUEUE)
        self.tasks = []
        self.delayed = set()
        self.session = None
        self.stats = {'sent': 0, 'retried': 0, 'expired': 0, 'dropped': 0, 'revoked': 0}

    async def start(self):
        # Sessione HTTP creata al primo invio: nessuna connessione verso l'esterno senza iscritti.
        self.tasks = [asyncio.create_task(self.worker()) for _ in range(self.workers)]

    async def close(self):
        for task in [*self.tasks, *self.delayed]:
            task.cancel()
        await asyncio.gather(*self.tasks, *self.delayed, return_exceptions=True)
        self.tasks = []
        self.delayed.clear()
        if self.session is not None:
            await self.session.close()
            self.session = None

    def enqueue(self, subscription_id, message, *, check=None, ttl=3600, urgency='normal', topic=None, attempt=0):
        """``check()`` ritorna False se il destinatario non ha piu' diritto al messaggio."""
        job = {'id': subscription_id, 'message': message, 'check': check, 'ttl': ttl,
               'urgency': urgency, 'topic': topic, 'attempt': attempt}
        try:
            self.queue.put_nowait(job)
            return True
        except asyncio.QueueFull:
            self.stats['dropped'] += 1
            LOG.warning('push_queue_full subscription=%s', subscription_id)
            return False

    async def worker(self):
        while True:
            job = await self.queue.get()
            try:
                await self.deliver(job)
            except Exception as error:
                self.stats['dropped'] += 1
                LOG.warning('push_delivery_failed subscription=%s error_class=%s', job['id'], type(error).__name__)
            finally:
                self.queue.task_done()

    def _later(self, job, delay):
        async def wait():
            try:
                await self.sleep(delay)
                job['attempt'] += 1
                self.stats['retried'] += 1
                try:
                    self.queue.put_nowait(job)
                except asyncio.QueueFull:
                    self.stats['dropped'] += 1
            finally:
                self.delayed.discard(task)
        task = asyncio.create_task(wait())
        self.delayed.add(task)

    def allowed(self, item, job):
        try:
            return bool(self.authorize(item) and (job['check'] is None or job['check'](item)))
        except Exception:
            return False

    async def deliver(self, job):
        item = self.store.get(job['id'])
        if item is None:
            return 'gone'
        if not self.allowed(item, job):
            self.stats['revoked'] += 1
            return 'revoked'
        body = json.dumps(job['message'], separators=(',', ':'), ensure_ascii=False).encode()
        payload = crypto.encrypt(body, crypto.unb64u(item['p256dh']), crypto.unb64u(item['auth']))
        headers = {'TTL': str(int(job['ttl'])), 'Content-Encoding': 'aes128gcm',
                   'Content-Type': 'application/octet-stream', 'Urgency': job['urgency'],
                   'Authorization': crypto.vapid_authorization(item['endpoint'], self.keys.private_key, self.subject)}
        if job['topic']:
            headers['Topic'] = job['topic']
        host = push_store.endpoint_host(item['endpoint'])
        retry_after = None
        if self.session is None:
            self.session = self.session_factory()
        try:
            async with self.session.post(item['endpoint'], data=payload, headers=headers, allow_redirects=False) as response:
                status = response.status
                await response.read()
                retry_after = response.headers.get('Retry-After')
        except (aiohttp.ClientError, asyncio.TimeoutError, OSError) as error:
            status = None
            LOG.info('push_network_error subscription=%s service=%s error_class=%s', job['id'], host, type(error).__name__)
        if status in (200, 201, 202, 204):
            self.stats['sent'] += 1
            self.store.note_failure(job['id'], reset=True)
            return 'sent'
        if status in (404, 410):
            # Iscrizione scaduta o revocata dal browser (RFC 8030 sez. 7.3).
            self.stats['expired'] += 1
            self.store.remove(job['id'])
            LOG.info('push_subscription_expired subscription=%s service=%s status=%d', job['id'], host, status)
            return 'expired'
        if status is None or status == 429 or status >= 500:
            if job['attempt'] + 1 < MAX_ATTEMPTS:
                delay = self.backoff[min(job['attempt'], len(self.backoff) - 1)]
                if retry_after and retry_after.isdigit():
                    delay = max(delay, min(int(retry_after), 600))
                self._later(job, delay)
                return 'retry'
        self.stats['dropped'] += 1
        failures = self.store.note_failure(job['id'])
        LOG.warning('push_rejected subscription=%s service=%s status=%s failures=%d', job['id'], host, status, failures)
        if failures >= MAX_FAILURES:
            self.store.remove(job['id'])
        return 'dropped'
