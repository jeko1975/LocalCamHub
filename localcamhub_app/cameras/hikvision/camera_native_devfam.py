# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Private native stand-ins for device-family functions the owner's cameras do not declare.

Families face_db, vca_analytics and other_device of docs/sdk-api-inventory.json.
Never selected by production HTTP or the worker; it does not load the vendor SDK.

Every entry of camera_native_devfam_layouts was produced by
tools/devfam_functions_sdk_capture.py from the ORIGINAL HCNetSDK V6.1.9.4 talking to a
loopback fake peer with synthetic data only (2026-11-27), black-box:

* request: the integer arguments (four little-endian bytes each, in argument order)
  and the input structure bytes form a "virtual input"; the map from it to request
  header bytes 30:32 + tail was learned from index patterns and checked on random
  inputs and an all-0xFF input (tail, size, command word and family word compared;
  header bytes 24:30 and the auth word are bench-specific and never compared);
* integers the SDK range-checks were probed (``int_limits``) and placed from three
  accepted values;
* read replies: exactly one body length is accepted (error 6 below, 43 above), the
  reply -> output-structure map was learned and checked the same way; output bytes
  the SDK never writes (``untouched``) are returned as zero here;
* the SDK result for an empty positive reply, header status 13 and status 0.

Only functions whose request (and, for reads, reply) checks all matched are in the
layouts table. This does NOT establish field meaning, camera-side validation or any
physical effect: no device of these families exists to verify them.

Access classes (checked before any other argument): ``read`` needs nothing,
``write`` needs ``_allow_write=True``, ``destructive`` needs
``_allow_destructive=True``. No request is ever retried; for writes only the exact
positive ACK (status 1, no payload) counts as accepted, anything else after the send
is "uncertain: re-read before retrying".
"""
import ipaddress
import struct

from localcamhub_app.cameras.hikvision import camera_native as native
from localcamhub_app.cameras.sd_recordings import RecordingError

try:
    from localcamhub_app.cameras.hikvision.camera_native_devfam_layouts import FUNCTIONS
except ImportError:  # pragma: no cover - only before the first capture
    FUNCTIONS = {}

FAMILY = 0x63000000
FIND_SUCCESS, FIND_NO_FILE, FIND_IS_FINDING, FIND_NO_MORE, FIND_EXCEPTION = 1000, 1001, 1002, 1003, 1004
SDK_COMPARED = True  # serialization and reply decoding compared on the loopback bench only


class DevfamError(RecordingError):
    """``outcome``: not_sent, uncertain, acknowledged (the device answered)."""
    def __init__(self, message, *, outcome='not_sent', sdk_error=None):
        super().__init__(message)
        self.outcome = outcome
        self.sdk_error = sdk_error


class NotMeasured(DevfamError):
    """No measured wire form for this function or argument: refused before any I/O."""


class CommandNotSent(DevfamError):
    pass


class CommandUncertain(DevfamError):
    def __init__(self, message):
        super().__init__(message, outcome='uncertain')


class OptInRequired(PermissionError):
    pass


def _sources(origin, step, length):
    return [origin + step * offset for offset in range(length)]


def apply_segments(segments, source, size, rules=(), strings=()):
    """Rebuild bytes from measured segments (same segment format as the maintenance
    learner): (start, length, 'w', origin, step) copies input bytes, 'c' writes the
    constant ``origin``, 'v4' / 'v6' write four / sixteen input bytes as NUL-padded IPv4
    / IPv6 text. Rules (start, length, origin, step, value_hex): when every input byte
    feeding that copy is zero the SDK writes ``value`` instead. ``strings`` (start,
    length): output ranges the SDK copies as NUL-terminated text (zeros after the first
    NUL)."""
    out = bytearray(size)
    for start, length, kind, origin, step in segments:
        if kind == 'c':
            out[start:start + length] = bytes((origin,)) * length
        elif kind == 'v4':
            text = '.'.join(str(source[k]) for k in _sources(origin, step, 4)).encode('ascii')
            out[start:start + length] = text.ljust(length, b'\0')[:length]
        elif kind == 'v6':
            text = str(ipaddress.IPv6Address(bytes(source[origin:origin + 16]))).encode('ascii')
            out[start:start + length] = text.ljust(length, b'\0')[:length]
        elif kind == 'w':
            out[start:start + length] = bytes(source[k] for k in _sources(origin, step, length))
        else:
            raise NotMeasured('Segmento non misurato.')
    for start, length, origin, step, value in rules:
        if not any(source[k] for k in _sources(origin, step, length)):
            out[start:start + length] = bytes.fromhex(value)
    for start, length in strings:
        end = out.find(b'\0', start, start + length)
        if end >= 0:
            out[end:start + length] = bytes(start + length - end)
    return bytes(out)


def apply_bits(out, source, bits, rule):
    """Byte -> bit packing measured on the bench: (output byte, bit, input byte) entries;
    rule 'eq1' sets the bit when the input byte equals 1 ('odd': low bit, 'nonzero')."""
    test = {'eq1': lambda v: v == 1, 'odd': lambda v: v & 1, 'nonzero': lambda v: v != 0}.get(rule)
    if test is None:
        raise NotMeasured('Regola dei bit non misurata.')
    out = bytearray(out)
    for position, bit, origin in bits:
        if test(source[origin]):
            out[position] |= 1 << bit
    return bytes(out)


def union_case(union, source):
    """Measured union selected by input bytes (little endian ``selector`` offsets): None
    for selector values outside ``values`` (the default map holds), the learned case for a
    measured value, NotMeasured for a listed value whose map was not learned."""
    value = int.from_bytes(bytes(source[k] for k in union['selector']), 'little')
    if value not in union['values']:
        return None
    case = union['cases'].get(value)
    if case is None:
        raise NotMeasured("Caso %d dell'unione non misurato: nessun invio." % value)
    return case


def apply_grid(out, source, grid):
    """Byte grid -> bit grid measured on the bench: output byte ``output + j`` is the OR of
    input byte ``input + 8 j + i`` shifted left by i (i = 0..7), low eight bits kept."""
    out = bytearray(out); start, at = grid['input'], grid['output']
    for j in range(grid['length'] // 8):
        value = 0
        for i in range(8):
            value |= source[start + 8 * j + i] << i
        out[at + j] = value & 0xFF
    return bytes(out)


def released(request, source):
    """Virtual-input offsets that a grid case frees from the ``fixed`` check."""
    union = request.get('union')
    case = union_case(union, source) if union else None
    grid = (case or {}).get('grid')
    return range(grid['input'], grid['input'] + grid['length']) if grid else range(0)


def build(request, source):
    """Header bytes 30:32 + tail for a virtual input (segments, union case, grid, bits;
    the volatile tick field is written by request_bytes)."""
    layout = request
    if request.get('union'):
        layout = union_case(request['union'], source) or request
    out = apply_segments(layout['segments'], source, request['out_size'], layout['rules'], layout.get('strings', ()))
    if layout.get('grid'):
        out = apply_grid(out, source, layout['grid'])
    if request.get('bits'):
        out = apply_bits(out, source, request['bits']['map'], request['bits']['rule'])
    return out


def spec(name):
    found = FUNCTIONS.get(name)
    if found is None:
        raise NotMeasured('Funzione %s non misurata sull\'SDK: nessun invio.' % name)
    return found


def measured(name):
    return name in FUNCTIONS


def guard(item, allow_write, allow_destructive):
    """Opt-in check by access class; runs before any other argument is looked at."""
    access = item['access']
    if access == 'write' and allow_write is not True:
        raise OptInRequired('Scrittura: serve _allow_write=True esplicito.')
    if access == 'destructive' and allow_destructive is not True:
        raise OptInRequired('Operazione distruttiva: serve _allow_destructive=True esplicito.')


def _integer(item, arg, value):
    name = arg['name']
    if type(value) is not int or not 0 <= value <= 0xFFFFFFFF:
        raise ValueError('Valore non valido per %s.' % name)
    limit = item.get('int_limits', {}).get(name)
    if limit is not None and not limit[0] <= value <= limit[1]:
        # The SDK refuses these values locally (error 17) or would alias them.
        raise ValueError('Valore fuori dall\'intervallo misurato per %s.' % name)
    return struct.pack('<I', value)


def virtual_input(item, values, structure=None):
    """The measured virtual input: integer arguments (LE32) then the input structure."""
    data = bytearray(); names = set()
    for arg in item['args']:
        if arg['kind'] == 'int':
            if arg['name'] not in values:
                raise ValueError('Argomento mancante: %s.' % arg['name'])
            data += _integer(item, arg, values[arg['name']]); names.add(arg['name'])
        elif arg['kind'] == 'in':
            if type(structure) is not bytes or len(structure) != arg['size']:
                raise ValueError('Struttura %s: servono esattamente %d byte.' % (arg['name'], arg['size']))
            data += structure
    unknown = set(values) - names
    if unknown:
        raise ValueError('Argomenti non previsti: %s.' % ', '.join(sorted(unknown)))
    if structure is not None and not any(arg['kind'] == 'in' for arg in item['args']):
        raise ValueError('Questa funzione non accetta una struttura.')
    free = released(item['request'], data)
    for offset, byte in item.get('fixed', {}).items():
        if data[offset] != byte and offset not in free:
            # Pointer fields and checked size words: only the measured value is supported.
            raise NotMeasured('Byte %d della struttura diverso dal valore misurato.' % offset)
    for offset, allowed in item.get('byte_limits', {}).items():
        if data[offset] not in allowed:
            # The SDK refuses these values locally (error 17).
            raise ValueError('Byte %d della struttura fuori dai valori accettati dall\'SDK.' % offset)
    return bytes(data)


def request_bytes(item, values, structure=None):
    """(header bytes 30:32, tail) exactly as the SDK serialized them on the bench."""
    request = item['request']
    source = virtual_input(item, values, structure)
    out = bytearray(build(request, source))
    for start, length in request.get('volatile', ()):
        # The SDK writes its client tick count (milliseconds, big endian) here; it differs
        # on every call and is excluded from the bench comparison.
        out[start:start + length] = struct.pack('!I', client_tick())[:length]
    return bytes(out[:2]), bytes(out[2:])


def client_tick():
    """Milliseconds since boot (GetTickCount on Windows, as the bench showed)."""
    import sys
    import time
    if sys.platform == 'win32':
        import ctypes
        return ctypes.windll.kernel32.GetTickCount() & 0xFFFFFFFF
    return int(time.monotonic() * 1000) & 0xFFFFFFFF


def request(device, name, values, structure=None):
    item = spec(name)
    bytes30, tail = request_bytes(item, values, structure)
    packet = bytearray(device.command(item['wire'], tail))
    struct.pack_into('!I', packet, 4, item['wire_family'])
    packet[30:32] = bytes30
    return bytes(packet)


def header_bytes(kind, size):
    if kind == 'u32':
        return struct.pack('!I', size)
    if kind == 'u16':
        return struct.pack('!H', size) + b'\0\0'
    return b''


def view(name, body):
    """Reply body -> the output structure bytes the SDK writes (untouched bytes zero)."""
    item = spec(name); reply = item.get('reply')
    if reply is None:
        raise NotMeasured('Risposta di %s non misurata.' % name)
    if type(body) not in (bytes, bytearray):
        raise ValueError('Risposta non valida.')
    body = bytes(body)
    if len(body) > reply['wire_size']:
        raise DevfamError('Risposta piu\' lunga della struttura (errore SDK 43).', outcome='acknowledged', sdk_error=43)
    if len(body) < reply['wire_size']:
        if reply.get('empty_accepted' if not body else 'shorter_accepted'):
            # The SDK returns TRUE and fills the structure partially; that mapping is not
            # measured, so the native side fails closed instead of guessing.
            raise DevfamError('Risposta parziale accettata dall\'SDK ma non misurata.', outcome='acknowledged')
        raise DevfamError('Risposta piu\' corta della struttura (errore SDK 6).', outcome='acknowledged', sdk_error=6)
    prefix = header_bytes(reply['header'], reply['wire_size'])
    if body[:len(prefix)] != prefix:
        raise DevfamError('Formato della risposta non riconosciuto (errore SDK 6).', outcome='acknowledged', sdk_error=6)
    return apply_segments(reply['view'], body, reply['out_size'], reply['rules'])


def _send_once(device, packet):
    stage = 'connect'
    try:
        with device.wire() as wire:
            stage = 'send'
            wire.send(packet)
            stage = 'reply'
            return wire.frame()
    except native.NativeError:
        if stage == 'connect':
            raise CommandNotSent('Collegamento non riuscito: nessun comando inviato.') from None
        raise CommandUncertain('Esito incerto: rileggere prima di riprovare.') from None


def _status_error(item, status):
    """SDK error measured for a payload-free reply with this header status, or None."""
    replies = item.get('replies', {})
    if status == 13:
        return replies.get('status13')
    if status == 0:
        return replies.get('status0')
    return None


def call(device, name, values=None, structure=None, *, _allow_write=False, _allow_destructive=False):
    """One exchange in the measured form. Returns the output structure bytes (reads),
    ``{'acknowledged': True}`` (writes/controls) or ``{'opened': True}`` (searches)."""
    item = spec(name)
    guard(item, _allow_write, _allow_destructive)
    packet = request(device, name, dict(values or {}), structure)
    reading = item['kind'] in ('get', 'call')
    try:
        _family, status, _returned, body = _send_once(device, packet)
    except CommandUncertain:
        if reading:
            raise DevfamError('Lettura non completata.', outcome='uncertain') from None
        raise
    if status != 1:
        error = _status_error(item, status)
        if reading or item['kind'] == 'open' or (status == 13 and error is not None):
            raise DevfamError('Richiesta rifiutata dalla telecamera (stato %d).' % status, outcome='acknowledged', sdk_error=error)
        # A write answered with another status: the SDK returns FALSE (error below when
        # measured) but what the device applied is unknown.
        uncertain = CommandUncertain('Conferma non misurata: rileggere prima di riprovare.')
        uncertain.sdk_error = error
        raise uncertain
    if reading:
        return view(name, body)
    if body:
        raise CommandUncertain('Conferma non misurata: rileggere prima di riprovare.')
    if item['kind'] == 'open':
        return {'opened': True, 'results_decoded': False}
    return {'acknowledged': True, 'device_state_verified': False}


PASSIVE_REQUESTS = frozenset({'NET_DVR_PreviewRequest', 'NET_DVR_PlaybackRequest:1', 'NET_DVR_PlaybackRequest:2'})
PASSIVE_REPLY_ERRORS = {0: 9, 2: 2, 13: 23}


def passive_request(device, name, values=None, structure=None, *, _allow_control=False):
    """PreviewRequest / PlaybackRequest as measured on the bench (tools/rest_functions_sdk_capture.py
    section 'passive_requests'): one request; on the empty positive ACK the SDK returns TRUE,
    resets the connection at once, opens no socket and delivers no media. Its only output is
    the request token, the client tick count of the request (written by PreviewRequest at
    offset 148 of its first output buffer, by PlaybackRequest at offset 252 of the caller's
    request structure, little endian): returned here as ``token``. Body -> 43, status
    0/2/13 -> 9/2/23, closed -> 9; nothing is retried."""
    if _allow_control is not True:  # checked before any other argument
        raise OptInRequired('Richiesta di flusso al dispositivo: serve _allow_control=True esplicito.')
    if name not in PASSIVE_REQUESTS:
        raise NotMeasured('Richiesta passiva %s non misurata.' % name)
    item = spec(name)
    packet = request(device, name, dict(values or {}), structure)
    start = 30 + item['request']['volatile'][0][0]
    token = struct.unpack_from('!I', packet, start)[0]
    stage = 'connect'
    try:
        with device.wire() as wire:
            stage = 'send'; wire.send(packet)
            stage = 'reply'; _family, status, _returned, body = wire.frame()
    except native.NativeError:
        if stage == 'connect':
            raise CommandNotSent('Collegamento non riuscito: nessun comando inviato.') from None
        raise DevfamError('Connessione chiusa prima della risposta (errore SDK 9).', outcome='uncertain', sdk_error=9) from None
    if status == 1 and not body:
        return {'accepted': True, 'token': token}
    if status == 1:
        raise DevfamError('Risposta con dati non accettata dall\'SDK (errore 43).', outcome='acknowledged', sdk_error=43)
    if status in PASSIVE_REPLY_ERRORS:
        raise DevfamError('Richiesta rifiutata dal dispositivo (stato %d).' % status, outcome='acknowledged',
                          sdk_error=PASSIVE_REPLY_ERRORS[status])
    raise CommandUncertain('Risposta non misurata: verificare prima di riprovare.')


def entry_view(name, entry):
    """One search result entry -> the output structure the SDK's FindNext call writes."""
    item = spec(name); find = item.get('find')
    if find is None:
        raise NotMeasured('Risultati di %s non misurati.' % name)
    prefix = header_bytes(find['header'], find['entry_size'])
    if type(entry) is not bytes or len(entry) != find['entry_size'] or entry[:len(prefix)] != prefix:
        raise DevfamError('Risultato di ricerca non riconosciuto.', outcome='acknowledged')
    return apply_segments(find['view'], entry, find['out_size'], find['rules'])


MAX_SEARCH_BYTES = 4 * 1024 ** 2


def search(device, name, values=None, structure=None):
    """Open a search in the measured form and return every result entry decoded as the
    SDK's FindNext call would (state 1000 per entry, then 1003; no entries -> 1001).

    Reply shape measured on the bench: positive ACK, block 25 (begin), block 27 with a
    BE32 count and the entries, block 26 (end). Anything else fails closed.
    """
    item = spec(name)
    guard(item, False, False)
    if item['kind'] != 'open' or 'find' not in item:
        raise NotMeasured('Ricerca %s senza risultati misurati.' % name)
    find = item['find']
    packet = request(device, name, dict(values or {}), structure)
    entries = []; total = 0; begun = False
    try:
        with device.wire() as wire:
            wire.send(packet)
            _family, status, _returned, body = wire.frame()
            if status != 1 or body:
                error = _status_error(item, status)
                raise DevfamError('Ricerca rifiutata dalla telecamera (stato %d).' % status, outcome='acknowledged', sdk_error=error)
            while True:
                kind, payload = wire.block(); total += 8 + len(payload)
                if total > MAX_SEARCH_BYTES:
                    raise DevfamError('Troppi risultati.', outcome='acknowledged')
                if kind == 25 and not payload and not begun:
                    begun = True; continue
                if kind == 26 and not payload and begun:
                    break
                if kind != 27 or not begun or len(payload) < 4:
                    raise DevfamError('Elenco dei risultati non riconosciuto.', outcome='acknowledged')
                count = struct.unpack_from('!I', payload)[0]; size = find['entry_size']
                if len(payload) != 4 + count * size:
                    raise DevfamError('Elenco dei risultati non riconosciuto.', outcome='acknowledged')
                entries.extend(entry_view(name, payload[4 + k * size:4 + (k + 1) * size]) for k in range(count))
    except native.NativeError:
        raise DevfamError('Ricerca non completata.', outcome='uncertain') from None
    return {'state': FIND_SUCCESS if entries else FIND_NO_FILE, 'entries': entries}


def coverage():
    """name -> short evidence text for every measured function."""
    return {name: '%s %s, wire %#x' % (item['family'], item['kind'], item['wire']) for name, item in sorted(FUNCTIONS.items())}
