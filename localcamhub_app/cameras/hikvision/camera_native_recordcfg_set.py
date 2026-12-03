# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Private native SET1005 (recording schedule) serializer and guarded writer.

Server save path compared with the original SDK on 2026-11-30
(tools/recordcfg_path_capture.py, test_native_recordcfg_path): for camera-shaped GET1004
replies (reserved bytes zero, intelligent type as the wire alias 9, as the C6N/H8c
samples) the request ``apply`` sends equals the SDK's (GetDVRConfig 1004, same change,
SetDVRConfig 1005) byte for byte on every schema field, channels 1 and 2. The two known
differences below remain (reserved bytes, type 6): ``SDK_COMPARED`` stays False for
other replies.
The serializer is derived from two measured facts only:
- the GET1004 normalization verified on real C6N/H8c samples (whole 508-byte
  ABI equal): the wire is the SDK structure with dwSize/DWORD/WORD fields in
  network byte order;
- the request framing measured for the other channel-tailed SETs (1003, 1041,
  3238): family 0x63000002, header channel BE16 at offset 30, tail BE32 channel
  followed by the body.
Reserved bytes and record-type codes are passed through unchanged by
``encode_payload`` (used by ``apply``), so that ``apply`` can restore the exact
original bytes. The original SDK does NOT do that: its SET1005 requests, captured
on 2026-11-27 by tools/recordcfg_sdk_capture.py on an owned loopback peer
(synthetic login and inputs, no camera), send record type 6 as the wire alias 9
and zero the reserved bytes 11+4*day, 41..43+8*slot and 507.
``encode_payload_sdk`` reproduces those requests byte for byte (see
test_native_recordcfg_contract). Owner decision of 2026-11-27: ``apply`` keeps
``encode_payload`` (pass-through, exact restoration); ``encode_payload_sdk`` is
reference evidence only and is not used for writes.

``apply`` is the only function that sends anything. It is reachable only with
the private keyword ``_allow_write=True``; no HTTP route or worker request
imports this module. It never loads the vendor SDK and never retries a SET.
"""
import hashlib
import re
import struct
from localcamhub_app.cameras.hikvision import camera_native as native
from localcamhub_app.cameras.hikvision import camera_native_settings as existing
from localcamhub_app.cameras.hikvision import camera_native_recordcfg_v30 as reader
from localcamhub_app.cameras.hikvision import camera_native_recordcfg_contract as contract
from localcamhub_app.cameras.sd_recordings import RecordingError

SDK_SET = 1005
WIRE_GET = 0x110020
WIRE_SET = 0x110021
FAMILY = 0x63000002
SIZE = 508
REQUEST_BYTES = 32 + 4 + SIZE
SDK_COMPARED = False
# Multi-byte fields whose byte order differs between SDK ABI and wire (GET-measured).
DWORD_OFFSETS = (4, 484, 488, 492)
WORD_OFFSETS = tuple(8 + day * 4 for day in range(7)) + (500,)
SCHEDULE = 36
STRIDE = 8
YES = frozenset((0, 1))
RECORD_TYPES = frozenset((0, 1, 2, 3, 4, 6, 13))
WIRE_ALIAS_TYPE = 9  # wire code that GET normalizes to SDK 6 (intelligent)
SDK_INTELLIGENT_TYPE = 6  # the original SDK sends it on SET as WIRE_ALIAS_TYPE (measured)
TYPE_OFFSETS = tuple(10 + 4 * day for day in range(7)) + tuple(40 + 8 * slot for slot in range(56))
RESERVED_OFFSETS = tuple(11 + 4 * day for day in range(7)) + tuple(
    41 + 8 * slot + k for slot in range(56) for k in range(3)) + (507,)
# Exactly the fields exposed by camera_control.schema('recording', ...).
FIELDS = {'enabled': (4, 'I', YES), 'audio': (497, 'B', YES),
          'stream': (498, 'B', frozenset((0, 1, 2, 3))),
          'post': (484, 'I', frozenset(range(7))), 'pre': (488, 'I', frozenset(range(8)))}
for _day in range(7):
    FIELDS['all_day_%d' % _day] = (8 + _day * 4, 'H', YES)
    FIELDS['type_%d' % _day] = (10 + _day * 4, 'B', RECORD_TYPES)
del _day
SLOT = re.compile(r'(\d{2}):(\d{2})-(\d{2}):(\d{2})/(\d{1,3})', re.ASCII)


class InputPolicyError(ValueError):
    """Outside the strict local serializer policy; no SDK error is inferred."""


class ChangeError(ValueError):
    """Invalid requested change; nothing was sent."""


class PhysicalWriteBlocked(PermissionError):
    """The private write opt-in was not given."""


class RecordWriteError(RecordingError):
    """Write outcome error; ``outcome`` describes what reached the camera."""
    def __init__(self, message, outcome):
        super().__init__(message)
        self.outcome = outcome


class WriteNotSent(RecordWriteError):
    """Failure before the SET was dispatched: the camera was not changed by us."""


class RevisionChanged(WriteNotSent):
    """The fresh GET differs from the revision the change was made on."""


class WriteRejected(RecordWriteError):
    """A complete negative ACK form was received for the single SET."""


class WriteUncertain(RecordWriteError):
    """The SET may or may not have been applied: re-read before any retry."""


class WriteNotVerified(RecordWriteError):
    """Positive ACK but the re-read differs; ``outcome['restore']`` reports the rollback."""


def verification_scope():
    return {'SDK_command': SDK_SET, 'wire_SET': hex(WIRE_SET), 'SDK_compared': SDK_COMPARED,
            'serializer_origin': 'inverse_of_measured_GET1004_byte_order_plus_other_SET_framing',
            'reserved_bytes': 'passed_through_unchanged_SDK_behavior_unknown',
            'type6_to_wire9_alias_on_SET': 'not_applied_SDK_behavior_unknown',
            'server_path_SDK_compared': 'camera_shaped_GET1004_replies_byte_identical_2026-11-30',
            'ACK_forms': contract.SCOPE, 'physical_application_verified': False,
            'full_SDK_contract_verified': False}


def encode_payload(abi, capacity=SIZE):
    """Serialize a little-endian SDK-ABI 508-byte structure to wire bytes."""
    if type(abi) is not bytes or len(abi) != SIZE or type(capacity) is not int:
        raise InputPolicyError('Exact 508-byte SDK structure required.')
    if struct.unpack_from('<I', abi)[0] != SIZE or capacity != SIZE:
        raise InputPolicyError('Unmeasured SDK structure size profile.')
    out = bytearray(abi)
    struct.pack_into('!I', out, 0, SIZE)
    for offset in DWORD_OFFSETS:
        struct.pack_into('!I', out, offset, struct.unpack_from('<I', abi, offset)[0])
    for offset in WORD_OFFSETS:
        struct.pack_into('!H', out, offset, struct.unpack_from('<H', abi, offset)[0])
    return bytes(out)


def encode_payload_sdk(abi, capacity=SIZE):
    """The original SDK's SET1005 body (measured 2026-11-27): encode_payload plus
    type 6 -> wire 9 and zeroed reserved bytes. Not used by ``apply``."""
    out = bytearray(encode_payload(abi, capacity))
    for offset in TYPE_OFFSETS:
        if out[offset] == SDK_INTELLIGENT_TYPE:
            out[offset] = WIRE_ALIAS_TYPE
    for offset in RESERVED_OFFSETS:
        out[offset] = 0
    return bytes(out)


def wire_to_abi(wire):
    """Exact inverse of encode_payload: byte order only, nothing normalized."""
    if type(wire) is not bytes or len(wire) != SIZE or struct.unpack_from('!I', wire)[0] != SIZE:
        raise InputPolicyError('Exact 508-byte wire structure required.')
    out = bytearray(wire)
    struct.pack_into('<I', out, 0, SIZE)
    for offset in DWORD_OFFSETS:
        struct.pack_into('<I', out, offset, struct.unpack_from('!I', wire, offset)[0])
    for offset in WORD_OFFSETS:
        struct.pack_into('<H', out, offset, struct.unpack_from('!H', wire, offset)[0])
    return bytes(out)


def encode_request(header, channel, abi, capacity=SIZE):
    """Return the full SET1005 request for an authenticated 32-byte header."""
    if type(header) is not bytes or len(header) != 32:
        raise InputPolicyError('Exact 32-byte header required.')
    if type(channel) is not int or not 1 <= channel <= 64:
        raise InputPolicyError('Channel outside 1..64.')
    body = encode_payload(abi, capacity)
    packet = bytearray(header)
    struct.pack_into('!II', packet, 0, REQUEST_BYTES, FAMILY)
    struct.pack_into('!I', packet, 12, WIRE_SET)
    struct.pack_into('!H', packet, 30, channel)
    return bytes(packet) + struct.pack('!I', channel) + body


def _scalar(abi, offset, fmt):
    return abi[offset] if fmt == 'B' else struct.unpack_from('<' + fmt, abi, offset)[0]


def _slots(abi):
    return [[tuple(abi[SCHEDULE + (day * 8 + part) * STRIDE:SCHEDULE + (day * 8 + part) * STRIDE + 5])
             for part in range(8)] for day in range(7)]


def schedule_text(abi):
    """Same text form as camera_control.decode for the 'schedule' field."""
    return [['%02d:%02d-%02d:%02d/%d' % slot for slot in day] for day in _slots(abi)]


def _parse_schedule(value, current):
    """Validate like camera_control.encode; an unlisted code (e.g. wire alias 9)
    is accepted only where that slot already holds it, so it is preserved."""
    if not isinstance(value, list) or len(value) != 7 or any(not isinstance(day, list) or len(day) != 8 for day in value):
        raise ChangeError('Orari non validi.')
    result = []
    for d, day in enumerate(value):
        ranges = [];parsed = []
        for i, part in enumerate(day):
            match = SLOT.fullmatch(part) if type(part) is str else None
            if not match:
                raise ChangeError('Usare HH:MM-HH:MM/tipo.')
            h, m, h2, m2, kind = map(int, match.groups())
            if kind not in RECORD_TYPES and kind != current[d][i][4]:
                raise ChangeError('Usare HH:MM-HH:MM/tipo.')
            start = h * 60 + m;end = h2 * 60 + m2
            if h > 23 or m > 59 or m2 > 59 or h2 > 24 or h2 == 24 and m2 or start > end or start == end and start != 0:
                raise ChangeError('Intervallo orario non valido.')
            if end > start:
                if any(start < b and end > a for a, b in ranges):
                    raise ChangeError('Gli intervalli dello stesso giorno si sovrappongono.')
                ranges.append((start, end))
            parsed.append((h, m, h2, m2, kind))
        result.append(parsed)
    return result


def prepare(original, changes):
    """Pure: return (target_abi, target_wire, changed_keys). No I/O."""
    reader.sdk_view(original)  # size/version guard shared with the measured reader
    abi = wire_to_abi(original)
    if not isinstance(changes, dict) or not 1 <= len(changes) <= 64:
        raise ChangeError('Nessuna modifica valida.')
    out = bytearray(abi);changed = []
    for key in sorted(changes):
        value = changes[key]
        if key == 'schedule':
            current = _slots(abi);parsed = _parse_schedule(value, current)
            if parsed == current:
                continue
            for d in range(7):
                for i in range(8):
                    pos = SCHEDULE + (d * 8 + i) * STRIDE
                    out[pos:pos + 5] = bytes(parsed[d][i])
            changed.append(key);continue
        if key not in FIELDS:
            raise ChangeError('Parametro non supportato.')
        offset, fmt, allowed = FIELDS[key]
        if type(value) is not int:
            raise ChangeError('Opzione non supportata dal modello.')
        if value == _scalar(abi, offset, fmt):
            continue  # an unlisted code already on the camera is kept, not rejected
        if value not in allowed:
            raise ChangeError('Opzione non supportata dal modello.')
        if fmt == 'B':
            out[offset] = value
        else:
            struct.pack_into('<' + fmt, out, offset, value)
        changed.append(key)
    target = bytes(out)
    return target, encode_payload(target), changed


def changes_from_view(original, before, after):
    """Adapter for camera_control.save_group's (current['_raw'], after) views.

    ``before`` must be the existing UI view of ``original``. Differences outside
    the exposed recording fields are refused instead of being silently dropped.
    """
    if before != existing.view('recording', original) or type(after) not in (bytes, bytearray) or len(after) != SIZE:
        raise RecordingError('Revisione dei parametri non valida: nessuna modifica eseguita.')
    after = bytes(after);allowed = bytearray(SIZE);changes = {}
    for key, (offset, fmt, _) in FIELDS.items():
        width = {'B': 1, 'H': 2, 'I': 4}[fmt];allowed[offset:offset + width] = b'\1' * width
        if after[offset:offset + width] != before[offset:offset + width]:
            changes[key] = _scalar(after, offset, fmt)
    for slot in range(56):
        pos = SCHEDULE + slot * STRIDE;allowed[pos:pos + 5] = b'\1' * 5
    if any(after[pos] != before[pos] for pos in range(SIZE) if not allowed[pos]):
        raise RecordingError('Modifica fuori dai campi di registrazione esposti: nessuna modifica eseguita.')
    if after[SCHEDULE:SCHEDULE + 56 * STRIDE] != before[SCHEDULE:SCHEDULE + 56 * STRIDE]:
        changes['schedule'] = schedule_text(after)
    return changes


def _flat(value, path=''):
    if isinstance(value, dict):
        for key, item in value.items():
            if not key.endswith('_wire_code'):
                yield from _flat(item, path + '.' + key if path else key)
    elif isinstance(value, list):
        for index, item in enumerate(value):
            yield from _flat(item, '%s[%d]' % (path, index))
    else:
        yield path, value


def mismatches(expected_wire, actual_wire):
    """Semantic field comparison through the measured GET normalization."""
    try:
        actual = dict(_flat(reader.decode(actual_wire)))
    except (reader.RecordConfigError, TypeError):
        return ['structure']
    expected = dict(_flat(reader.decode(expected_wire)))
    return sorted(key for key in expected if actual.get(key) != expected[key])


def _get(device, channel):
    return existing.Settings(device).read(WIRE_GET, struct.pack('!I', channel))


def _read_ack(wire):
    header = wire.read(16)
    size = struct.unpack_from('!I', header)[0]
    if not 16 < size <= contract.MAX_ACK_BYTES:
        return header
    return header + wire.read(size - 16)


def _send_once(device, packet):
    """Exactly one dispatch. Returns ('accepted'|'rejected', info) or raises."""
    dispatched = False
    try:
        with device.wire() as wire:
            dispatched = True
            wire.send(packet)
            frame = _read_ack(wire)
    except (native.NativeError, OSError):
        return ('uncertain' if dispatched else 'not_sent'), {'received_bytes': None}
    info = {'received_bytes': len(frame)}
    if len(frame) >= 16:
        info['status'], info['returned'] = struct.unpack_from('!II', frame, 8)
    try:
        result = contract.normalize_completion(frame)
    except contract.UnobservedCompletion:
        return 'uncertain', info
    info['origin'] = result['origin']
    return ('accepted' if result['accepted'] else 'rejected'), info


def _reread(device, channel):
    try:
        return _get(device, channel)
    except (RecordingError, native.NativeError, OSError):
        return None


def apply(device, channel, original, revision, changes, *, _allow_write=False):
    """Write recording settings natively, once, with revision and re-read checks.

    device: authorized camera_native.Session (command() and wire() yielding a
    camera_native.Wire). channel: 1..64. original: the 508 wire bytes of the
    last GET1004. revision: sha256 hex of ``original``. changes: dict keyed as
    camera_control.schema('recording') (enabled, audio, stream, post, pre,
    all_day_0..6, type_0..6, schedule). Returns an outcome dict on verified
    success; raises a RecordWriteError subclass with ``outcome`` otherwise.
    """
    if _allow_write is not True:
        raise PhysicalWriteBlocked('Scrittura nativa della registrazione non abilitata.')
    existing.group_channel('recording', channel)
    if type(original) is not bytes or type(revision) is not str or hashlib.sha256(original).hexdigest() != revision:
        raise RecordingError('Impostazioni da rileggere prima del salvataggio.')
    target_abi, target_wire, changed = prepare(original, changes)
    outcome = {'group': 'recording', 'channel': channel, 'changed_keys': changed, 'sent': False,
               'ack': None, 'verified': False, 'restore': None, 'revision_before': revision,
               'revision_after': None, 'SDK_compared': SDK_COMPARED}
    if not changed:
        outcome['verified'] = True;outcome['revision_after'] = revision
        return outcome
    header = device.command(WIRE_SET)[:32]
    packet = encode_request(header, channel, target_abi)
    restore_packet = encode_request(header, channel, wire_to_abi(original))
    if restore_packet[36:] != original:
        raise InputPolicyError('Restore payload would not reproduce the original bytes.')
    # 1) Fresh GET: refuse if anything changed since the caller's revision.
    try:
        actual = _get(device, channel)
    except (RecordingError, native.NativeError, OSError):
        raise WriteNotSent('Rilettura prima del salvataggio non riuscita: nessuna modifica inviata.', outcome) from None
    if actual != original:
        raise RevisionChanged('Impostazioni cambiate da un altro accesso. Rileggere prima di salvare.', outcome)
    # 2-4) One SET, never retried; only measured ACK forms count as confirmed.
    state, info = _send_once(device, packet)
    outcome['ack'] = dict(info, result=state);outcome['sent'] = state != 'not_sent'
    if state == 'not_sent':
        raise WriteNotSent('Collegamento non disponibile: nessuna modifica inviata.', outcome)
    if state == 'uncertain':
        raise WriteUncertain('Esito del salvataggio incerto: rileggere i valori prima di riprovare.', outcome)
    if state == 'rejected':
        raise WriteRejected('La telecamera ha rifiutato il salvataggio: rileggere i valori prima di riprovare.', outcome)
    # 5) Re-read and compare every decoded field with the expected structure.
    after = _reread(device, channel)
    if after is None:
        raise WriteUncertain('Salvataggio confermato ma rilettura non riuscita: rileggere prima di riprovare.', outcome)
    outcome['revision_after'] = hashlib.sha256(after).hexdigest()
    outcome['reread_identical_to_sent'] = after == target_wire
    wrong = mismatches(target_wire, after);outcome['mismatched_fields'] = wrong
    if not wrong:
        outcome['verified'] = True;outcome['_wire'] = after
        return outcome
    # 6) At most one restore of the original bytes, reported in the outcome.
    if after == original:
        outcome['restore'] = {'attempted': False, 'reason': 'camera_unchanged', 'restored': True}
        outcome['_wire'] = after
        raise WriteNotVerified('La telecamera non ha applicato i valori richiesti: valori originali invariati.', outcome)
    restore_state, restore_info = _send_once(device, restore_packet)
    restore = {'attempted': restore_state != 'not_sent', 'ack': dict(restore_info, result=restore_state),
               'reread': None, 'restored': False}
    if restore_state == 'accepted':
        final = _reread(device, channel)
        if final is None:
            restore['reread'] = 'failed'
        elif final == original:
            restore['reread'] = 'identical';restore['restored'] = True
        elif not mismatches(original, final):
            restore['reread'] = 'semantic_equal';restore['restored'] = True
        else:
            restore['reread'] = 'different'
        if final is not None:
            outcome['revision_after'] = hashlib.sha256(final).hexdigest();outcome['_wire'] = final
    outcome['restore'] = restore
    if restore['restored']:
        raise WriteNotVerified('La telecamera non ha applicato i valori richiesti: ripristinati i valori originali. Rileggere prima di riprovare.', outcome)
    raise WriteNotVerified('La telecamera non ha applicato i valori richiesti e il ripristino non e\' confermato: rileggere i valori prima di riprovare.', outcome)
