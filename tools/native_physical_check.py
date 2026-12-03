# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Prova fisica del proprietario: una modifica reversibile per gruppo, nativo contro SDK.

NON fa parte del pacchetto, non e' importato da nessun modulo di produzione e non e'
eseguito dalla suite (la regola "nessuna telecamera nei test" resta valida). Contatta
una sola telecamera reale per esecuzione, letta dall'ini delle telecamere; la password
non viene mai stampata, registrata o scritta su file.

    python tools/native_physical_check.py check --ini <ip_cameras.ini> --camera <nome>
        --group speaker|image|osd|motion|encoding|recording --backup-dir <cartella>
        --sdk-dir <cartella SDK> [--lens 1] [--dry-run]
    python tools/native_physical_check.py health  --ini ... --camera ... --group ... --sdk-dir ...
    python tools/native_physical_check.py restore-sdk --ini ... --camera ... --backup <file.bin> --sdk-dir ...

check: (a) legge con l'SDK originale e con il nativo (camera_control.run con
_native_settings=False e True: il default sceglie la via per gruppo), confronta i
gruppi pubblici e salva i byte grezzi (vista SDK e filo nativo) nel backup PRIMA di
scrivere; (b) una modifica minima con camera_control.run(..., _native_settings=True)
e la stessa richiesta "save" dell'interfaccia; (c) rilegge con nativo e SDK; (d) ripristina
col nativo e confronta i byte SDK con il backup; (e) se i byte non tornano, ripristina
subito con NET_DVR_SetDVRConfig e il blob SDK salvato. Un SET con esito incerto non viene
mai ripetuto: si rilegge e, se serve, si ripristina con l'SDK. --dry-run fa solo letture,
il confronto, il backup e il piano (nessuna scrittura).

L'esito stampato (e aggiunto a <backup-dir>/results.jsonl) contiene solo classi d'esito,
forme dell'ACK, flag e nomi di campo: mai valori di configurazione, credenziali o indirizzi.
Le parole dell'ACK sono lette da un proxy del socket installato solo in questo processo.
"""
import argparse
import configparser
import ctypes as C
from datetime import datetime
import hashlib
import json
import os
from pathlib import Path
import socket
import struct
import sys

ROOT = Path(__file__).resolve().parents[1]
MAGIC = b'LCHPHYS1\n'
# Comandi SET sul filo (camera_native_settings.GROUPS): solo per riconoscere la connessione dell'ACK.
WIRE_SETS = {0x111095: 'SET1068', 0x110011: 'SET1003', 0x110041: 'SET1041', 0x113027: 'SET3238', 0x110021: 'SET1005'}
# Campo modificato per gruppo: il piu' innocuo, un solo scalino.
FIELDS = {'speaker': ('volume',), 'image': ('brightness',), 'motion': ('sensitivity',), 'osd': ('week',),
          'encoding': ('sub_bitrate',), 'recording': ('pre', 'post')}


class CheckStop(Exception):
    """Fermata della procedura: lo stato e' gia' stato riportato nell'esito."""


def setup_imports(sdk_dir):
    if sdk_dir:
        os.environ['LOCALCAMHUB_SDK_DIR'] = str(Path(sdk_dir).resolve())
    if not os.environ.get('LOCALCAMHUB_SDK_DIR'):
        raise SystemExit('Indicare --sdk-dir o LOCALCAMHUB_SDK_DIR (SDK fuori dal repository).')
    sys.path.insert(0, str(ROOT))
    global control, settings, sd, settings_session
    from localcamhub_app.cameras import camera_control as control
    from localcamhub_app.cameras.hikvision import camera_native_settings as settings
    from localcamhub_app.cameras import sd_recordings as sd
    from localcamhub_app.cameras.hikvision.camera_native_control_session import session as settings_session


def load_row(ini, name):
    parser = configparser.ConfigParser(interpolation=None)
    with Path(ini).open(encoding='utf-8-sig') as source:
        parser.read_file(source)
    section = name if name.startswith('camera:') else 'camera:' + name
    if section not in parser:
        raise SystemExit('Telecamera non trovata nell\'ini.')
    data = parser[section]
    row = {key: str(data.get(key, '')).strip() for key in ('host', 'username', 'model', 'provider')}
    row['password'] = str(data.get('password', ''))
    row['provider'] = row['provider'] or 'hikvision'
    if not row['host'] or not row['username'] or not row['password']:
        raise SystemExit('Telecamera senza indirizzo o credenziali nell\'ini.')
    return section[7:], row


# ------------------------------------------------------------------ ACK capture (solo questo processo)
class _RecordingSocket:
    def __init__(self, real, log):
        self._real = real
        self._log = log

    def sendall(self, data):
        if self._log['command'] is None and len(data) >= 16:
            self._log['command'] = struct.unpack_from('!I', data, 12)[0]
        self._log['sent'] += len(data)
        return self._real.sendall(data)

    def recv(self, count):
        chunk = self._real.recv(count)
        if len(self._log['head']) < 64:
            self._log['head'] += chunk[:64 - len(self._log['head'])]
        self._log['received'] += len(chunk)
        if not chunk:
            self._log['eof'] = True
        return chunk

    def __getattr__(self, name):
        return getattr(self._real, name)


class AckCapture:
    """Proxy di socket.create_connection verso la porta 8000; tiene solo le intestazioni."""

    def __init__(self):
        self.connections = []
        self._original = None

    def __enter__(self):
        self._original = socket.create_connection
        original = self._original

        def connect(address, *args, **kwargs):
            real = original(address, *args, **kwargs)
            if address[1] != 8000:
                return real
            log = {'command': None, 'sent': 0, 'head': b'', 'received': 0, 'eof': False}
            self.connections.append(log)
            return _RecordingSocket(real, log)

        socket.create_connection = connect
        return self

    def __exit__(self, *args):
        socket.create_connection = self._original

    def set_acks(self):
        result = []
        for log in self.connections:
            if log['command'] not in WIRE_SETS:
                continue
            head = log['head']
            shape = {'command': WIRE_SETS[log['command']], 'request_bytes': log['sent'],
                     'received_bytes': log['received'], 'eof_seen': log['eof']}
            if len(head) >= 16:
                shape['words'] = list(struct.unpack_from('!4I', head))
                shape['payload_bytes'] = log['received'] - 16
                if log['received'] == 17:
                    shape['payload_is_7f'] = head[16:17] == b'\x7f'
            result.append(shape)
        return result


_SAFE_DROP = ('value', 'wire', 'blob', 'before', 'after', 'requested', 'revision', 'sha256', 'view', 'target', 'digest')


def safe(value, depth=0):
    """Riduce un esito di apply a flag e classi: niente valori, byte o revisioni."""
    if depth > 4:
        return None
    if isinstance(value, dict):
        out = {}
        for key, item in value.items():
            if not isinstance(key, str) or key.startswith('_') or any(word in key for word in _SAFE_DROP):
                continue
            reduced = safe(item, depth + 1)
            if reduced is not None:
                out[key] = reduced
        return out
    if isinstance(value, (list, tuple)):
        items = [safe(item, depth + 1) for item in value[:40]]
        return [item for item in items if item is not None]
    if isinstance(value, (bool, int, float, str)) or value is None:
        return value
    return None


class ApplySpy:
    """Avvolge Settings._guarded per conservare l'esito ridotto dell'apply (solo questo processo)."""

    def __init__(self):
        self.records = []
        self._original = None

    def __enter__(self):
        self._original = settings.Settings.__dict__['_guarded']
        original = self._original.__func__
        records = self.records

        def guarded(module, call, *, policy, unconfirmed):
            def observed():
                try:
                    result = call()
                except Exception as error:
                    records.append({'module': module.__name__, 'raised': type(error).__name__,
                                    'outcome': safe(getattr(error, 'outcome', None))})
                    raise
                records.append({'module': module.__name__, 'raised': None, 'outcome': safe(result)})
                return result
            return original(module, observed, policy=policy, unconfirmed=unconfirmed)

        settings.Settings._guarded = staticmethod(guarded)
        return self

    def __exit__(self, *args):
        settings.Settings._guarded = self._original


# ------------------------------------------------------------------ letture
def public_without_revision(group):
    return {key: value for key, value in group.items() if key != 'revision'} if group else None


def find(result, key):
    return next((group for group in result['groups'] if group['key'] == key), None)


def parity(sdk_result, native_result, key):
    """Confronto dei gruppi pubblici: solo esito e nomi dei campi diversi."""
    a, b = find(sdk_result, key), find(native_result, key)
    report = {'sdk_available': a is not None, 'native_available': b is not None,
              'unavailable_equal': sdk_result['unavailable'] == native_result['unavailable'],
              'errors_equal': sdk_result['errors'] == native_result['errors']}
    if a is None or b is None:
        report['equal'] = a is None and b is None
        return report
    fa = {field['key']: field for field in a['fields']}
    fb = {field['key']: field for field in b['fields']}
    report['different_fields'] = sorted(k for k in set(fa) | set(fb) if fa.get(k) != fb.get(k))
    report['constraints_equal'] = a.get('constraints') == b.get('constraints')
    report['title_equal'] = a.get('title') == b.get('title')
    report['equal'] = public_without_revision(a) == public_without_revision(b)
    others = [g['key'] for g in sdk_result['groups'] if g['key'] != key and public_without_revision(g) != public_without_revision(find(native_result, g['key']))]
    report['other_groups_different'] = others
    return report


def sdk_state(row, key, lens):
    """Stato interno SDK (campi con offset) e una seconda GET per la stabilita' dei byte."""
    with sd.session(row) as (lib, uid, first, count):
        control.signatures(lib)
        if lens > count:
            raise CheckStop('Obiettivo non disponibile sul percorso SDK.')
        channel = first + lens - 1
        state = control.group_state(lib, uid, key, channel)
        again = control.read_blob(lib, uid, key, channel)
    return state, again, channel


def sdk_raw(row, key, lens):
    with sd.session(row) as (lib, uid, first, count):
        control.signatures(lib)
        return control.read_blob(lib, uid, key, first + lens - 1)


def native_state(row, key, lens, *, firmware=False):
    with settings_session(row) as (lib, uid, first, count):
        if lens > count:
            raise CheckStop('Obiettivo non disponibile sul percorso nativo.')
        channel = first + lens - 1
        view = lib.read_blob(key, channel)
        wire = lib.blobs.get((key, channel))
        info = None
        if firmware:
            try:
                device = lib.diagnostics().device_info()
                info = {'firmware_version': device.get('firmware_version'), 'firmware_build_date': device.get('firmware_build_date'),
                        'model_reported': device.get('model')}
            except Exception as error:
                info = {'firmware_read_error': type(error).__name__}
    return view, wire, channel, info


def sdk_set(row, key, channel, blob):
    """Ripristino d'emergenza con l'SDK originale: NET_DVR_SetDVRConfig con il blob SDK salvato."""
    with sd.session(row) as (lib, uid, first, count):
        control.signatures(lib)
        buf = C.create_string_buffer(bytes(blob), len(blob))
        ok = bool(lib.NET_DVR_SetDVRConfig(uid, control.GROUPS[key][1], channel, buf, len(blob)))
        error = None if ok else int(lib.NET_DVR_GetLastError())
        after = control.read_blob(lib, uid, key, channel)
    return {'sdk_set_ok': ok, 'sdk_error': error, 'bytes_equal_backup': after == bytes(blob)}


# ------------------------------------------------------------------ piano della modifica
def extent(field):
    fmt = field['_format']
    if fmt == 'text':
        return 32
    if fmt == 'grid':
        return field['rows'] * 96
    if fmt == 'schedule':
        return 7 * 8 * field.get('_stride', 4)
    return {'B': 1, 'H': 2, 'I': 4, 'bitrate': 4}[fmt]


def step(field, state):
    """Un solo scalino verso un valore ammesso; None se il valore attuale non e' noto."""
    current = field['value']
    if field['_format'] == 'bitrate':
        limits = state['constraints'].get('sub' if field['key'].startswith('sub_') else 'main', {})
        resolution = next((f['value'] for f in state['fields'] if f['key'] == field['key'].split('_')[0] + '_resolution'), None)
        limit = limits.get(str(resolution))
        if not limit or type(current) is not int:
            return None
        ladder = [v for v in control.BITRATES if limit['min'] <= v <= limit['max']]
        lower = [v for v in ladder if v < current]
        higher = [v for v in ladder if v > current]
        return lower[-1] if lower else higher[0] if higher else None
    if 'options' in field:
        values = sorted(option['value'] for option in field['options'])
        if current not in values or len(values) < 2:
            return None
        index = values.index(current)
        return values[index + 1] if index + 1 < len(values) else values[index - 1]
    if type(current) is not int:
        return None
    if current + 1 <= field['max']:
        return current + 1
    if current - 1 >= field['min']:
        return current - 1
    return None


def plan(state, key):
    for name in FIELDS[key]:
        field = next((f for f in state['fields'] if f['key'] == name), None)
        if field is None:
            continue
        target = step(field, state)
        if target is None:
            continue
        raw = bytearray(state['_raw'])
        control.encode(raw, field, target)
        changed = bytearray(raw)
        control.encode(raw, field, field['value'])
        return {'field': field, 'target': target, 'roundtrip_exact': bytes(raw) == state['_raw'],
                'changed_raw': bytes(changed)}
    return None


def diff_offsets(a, b):
    if a is None or b is None or len(a) != len(b):
        return None
    return [index for index in range(len(a)) if a[index] != b[index]]


# ------------------------------------------------------------------ procedura
def native_save(row, key, lens, revision, changes):
    """La stessa richiesta "save" dell'interfaccia, sul percorso nativo privato."""
    with AckCapture() as capture, ApplySpy() as spy:
        try:
            saved = control.run(row, {'action': 'save', 'lens': lens, 'group': key, 'revision': revision, 'changes': changes},
                                _native_settings=True)
            result = {'returned': True, 'verified': bool(saved.get('verified')), 'message': saved.get('message')}
        except Exception as error:
            result = {'returned': False, 'verified': False, 'error_class': type(error).__name__, 'message': str(error)}
    result['set_acks'] = capture.set_acks()
    result['apply'] = spy.records
    return result


def write_backup(directory, name, key, lens, sdk_channel, native_channel, sdk_blob, wire_blob):
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime('%Y%m%d-%H%M%S')
    path = directory / f'{name}_{key}_{stamp}.bin'
    header = {'camera': name, 'group': key, 'lens': lens, 'sdk_channel': sdk_channel, 'native_channel': native_channel,
              'sdk_get': control.GROUPS[key][0], 'sdk_set': control.GROUPS[key][1],
              'sdk_bytes': len(sdk_blob), 'wire_bytes': len(wire_blob),
              'sdk_sha256': hashlib.sha256(sdk_blob).hexdigest(), 'wire_sha256': hashlib.sha256(wire_blob).hexdigest(),
              'created': datetime.now().isoformat(timespec='seconds')}
    with path.open('xb') as output:
        output.write(MAGIC + json.dumps(header).encode() + b'\n' + sdk_blob + wire_blob)
        output.flush()
        os.fsync(output.fileno())
    if read_backup(path)[1] != sdk_blob:
        raise CheckStop('Backup non rileggibile: nessuna scrittura.')
    return path


def read_backup(path):
    data = Path(path).read_bytes()
    if not data.startswith(MAGIC):
        raise SystemExit('File di backup non riconosciuto.')
    line_end = data.index(b'\n', len(MAGIC))
    header = json.loads(data[len(MAGIC):line_end])
    body = data[line_end + 1:]
    sdk_blob, wire_blob = body[:header['sdk_bytes']], body[header['sdk_bytes']:]
    if hashlib.sha256(sdk_blob).hexdigest() != header['sdk_sha256'] or hashlib.sha256(wire_blob).hexdigest() != header['wire_sha256']:
        raise SystemExit('Backup danneggiato.')
    return header, sdk_blob, wire_blob


def check(args, name, row):
    key, lens = args.group, args.lens
    report = {'camera': name, 'model': row.get('model', ''), 'group': key, 'lens': lens, 'dry_run': args.dry_run,
              'time': datetime.now().isoformat(timespec='seconds')}
    sdk0 = sdk_channel = None
    try:
        # a) letture SDK e native, confronto e backup prima di qualsiasi scrittura
        sdk1 = control.run(row, {'action': 'read', 'lens': lens}, _native_settings=False)
        nat1 = control.run(row, {'action': 'read', 'lens': lens}, _native_settings=True)
        report['read_parity'] = parity(sdk1, nat1, key)
        state, again, sdk_channel = sdk_state(row, key, lens)
        if state is None:
            report['result'] = 'group_unavailable_sdk'
            raise CheckStop('Gruppo non disponibile sul percorso SDK: nessuna scrittura.')
        view0, wire0, native_channel, info = native_state(row, key, lens, firmware=True)
        report.update(info or {})
        if wire0 is None:
            report['result'] = 'group_unavailable_native'
            raise CheckStop('Gruppo non disponibile sul percorso nativo: nessuna scrittura.')
        sdk0 = state['_raw']
        report['sdk_bytes_stable'] = again == sdk0
        report['native_view_equals_sdk_bytes'] = view0 == sdk0
        report['native_view_diff_count'] = len(diff_offsets(view0, sdk0) or [])
        report['channels_equal'] = sdk_channel == native_channel
        backup = write_backup(args.backup_dir, name, key, lens, sdk_channel, native_channel, sdk0, wire0)
        report['backup_file'] = backup.name
        native_group = find(nat1, key)
        revision = hashlib.sha256(wire0).hexdigest()
        report['native_revision_matches_read'] = bool(native_group) and native_group['revision'] == revision
        if not report['read_parity'].get('equal') or not report['sdk_bytes_stable'] or not report['native_revision_matches_read']:
            report['result'] = 'read_mismatch_no_write'
            raise CheckStop('Letture non coincidenti o instabili: nessuna scrittura.')
        change = plan(state, key)
        if change is None:
            report['result'] = 'no_safe_step'
            raise CheckStop('Nessun campo con uno scalino sicuro: nessuna scrittura.')
        field = change['field']
        report['field'] = field['key']
        report['restore_roundtrip_exact'] = change['roundtrip_exact']
        if not change['roundtrip_exact']:
            report['result'] = 'restore_not_exact_no_write'
            raise CheckStop('Il valore originale non ricodifica gli stessi byte: nessuna scrittura.')
        original, target = field['value'], change['target']
        native_field = next((f for f in native_group['fields'] if f['key'] == field['key']), None)
        if native_field is None or native_field['value'] != original:
            report['result'] = 'native_field_mismatch_no_write'
            raise CheckStop('Campo nativo diverso dalla lettura SDK: nessuna scrittura.')
        if args.dry_run:
            report['result'] = 'dry_run_ok'
            return report

        # b) una modifica col percorso nativo, stessa richiesta "save" dell'interfaccia
        report['write'] = {'started': True}
        report['write'] = write = native_save(row, key, lens, revision, {field['key']: target})
        # c) riletture native e SDK
        nat2 = control.run(row, {'action': 'read', 'lens': lens}, _native_settings=True)
        sdk_after = sdk_raw(row, key, lens)
        sdk2 = control.run(row, {'action': 'read', 'lens': lens}, _native_settings=False)
        g_nat, g_sdk = find(nat2, key), find(sdk2, key)
        value_nat = next((f['value'] for f in g_nat['fields'] if f['key'] == field['key']), None) if g_nat else None
        value_sdk = next((f['value'] for f in g_sdk['fields'] if f['key'] == field['key']), None) if g_sdk else None
        report['write_verified_native'] = value_nat == target
        report['write_verified_sdk'] = value_sdk == target
        report['after_write_parity'] = parity(sdk2, nat2, key)
        offsets = diff_offsets(sdk0, sdk_after)
        start, width = field['_offset'], extent(field)
        report['after_write_sdk_bytes_equal_expected'] = sdk_after == change['changed_raw']
        report['after_write_changed_outside_field'] = None if offsets is None else [o for o in offsets if not start <= o < start + width]
        if not write['returned']:
            # SET forse inviato senza conferma: niente nuovo SET nativo. Rilettura e, se serve, SDK.
            report['native_restore'] = {'attempted': False, 'reason': 'write_not_confirmed'}
        else:
            # d) ripristino col nativo dalla revisione appena riletta
            if g_nat is None:
                report['native_restore'] = {'attempted': False, 'reason': 'native_reread_unavailable'}
            elif value_nat == original:
                report['native_restore'] = {'attempted': False, 'reason': 'value_already_original'}
            else:
                report['native_restore'] = native_save(row, key, lens, g_nat['revision'], {field['key']: original})
                report['native_restore']['attempted'] = True
        final_sdk = sdk_raw(row, key, lens)
        _, final_wire, _, _ = native_state(row, key, lens)
        report['native_restore_bytes_equal_sdk'] = final_sdk == sdk0
        report['native_restore_wire_equal'] = final_wire == wire0
        report['native_restore_diff_offsets'] = diff_offsets(sdk0, final_sdk)
        # e) ripristino SDK se i byte non tornano
        report['sdk_restore_used'] = False
        if final_sdk != sdk0:
            report['sdk_restore_used'] = True
            report['sdk_restore'] = sdk_set(row, key, sdk_channel, sdk0)
            final_sdk = sdk_raw(row, key, lens)
            _, final_wire, _, _ = native_state(row, key, lens)
        report['final_sdk_bytes_equal_backup'] = final_sdk == sdk0
        report['final_wire_equal_backup'] = final_wire == wire0
        # f) la camera risponde ancora: lettura completa SDK uguale a quella iniziale
        sdk3 = control.run(row, {'action': 'read', 'lens': lens}, _native_settings=False)
        report['final_sdk_read_equal_initial'] = sdk3 == sdk1
        report['final_sdk_read_different_groups'] = [g['key'] for g in sdk1['groups'] if g != find(sdk3, g['key'])]
        report['result'] = 'restored' if report['final_sdk_bytes_equal_backup'] else 'NOT_RESTORED_STOP'
        return report
    except CheckStop as stop:
        report.setdefault('result', 'stopped')
        report['stop'] = str(stop)
        return report
    except Exception as error:
        report['result'] = 'error'
        report['error_class'] = type(error).__name__
        report['error'] = str(error)
        if 'write' in report and sdk0 is not None:
            # Errore dopo un SET: stato ignoto. Rilettura SDK e, se serve, ripristino SDK.
            try:
                current = sdk_raw(row, key, lens)
                report['after_error_sdk_bytes_equal_backup'] = current == sdk0
                if current != sdk0:
                    report['sdk_restore_used'] = True
                    report['sdk_restore'] = sdk_set(row, key, sdk_channel, sdk0)
                    report['final_sdk_bytes_equal_backup'] = report['sdk_restore']['bytes_equal_backup']
            except Exception as again_error:
                report['after_error_reread'] = type(again_error).__name__ + ': ' + str(again_error)
            if not report.get('after_error_sdk_bytes_equal_backup') and not report.get('final_sdk_bytes_equal_backup'):
                report['result'] = 'NOT_RESTORED_STOP'
        return report


def health(args, name, row):
    report = {'camera': name, 'group': args.group, 'lens': args.lens}
    try:
        report['sdk_read_ok'] = sdk_raw(row, args.group, args.lens) is not None
    except Exception as error:
        report['sdk_read_ok'] = False
        report['sdk_error'] = type(error).__name__ + ': ' + str(error)
    try:
        report['native_read_ok'] = native_state(row, args.group, args.lens)[1] is not None
    except Exception as error:
        report['native_read_ok'] = False
        report['native_error'] = type(error).__name__ + ': ' + str(error)
    return report


def restore_sdk(args, name, row):
    header, sdk_blob, _ = read_backup(args.backup)
    if header['camera'] != name:
        raise SystemExit('Il backup appartiene a un\'altra telecamera.')
    key = header['group']
    current = sdk_raw(row, key, header['lens'])
    report = {'camera': name, 'group': key, 'already_equal': current == sdk_blob}
    if current != sdk_blob and not args.dry_run:
        report.update(sdk_set(row, key, header['sdk_channel'], sdk_blob))
    return report


# ------------------------------------------------------------------ SET dell'SDK senza scrivere
ACK_SYNTHETIC = struct.pack('!4I', 16, 1, 1, 0)


class HoldingRelay:
    """Relè 127.0.0.1 -> telecamera:8000 per l'SDK originale.

    Inoltra solo login, logout e la GET del gruppo; ogni altro comando (SET compresi)
    viene trattenuto, registrato in memoria e riceve un ACK sintetico: non raggiunge
    mai la telecamera. Un pacchetto senza intestazione valida chiude la connessione.
    """

    def __init__(self, host, forward):
        import threading
        self.host, self.forward = host, frozenset(forward)
        self.lock = threading.Lock()
        self.forwarded, self.held = [], []
        self.listener = socket.socket()
        self.listener.bind(('127.0.0.1', 0))
        self.listener.listen(8)
        self.port = self.listener.getsockname()[1]
        threading.Thread(target=self._accept, daemon=True).start()

    def close(self):
        self.listener.close()

    def _accept(self):
        import threading
        while True:
            try:
                client, address = self.listener.accept()
            except OSError:
                return
            if address[0] != '127.0.0.1':
                client.close()
                continue
            threading.Thread(target=self._serve, args=(client,), daemon=True).start()

    @staticmethod
    def _exact(sock, count):
        data = bytearray()
        while len(data) < count:
            chunk = sock.recv(count - len(data))
            if not chunk:
                return None
            data.extend(chunk)
        return bytes(data)

    def _serve(self, client):
        import threading
        upstream = None

        def pump():
            try:
                while True:
                    chunk = upstream.recv(65536)
                    if not chunk:
                        break
                    client.sendall(chunk)
            except OSError:
                pass

        try:
            while True:
                head = self._exact(client, 16)
                if head is None:
                    break
                size, _, _, command = struct.unpack('!4I', head)
                if not 16 <= size <= 4 * 1024 ** 2:
                    break
                packet = head + (self._exact(client, size - 16) or b'')
                if command in self.forward:
                    if upstream is None:
                        upstream = socket.create_connection((self.host, 8000), timeout=10)
                        upstream.settimeout(None)
                        threading.Thread(target=pump, daemon=True).start()
                    with self.lock:
                        self.forwarded.append(command)
                    upstream.sendall(packet)
                else:
                    with self.lock:
                        self.held.append((command, packet))
                    client.sendall(ACK_SYNTHETIC)
        except OSError:
            pass
        finally:
            for sock in (upstream, client):
                if sock is not None:
                    try:
                        sock.close()
                    except OSError:
                        pass


def native_no_change_tail(key, channel, wire):
    """Coda (dopo l'intestazione) della SET nativa "senza modifiche" costruita come la apply."""
    if key == 'speaker':
        from localcamhub_app.cameras.hikvision import camera_native_audioout_volume_set as module
        return module.encode_request(bytes(32), channel, struct.pack('<I', 68) + wire[4:5] + bytes(63))[32:]
    if key == 'image':
        from localcamhub_app.cameras.hikvision import camera_native_ccdparamcfg as reader
        from localcamhub_app.cameras.hikvision import camera_native_ccdparamcfg_set as module
        return module.encode_request(bytes(32), channel, reader.sdk_view(wire), module.SIZE)[32:]
    if key in ('osd', 'motion'):
        from localcamhub_app.cameras.hikvision import camera_native_piccfg_set as module
        from localcamhub_app.cameras.hikvision import camera_native_piccfg_v30 as reader
        return module.encode_settings_request(bytes(32), channel, reader.sdk_view(wire))[32:]
    if key == 'encoding':
        from localcamhub_app.cameras.hikvision import camera_native_compresscfg_set as module
        return module.encode_request(bytes(32), channel, module.sdk_view(wire))[32:]
    from localcamhub_app.cameras.hikvision import camera_native_recordcfg_set as module
    return module.encode_request(bytes(32), channel, module.wire_to_abi(wire))[32:]


def sdk_capture(args, name, row):
    """L'SDK serializza la SET del blob SDK salvato; il relè la trattiene e la confronta col nativo."""
    header, sdk_blob, wire_blob = read_backup(args.backup)
    if header['camera'] != name:
        raise SystemExit('Il backup appartiene a un\'altra telecamera.')
    key, channel = header['group'], header['sdk_channel']
    report = {'camera': name, 'group': key, 'action': 'sdk-capture', 'camera_writes_forwarded': 0}
    lib = sd.library()
    control.signatures(lib)
    relay = HoldingRelay(row['host'], {0x10000, 0x10100, settings.GROUPS[key][0]})
    try:
        login = sd.Login()
        login.address = b'127.0.0.1'
        login.port = relay.port
        login.username = row['username'].encode('utf-8')
        login.password = row['password'].encode('utf-8')
        info = C.create_string_buffer(1024)
        uid = lib.NET_DVR_Login_V40(C.byref(login), info)
        report['login_ok'] = uid >= 0
        if uid < 0:
            report['sdk_error'] = int(lib.NET_DVR_GetLastError())
            return report
        try:
            current = control.read_blob(lib, uid, key, channel)
            report['sdk_get_equals_backup'] = current == sdk_blob
            if current != sdk_blob:
                report['result'] = 'state_changed_no_set'
                return report
            buf = C.create_string_buffer(sdk_blob, len(sdk_blob))
            report['sdk_set_returned'] = bool(lib.NET_DVR_SetDVRConfig(uid, control.GROUPS[key][1], channel, buf, len(sdk_blob)))
        finally:
            lib.NET_DVR_Logout(uid)
    finally:
        import time
        time.sleep(.5)
        relay.close()
    wire_set = settings.GROUPS[key][1]
    with relay.lock:
        held = [packet for command, packet in relay.held if command == wire_set]
        report['forwarded_commands'] = sorted({hex(c) for c in relay.forwarded})
        report['held_commands'] = sorted({hex(c) for c, _ in relay.held})
        report['camera_writes_forwarded'] = sum(1 for c in relay.forwarded if c not in (0x10000, 0x10100, settings.GROUPS[key][0]))
    report['sdk_set_packets'] = len(held)
    if len(held) == 1:
        packet = held[0]
        try:
            native = native_no_change_tail(key, channel, wire_blob)
        except ValueError as error:
            report['native_encode'] = 'policy: ' + str(error)
            native = None
        report['request_bytes_sdk'] = len(packet)
        report['header_channel_sdk'] = struct.unpack_from('!H', packet, 30)[0]
        if native is not None:
            report['native_encode'] = 'ok'
            report['request_bytes_native'] = 32 + len(native)
            report['tail_equal'] = packet[32:] == native
            offsets = diff_offsets(packet[32:], native)
            report['tail_diff_offsets'] = (offsets or [])[:32] if offsets is not None else 'length_differs'
    report['result'] = 'captured' if len(held) == 1 else 'no_single_set'
    return report


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split('\n')[0])
    parser.add_argument('action', choices=('check', 'health', 'restore-sdk', 'sdk-capture'))
    parser.add_argument('--ini', required=True)
    parser.add_argument('--camera', required=True)
    parser.add_argument('--group', choices=sorted(FIELDS))
    parser.add_argument('--lens', type=int, default=1)
    parser.add_argument('--backup-dir')
    parser.add_argument('--backup')
    parser.add_argument('--sdk-dir')
    parser.add_argument('--dry-run', action='store_true')
    args = parser.parse_args(argv)
    if args.action in ('check', 'health') and not args.group:
        parser.error('--group obbligatorio')
    if args.action == 'check' and not args.backup_dir:
        parser.error('--backup-dir obbligatorio (fuori dal repository)')
    if args.action in ('restore-sdk', 'sdk-capture') and not args.backup:
        parser.error('--backup obbligatorio')
    for path in (args.backup_dir, args.backup):
        if path and Path(path).resolve().is_relative_to(ROOT):
            parser.error('backup dentro il repository: usare una cartella esterna')
    setup_imports(args.sdk_dir)
    name, row = load_row(args.ini, args.camera)
    report = {'check': check, 'health': health, 'restore-sdk': restore_sdk, 'sdk-capture': sdk_capture}[args.action](args, name, row)
    text = json.dumps(report, ensure_ascii=False, sort_keys=True)
    print(text)
    if args.backup_dir:
        with (Path(args.backup_dir) / 'results.jsonl').open('a', encoding='utf-8') as log:
            log.write(text + '\n')
    return 0 if report.get('result') not in ('NOT_RESTORED_STOP', 'error') else 3


if __name__ == '__main__':
    raise SystemExit(main())
