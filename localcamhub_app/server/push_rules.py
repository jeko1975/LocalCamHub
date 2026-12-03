# Copyright (C) 2026 LocalCamHub contributors; SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Regole di notifica per iscrizione: camere, eventi, fasce orarie, silenzio e antirimbalzo.

Funzioni pure (orologio iniettato). Gli orari seguono l'orologio del server.
"""
import re
from datetime import datetime, timedelta

KINDS = ('motion', 'plate', 'camera_status', 'archive_error', 'disk_low')
EVENT_GROUP = {'motion': 'motion', 'plate': 'plate', 'camera_offline': 'camera_status',
               'camera_online': 'camera_status', 'archive_error': 'archive_error',
               'sd_error': 'archive_error', 'recording_error': 'archive_error', 'disk_low': 'disk_low'}
TIME_RE = re.compile(r'^([01]\d|2[0-3]):([0-5]\d)$')
RESOURCE_RE = re.compile(r'^(?:ip:[a-z0-9_-]{1,48}|meet:cam-[a-z0-9_-]{1,80})$')
PLATE_RE = re.compile(r'^[A-Z0-9]{2,12}$')
MAX_WINDOWS = 8
MAX_PLATES = 100


class RuleError(ValueError):
    pass


def default_rules():
    return {'cameras': ['*'],
            'events': {'motion': {'enabled': True, 'windows': []},
                       'plate': {'enabled': False, 'mode': 'all', 'plates': []},
                       'camera_status': {'enabled': True},
                       'archive_error': {'enabled': False},
                       'disk_low': {'enabled': False}},
            'quiet': {'enabled': False, 'start': '23:00', 'end': '07:00'},
            'debounce_minutes': 5, 'preview': False, 'plate_text': False}


def plate_key(text):
    """Forma confrontabile: maiuscole, solo lettere e cifre."""
    return re.sub(r'[^A-Z0-9]', '', str(text).upper())


def _bool(value, name):
    if type(value) is not bool:
        raise RuleError('Valore non valido: ' + name + '.')
    return value


def _time(value, name):
    if not isinstance(value, str) or not TIME_RE.fullmatch(value):
        raise RuleError('Orario non valido (HH:MM): ' + name + '.')
    return value


def _window(value):
    if not isinstance(value, dict) or set(value) - {'days', 'start', 'end'}:
        raise RuleError('Fascia oraria non valida.')
    days = value.get('days', list(range(7)))
    if not isinstance(days, list) or not days or len(days) > 7 or any(type(d) is not int or not 0 <= d <= 6 for d in days) or len(set(days)) != len(days):
        raise RuleError('Giorni della fascia non validi (0 = lunedi).')
    start, end = _time(value.get('start'), 'inizio fascia'), _time(value.get('end'), 'fine fascia')
    if start == end:
        raise RuleError('Una fascia oraria deve avere inizio e fine diversi.')
    return {'days': sorted(days), 'start': start, 'end': end}


def normalize(value):
    """Valida e completa le regole inviate dal pannello. Rifiuta campi sconosciuti."""
    base = default_rules()
    if value is None:
        return base
    if not isinstance(value, dict) or set(value) - set(base):
        raise RuleError('Regole non valide.')
    result = base
    cameras = value.get('cameras', base['cameras'])
    if not isinstance(cameras, list) or len(cameras) > 128 or len(set(cameras)) != len(cameras):
        raise RuleError('Elenco telecamere non valido.')
    if cameras != ['*'] and any(not isinstance(c, str) or not RESOURCE_RE.fullmatch(c) for c in cameras):
        raise RuleError('Telecamera non valida.')
    result['cameras'] = list(cameras)
    events = value.get('events', {})
    if not isinstance(events, dict) or set(events) - set(KINDS):
        raise RuleError('Tipi di evento non validi.')
    for kind, item in events.items():
        allowed = set(base['events'][kind])
        if not isinstance(item, dict) or set(item) - allowed:
            raise RuleError('Impostazione evento non valida: ' + kind + '.')
        target = result['events'][kind]
        if 'enabled' in item:
            target['enabled'] = _bool(item['enabled'], kind)
        if kind == 'motion' and 'windows' in item:
            windows = item['windows']
            if not isinstance(windows, list) or len(windows) > MAX_WINDOWS:
                raise RuleError('Troppe fasce orarie per il movimento.')
            target['windows'] = [_window(w) for w in windows]
        if kind == 'plate':
            mode = item.get('mode', 'all')
            if mode not in ('all', 'list'):
                raise RuleError('Modalita targhe non valida.')
            plates = item.get('plates', [])
            if not isinstance(plates, list) or len(plates) > MAX_PLATES:
                raise RuleError('Elenco targhe troppo lungo.')
            keys = []
            for plate in plates:
                key = plate_key(plate) if isinstance(plate, str) and len(plate) <= 20 else ''
                if not PLATE_RE.fullmatch(key):
                    raise RuleError('Targa di interesse non valida.')
                if key not in keys:
                    keys.append(key)
            if mode == 'list' and not keys:
                raise RuleError('Indicare almeno una targa di interesse.')
            target.update(mode=mode, plates=keys)
    quiet = value.get('quiet', base['quiet'])
    if not isinstance(quiet, dict) or set(quiet) - {'enabled', 'start', 'end'}:
        raise RuleError('Silenzio notturno non valido.')
    result['quiet'] = {'enabled': _bool(quiet.get('enabled', False), 'silenzio'),
                       'start': _time(quiet.get('start', '23:00'), 'inizio silenzio'),
                       'end': _time(quiet.get('end', '07:00'), 'fine silenzio')}
    if result['quiet']['start'] == result['quiet']['end']:
        raise RuleError('Il silenzio notturno deve avere inizio e fine diversi.')
    debounce = value.get('debounce_minutes', base['debounce_minutes'])
    if type(debounce) is not int or not 0 <= debounce <= 240:
        raise RuleError('Intervallo minimo tra notifiche non valido (0-240 minuti).')
    result['debounce_minutes'] = debounce
    result['preview'] = _bool(value.get('preview', False), 'anteprima')
    result['plate_text'] = _bool(value.get('plate_text', False), 'testo targa')
    return result


def _minutes(text):
    hours, minutes = text.split(':')
    return int(hours) * 60 + int(minutes)


def in_window(moment, start, end, days=range(7)):
    """Fascia [start, end); se attraversa la mezzanotte appartiene al giorno di inizio."""
    current = moment.hour * 60 + moment.minute
    first, last = _minutes(start), _minutes(end)
    if first < last:
        return moment.weekday() in days and first <= current < last
    if current >= first:
        return moment.weekday() in days
    return (moment - timedelta(days=1)).weekday() in days and current < last


def matches(rules, event, moment):
    """True se l'evento interessa a questa iscrizione (permessi esclusi)."""
    group = EVENT_GROUP.get(event['kind'])
    if group is None:
        return False
    settings = rules['events'][group]
    if not settings['enabled']:
        return False
    resource = event.get('resource')
    if resource and rules['cameras'] != ['*'] and resource not in rules['cameras']:
        return False
    if group == 'motion' and settings['windows'] and not any(
            in_window(moment, w['start'], w['end'], w['days']) for w in settings['windows']):
        return False
    if group == 'plate' and settings['mode'] == 'list' and plate_key(event.get('plate', '')) not in settings['plates']:
        return False
    quiet = rules['quiet']
    if quiet['enabled'] and in_window(moment, quiet['start'], quiet['end']):
        return False
    return True


class Debouncer:
    """Al massimo una notifica per (iscrizione, camera, gruppo) ogni N minuti.

    Gli eventi soppressi sono contati e riassunti nella notifica successiva.
    """

    def __init__(self, clock, limit=4096):
        self.clock = clock
        self.limit = limit
        self.state = {}

    def admit(self, subscription_id, resource, group, minutes):
        """Restituisce None (soppresso) o il numero di eventi raggruppati in precedenza."""
        key = (subscription_id, resource or '*', group)
        now = self.clock()
        last, suppressed = self.state.get(key, (None, 0))
        if minutes and last is not None and now - last < minutes * 60:
            self.state[key] = (last, suppressed + 1)
            return None
        self.state[key] = (now, 0)
        if len(self.state) > self.limit:
            horizon = now - 240 * 60
            self.state = {k: v for k, v in self.state.items() if v[0] >= horizon}
            while len(self.state) > self.limit:
                self.state.pop(next(iter(self.state)))
        return suppressed

    def forget(self, subscription_id):
        self.state = {k: v for k, v in self.state.items() if k[0] != subscription_id}


def server_now():
    return datetime.now().astimezone()
