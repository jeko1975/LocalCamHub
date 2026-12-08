# Copyright (C) 2026 LocalCamHub contributors; SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Account Tapo comune: la stessa utenza locale provata e salvata su più telecamere Tapo.

Regole, le stesse di "Prova collegamento" e del rilevamento guidato:
- solo telecamere già configurate, di tipo Tapo, con indirizzo nella LAN del server;
- prima un controllo TCP della porta RTSP, in parallelo e senza credenziali, così le
  telecamere con RTSP spento non vengono neppure provate;
- poi un solo DESCRIBE autenticato per percorso, una telecamera alla volta;
- al primo rifiuto delle credenziali ci si ferma: la stessa password sbagliata non
  deve avvicinare il blocco dell'account sulle altre telecamere;
- i rifiuti si contano nello stesso registro in memoria del rilevamento guidato
  (tre in 30 minuti per indirizzo), quindi i due percorsi non si sommano di nascosto;
- utente e password si salvano solo dove la telecamera li ha accettati; la password
  non compare mai nella risposta, nei messaggi o nei log.
"""
import asyncio
import time
from localcamhub_app.cameras import ip_cameras

MAX_CAMERAS = 64
TCP_TIMEOUT = 1.5


class SharedAccountError(ValueError):
    """Richiesta non valida: testo già in italiano, mostrato così com'è."""


class Busy(SharedAccountError):
    def __init__(self):
        super().__init__('Applicazione dell’account già in corso: attendere il termine.')


MESSAGES = {
    'ok': 'Accesso confermato: account salvato.',
    'ok_enabled': 'Accesso confermato: account salvato e visualizzazione attivata.',
    'paths': 'Account accettato e salvato, ma non tutti i percorsi video rispondono: telecamera lasciata com’era, controlla i percorsi.',
    'closed': 'Porta RTSP chiusa: attiva l’Account telecamera nell’app Tapo, poi riprova. Nessuna credenziale inviata.',
    'credentials': 'Credenziali rifiutate. Per non bloccare gli account, le telecamere successive non sono state provate.',
    'skipped': 'Non provata: interrotto dopo il rifiuto su un’altra telecamera.',
    'locked': 'Credenziali già rifiutate tre volte negli ultimi 30 minuti su questo indirizzo: prove sospese. Riprova più tardi.',
    'unreachable': 'Telecamera non raggiungibile o servizio RTSP non disponibile.',
}


def validate(body, rows):
    if not isinstance(body, dict) or set(body) - {'username', 'password', 'ids', 'enable'}:
        raise SharedAccountError('Richiesta non valida.')
    username, password = body.get('username', ''), body.get('password', '')
    for value, limit in ((username, 48), (password, 256)):
        if not isinstance(value, str) or len(value) > limit or any(char in value for char in '\r\n\x00'):
            raise SharedAccountError('Dati di accesso non validi.')
    if not username or not password:
        raise SharedAccountError('Inserisci utente e password dell’Account telecamera Tapo.')
    ids = body.get('ids')
    if not isinstance(ids, list) or not 1 <= len(ids) <= MAX_CAMERAS or len(set(map(str, ids))) != len(ids):
        raise SharedAccountError('Scegli da 1 a 64 telecamere diverse.')
    for key in ids:
        if not isinstance(key, str) or not ip_cameras.ID_RE.fullmatch(key) or key not in rows:
            raise SharedAccountError('Telecamera non trovata: ricarica l’elenco.')
        if rows[key].get('provider') != 'tapo' or not rows[key].get('host'):
            raise SharedAccountError('L’account comune si applica solo a telecamere Tapo con indirizzo IP.')
    enable = body.get('enable', True)
    if type(enable) is not bool:
        raise SharedAccountError('Richiesta non valida.')
    return {'username': username, 'password': password, 'ids': ids, 'enable': enable}


def accepted(results):
    """True when the camera got past authentication on every attempted path."""
    return bool(results) and not any('Credenziali' in r['message'] or 'non raggiungibile' in r['message'] for r in results)


async def run(work, rows, *, server, limiter, tcp_open, probe=None, clock=None):
    """Returns (updates, report). updates: {id: {'username','password','enabled'}}; report has no secrets."""
    probe = probe or ip_cameras.probe; clock = clock or time.monotonic
    try:
        targets = [(key, rows[key]) for key in work['ids']]
        reachable = await asyncio.gather(*(asyncio.to_thread(tcp_open, row['host'], int(row['port']), server, TCP_TIMEOUT) for _, row in targets))
        updates, report, stopped = {}, [], False
        for (key, row), open_port in zip(targets, reachable):
            item = {'id': key, 'label': row['label'], 'host': row['host']}
            if stopped:
                status = 'skipped'
            elif not open_port:
                status = 'closed'
            elif len(limiter.recent(row['host'], clock())) >= limiter.LIMIT:
                status = 'locked'
            else:
                result = await probe({**row, 'username': work['username'], 'password': work['password']})
                results = result.get('results', [])
                if any('Credenziali' in r['message'] for r in results):
                    limiter.rejections.setdefault(row['host'], []).append(clock())
                    status = 'credentials'; stopped = True
                elif result.get('ok'):
                    limiter.rejections.pop(row['host'], None)
                    status = 'ok_enabled' if work['enable'] else 'ok'
                    updates[key] = {'username': work['username'], 'password': work['password'],
                                    'enabled': True if work['enable'] else row['enabled']}
                elif accepted(results):
                    limiter.rejections.pop(row['host'], None)
                    status = 'paths'
                    updates[key] = {'username': work['username'], 'password': work['password'], 'enabled': row['enabled']}
                else:
                    status = 'unreachable'
            report.append({**item, 'status': status, 'message': MESSAGES[status]})
        saved = sum(1 for entry in report if entry['status'] in ('ok', 'ok_enabled', 'paths'))
        message = (f'Account salvato su {saved} telecamere su {len(report)}.' if saved else 'Account non salvato su nessuna telecamera.')
        if stopped:
            message += ' Interrotto al primo rifiuto delle credenziali.'
        return updates, {'state': 'stopped' if stopped else 'done', 'saved': saved, 'items': report, 'message': message}
    finally:
        work['password'] = ''


def apply(rows, updates, original, network, server_ip):
    """Write accepted credentials into fresh rows; a camera changed meanwhile keeps its own data."""
    changed = []
    for key, update in updates.items():
        row = rows.get(key)
        if not row or row.get('host') != original[key]['host'] or row.get('provider') != 'tapo':
            continue
        rows[key] = ip_cameras.normalize({**row, **update}, network, server_ip)
        changed.append(key)
    return changed


class Controller:
    """One run at a time; no disk state besides the camera INI written by the caller."""
    def __init__(self):
        self.active = False

    async def run(self, body, rows, **kwargs):
        if self.active:
            raise Busy()
        work = validate(body, rows)
        self.active = True
        try:
            return await run(work, rows, **kwargs)
        finally:
            self.active = False
            work['password'] = ''
