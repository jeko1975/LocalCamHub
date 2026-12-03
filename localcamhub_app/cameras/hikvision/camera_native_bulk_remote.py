# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Native long-connection (NET_DVR_StartRemoteConfig) GETs measured by tools/bulk_remote_capture.py.

Never selected by production HTTP or the worker; it does not load the vendor SDK.

Wire form measured from the original HCNetSDK V6.1.9.4 on a loopback fake peer with
synthetic data only (2026-11-27):

* one start request (wire command, family and header channel word of the layout; tail
  serialized from the start structure as the SDK does) on a dedicated connection;
* the 16-byte positive ACK (16, 1, 1, 0); a status-13 reply is SDK error 23;
* blocks with an 8-byte header (BE32 size including the header, BE32 kind): kind 1001
  carries BE32 count + items (count 1; several items only where the capture measured
  them back to back), kind 1000 with payload BE32 0 ends the list (SDK status 1000),
  kind 1002 is a failure (SDK status 1002). Anything else fails closed.

For the identifiers whose layout says ``delivery == 'getnext'`` (measured 2026-11-28)
the SDK ignores the caller's callback and runs the session in GetNext mode: the device
side is the same, the structures are the ones NET_DVR_GetNextRemoteConfig copies (status
1000 each, 1002 after the end block). There a block may carry up to ``max_count``
records of ``item_stride`` bytes (the structure size: the item, then bytes the SDK
ignores) when the capture measured it (the SDK refuses more than 128).

For ``delivery == 'reply'`` (GET_WORK_STATUS_V50, measured 2026-11-30) there are no
blocks: the reply to the start request (family 1, status 1) carries the whole status
structure in its body and the SDK delivers it as one data callback between the statuses
1001 and 1000. The SDK reads ``item_size`` body bytes; a shorter body reads as if padded
with zeros, a longer one is ignored after ``item_size`` (measured up to ``max_body``).

Each item is converted to the SDK structure the SDK hands to its data callback (raw
offset-based bytes: field names are not public). Items whose validated bytes hold a value
the SDK rejected, or of any other length, are refused. Nothing is retried; reads of
structures that may carry secrets need ``_allow_secret_bytes=True`` (checked first).
"""
import struct
from localcamhub_app.cameras.hikvision import camera_native_bulk_config as bulk

try:
    from localcamhub_app.cameras.hikvision.camera_native_bulk_remote_layouts import REMOTES
except ImportError:  # pragma: no cover - before the first capture
    REMOTES = {}

DATA, SUCCESS, FAILED = 1001, 1000, 1002
MAX_ITEMS = 10000
MAX_BYTES = 4 * 1024 ** 2


def _spec(number):
    spec = REMOTES.get(number)
    if spec is None:
        raise bulk.NotMeasured('Connessione lunga non misurata sull\'SDK: nessuna richiesta inviata.')
    return spec


def default_start(spec):
    """Start structure the capture used: dwSize, then zeros."""
    size = spec['in_size']
    return struct.pack('<I', size) + bytes(size - 4) if size >= 4 else b''


def start_tail(spec, start):
    """Request tail the SDK sends for the start structure ``start``."""
    if spec['in_size'] < 4:
        if start not in (None, b''):
            raise ValueError('Questo comando non ha una struttura di avvio.')
        return bytes.fromhex(spec['start_tail'])
    start = default_start(spec) if start is None else start
    if type(start) is not bytes or len(start) != spec['in_size'] or start[:4] != struct.pack('<I', spec['in_size']):
        raise ValueError('Struttura di avvio di dimensione non valida.')
    return bulk.apply(spec['start_serialize'], start, spec['start_tail_size'], spec.get('start_rules', ()))


def start_request(device, spec, start=None):
    packet = bytearray(device.command(spec['wire'], start_tail(spec, start)))
    struct.pack_into('!I', packet, 4, spec['family'])
    struct.pack_into('!H', packet, 30, spec['header_channel'])
    return bytes(packet)


def item_view(spec, item):
    """One wire item -> the SDK structure of the data callback (fail closed)."""
    if type(item) not in (bytes, bytearray) or len(item) != spec['item_size']:
        raise bulk.BulkConfigError('Elemento di lunghezza non verificata.', outcome='acknowledged')
    for offset, table in spec['validated'].items():
        if table[item[offset]] != '1':
            raise bulk.BulkConfigError('Elemento rifiutato dall\'SDK (valore non accettato).', outcome='acknowledged')
    return bulk.apply(spec['view'], bytes(item), spec['struct_size'], spec.get('view_rules', ()))


def items_of(spec, payload):
    """Items of one 1001 block in the measured forms."""
    if len(payload) < 4:
        raise bulk.BulkConfigError('Blocco dati non verificato.', outcome='acknowledged')
    count = struct.unpack_from('!I', payload)[0]
    size = spec['item_size']
    if count == 1 and len(payload) == 4 + size:
        return [item_view(spec, payload[4:])]
    limit = spec.get('max_count') or MAX_ITEMS
    stride = spec.get('item_stride') or size
    if spec.get('multi_item_block') and 1 <= count <= limit and len(payload) == 4 + count * stride:
        # Records of ``stride`` bytes: the item, then bytes the SDK ignores (measured).
        return [item_view(spec, payload[4 + k * stride:4 + k * stride + size]) for k in range(count)]
    raise bulk.BulkConfigError('Blocco dati non verificato.', outcome='acknowledged')


def reply_view(spec, body):
    """'reply' delivery: the start reply body -> the SDK structure (fail closed)."""
    if type(body) not in (bytes, bytearray) or len(body) > spec['max_body']:
        raise bulk.BulkConfigError('Risposta di lunghezza non verificata.', outcome='acknowledged')
    size = spec['item_size']
    return item_view(spec, bytes(body[:size]) + bytes(max(0, size - len(body))))


def read_list(device, number, start=None, *, max_items=1000, _allow_secret_bytes=False):
    """One long-connection GET: the list of SDK structures, as the SDK delivers them (data
    callback, or NET_DVR_GetNextRemoteConfig for the GetNext-mode identifiers). One start
    request, never retried; unmeasured replies fail closed."""
    spec = _spec(number)
    if bulk.secret_bearing(spec['name']) and _allow_secret_bytes is not True:
        raise bulk.OptInRequired('Struttura con possibili segreti: serve _allow_secret_bytes=True esplicito.')
    if type(max_items) is not int or not 1 <= max_items <= MAX_ITEMS:
        raise ValueError('Numero massimo di elementi non valido.')
    packet = start_request(device, spec, start)
    found, total = [], 0
    with device.wire() as wire:
        wire.send(packet)
        family, status, command, body = wire.frame()
        if spec.get('delivery') == 'reply':
            # A status-13 reply ends the session with status 1003 and no structure (measured).
            if (family, status, command) != (1, 1, 0):
                raise bulk.BulkConfigError('Risposta di avvio non verificata (stato SDK 1003).', outcome='acknowledged')
            return [reply_view(spec, body)]
        if status == bulk.STATUS_UNSUPPORTED and not body:
            raise bulk.BulkConfigError('Comando non supportato dalla telecamera (errore SDK 23).', outcome='acknowledged', sdk_error=23)
        if (family, status, command, body) != (1, 1, 0, b''):
            raise bulk.BulkConfigError('Conferma di avvio non verificata.', outcome='acknowledged')
        while True:
            kind, payload = wire.block()
            total += 8 + len(payload)
            if total > MAX_BYTES:
                raise bulk.BulkConfigError('Elenco oltre il limite.', outcome='acknowledged')
            if kind == SUCCESS and payload == bytes(4):
                return found
            if kind == FAILED:
                raise bulk.BulkConfigError('La telecamera ha segnalato un errore (stato SDK 1002).', outcome='acknowledged')
            if kind != DATA:
                raise bulk.BulkConfigError('Blocco non verificato.', outcome='acknowledged')
            found.extend(items_of(spec, payload))
            if len(found) > max_items:
                raise bulk.BulkConfigError('Troppi elementi.', outcome='acknowledged')
