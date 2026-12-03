# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Private SET1068 serializer observed on a synthetic SDK peer, plus a guarded sender.

This mapping comes from SET1068 packets, not the inverse of a GET view.
The caller-provided header is an opaque synthetic carrier, not authenticated
session equivalence. No input is declared safe to apply to hardware.

`apply` is the only physical path. It stays blocked unless the private Python
argument `_allow_write=True` is passed explicitly; no HTTP route or worker
request field reaches it. Each call sends at most one SET (plus at most one
restore SET after a confirmed positive ACK whose reread does not match) and
never retries. Hardware effects are not verified by this module.
"""
import hashlib
import socket
import struct
import time
from localcamhub_app.cameras.sd_recordings import RecordingError

SIZE = 152
SDK_SET = 1068
WIRE_SET = 0x111095
WIRE_GET = 0x111096
DWORD_OFFSETS = (0, 16, 32, 36, 40, 88, 92, 96, 100, 136, 140)
ZERO_RANGES = ((14, 16), (30, 32), (86, 88), (104, 108))
# Channel word (BE16 at 30:32): -1, 0, 1, 64 from the serializer capture; every lChannel
# 1..64 is copied there unchanged with the same tail (1, 2, 3, 4, 13, 33 measured,
# test_ccdparamcfg_channel_sdk_fixtures.json).
OBSERVED_CHANNELS = (-1, 0) + tuple(range(1, 65))

# Documented NET_DVR_CAMERAPARAMCFG extents compared with the SDK on GET1067
# (75 including dwSize). Only these may be changed; reserved bytes never.
DWORD_FIELDS = (16, 32, 36, 88, 92, 96, 100, 136, 140)
BYTE_FIELDS = tuple(range(4, 14)) + (20, 21, 22, 28, 29, 44, 45, 52, 53, 54, 55) + \
    tuple(range(72, 86)) + tuple(range(108, 114)) + tuple(range(116, 136)) + tuple(range(148, 152))
FIELD_WIDTH = {**{offset: 1 for offset in BYTE_FIELDS}, **{offset: 4 for offset in DWORD_FIELDS}}
# Largest measured completion is 24 declared bytes; anything bigger is unmeasured.
MAX_ACK_BYTES = 64


class InputPolicyError(ValueError):
    """Local subset restriction; carries no inferred SDK error."""


class ObservedInputSizeRejected(InputPolicyError):
    """Only declared151/capacity152 was observed rejected before emission."""
    observed_SDK_error = 17


class PhysicalWriteBlocked(RuntimeError):
    """Physical SET requires the explicit private `_allow_write=True` argument."""


class WriteRefused(RecordingError):
    """Nothing was sent: the revision check or connection failed first."""
    def __init__(self, message, outcome):
        super().__init__(message)
        self.outcome = outcome


class WriteOutcomeError(RecordingError):
    """A SET was (or may have been) sent and did not end verified."""
    def __init__(self, message, outcome):
        super().__init__(message)
        self.outcome = outcome


def encode_payload(raw, capacity=SIZE):
    if not isinstance(raw, (bytes, bytearray)) or len(raw) != SIZE:
        raise InputPolicyError('Unobserved input allocation.')
    if type(capacity) is not int:
        raise InputPolicyError('Unobserved capacity type.')
    declared = struct.unpack_from('<I', raw)[0]
    if (declared, capacity) == (151, 152):
        raise ObservedInputSizeRejected('Observed size rejection.')
    if declared != SIZE or capacity not in (151, 152):
        raise InputPolicyError('Unobserved size/capacity profile.')
    out = bytearray(raw)
    for offset in DWORD_OFFSETS:
        struct.pack_into('!I', out, offset, struct.unpack_from('<I', raw, offset)[0])
    for start, end in ZERO_RANGES:
        out[start:end] = bytes(end - start)
    return bytes(out)


def encode_request(header, channel, raw, capacity=SIZE, *, channel_tail=False):
    """``channel_tail``: the form of a login with IMAGE_LOGIN_GATE set (camera_native_ccdparamcfg):
    BE32 channel, then the first 148 bytes of the usual payload; same 184-byte request."""
    if not isinstance(header, (bytes, bytearray)) or len(header) != 32:
        raise InputPolicyError('Unobserved header carrier.')
    if type(channel) is not int or channel not in OBSERVED_CHANNELS:
        raise InputPolicyError('Channel outside observed local subset.')
    out = bytearray(header)
    struct.pack_into('!I', out, 0, 32 + SIZE)
    struct.pack_into('!I', out, 4, 0x63000002)
    struct.pack_into('!I', out, 12, WIRE_SET)
    struct.pack_into('!H', out, 30, channel & 0xffff)
    payload = encode_payload(raw, capacity)
    if channel_tail:
        if type(channel) is not int or not 1 <= channel <= 64:
            raise InputPolicyError('Channel outside the measured channel-tail form.')
        payload = struct.pack('!I', channel) + payload[:-4]
    return bytes(out) + payload


def _extent(abi, offset):
    if FIELD_WIDTH[offset] == 4:
        return struct.unpack_from('<I', abi, offset)[0]
    return abi[offset]


def _changed(before, after, offsets):
    return [offset for offset in offsets if _extent(before, offset) != _extent(after, offset)]


def _validate(device, channel, blob, revision, changes):
    if not isinstance(blob, (bytes, bytearray)) or len(blob) != SIZE or struct.unpack_from('!I', blob)[0] != SIZE:
        raise InputPolicyError('Blob GET1067 non compatibile: nessuna modifica eseguita.')
    blob = bytes(blob)
    if type(revision) is not str or revision != hashlib.sha256(blob).hexdigest():
        raise InputPolicyError('Revisione non corrispondente al blob letto: nessuna modifica eseguita.')
    # GET1067/SET1068 carry the lens in the header channel word (as the SDK sends them):
    # every lens of the session can be reread and written.
    first = getattr(device, 'first', None); count = getattr(device, 'count', None)
    if type(channel) is not int or channel not in OBSERVED_CHANNELS or not 1 <= channel <= 64 or             type(first) is not int or type(count) is not int or not first <= channel < first + count:
        raise InputPolicyError('Obiettivo non verificato per la scrittura nativa: nessuna modifica eseguita.')
    if not isinstance(changes, dict) or not 1 <= len(changes) <= len(FIELD_WIDTH):
        raise InputPolicyError('Nessuna modifica valida.')
    from localcamhub_app.cameras.hikvision import camera_native_ccdparamcfg as reader
    before = reader.sdk_view(blob)
    after = bytearray(before)
    for offset, value in changes.items():
        if type(offset) is not int or offset not in FIELD_WIDTH:
            raise InputPolicyError('Campo non documentato o riservato: nessuna modifica eseguita.')
        width = FIELD_WIDTH[offset]
        if type(value) is not int or not 0 <= value < 1 << (8 * width):
            raise InputPolicyError('Valore fuori dal campo: nessuna modifica eseguita.')
        if width == 4:
            struct.pack_into('<I', after, offset, value)
        else:
            after[offset] = value
    requested = sorted(changes)
    if not _changed(before, after, requested):
        raise InputPolicyError('Nessuna modifica rispetto ai valori letti.')
    return blob, before, bytes(after), requested


def _get(device, channel):
    from localcamhub_app.cameras.hikvision import camera_native_ccdparamcfg as reader
    if channel == getattr(device, 'first', None) and not reader.channel_tail_form(device):
        # First lens: the read path verified on the cameras (channel word 0).
        from localcamhub_app.cameras.hikvision import camera_native_settings as settings
        return settings.Settings(device).read(WIRE_GET, b'')
    from localcamhub_app.cameras.hikvision import camera_native_ccdparamcfg as reader
    return reader.read_raw(device, channel)


def _receive_completion(wire):
    """Bounded raw receive keeping partial bytes; never infers timing provenance."""
    data = bytearray()
    while True:
        try:
            wire.check()
        except Exception:
            return bytes(data), 'timeout'
        try:
            chunk = wire.sock.recv(MAX_ACK_BYTES + 1 - len(data))
        except socket.timeout:
            continue
        except OSError:
            return bytes(data), 'reset'
        if not chunk:
            return bytes(data), 'eof'
        data.extend(chunk)
        wire.last = time.monotonic()
        if len(data) >= 16:
            size = struct.unpack_from('!I', data)[0]
            if len(data) > MAX_ACK_BYTES or not 16 <= size <= MAX_ACK_BYTES:
                return bytes(data), 'unmeasured_size'
            if len(data) >= size:
                return bytes(data), 'frame'


def _classify(data, how):
    from localcamhub_app.cameras.hikvision.camera_native_ccdparamcfg_contract import normalize_completion, UnobservedCompletion
    if how not in ('frame', 'eof'):
        return 'uncertain', None
    try:
        ack = normalize_completion(data, how)
    except UnobservedCompletion:
        return 'uncertain', None
    if ack['observed_SDK_bool'] and ack['complete_reply']:
        return 'positive', ack
    if ack['complete_reply']:
        return 'negative', ack
    return 'uncertain', ack


def _send_once(device, channel, abi):
    """Exactly one SET transmission; returns (sent, class, ack, request_sha256)."""
    attempted = False
    digest = None
    try:
        from localcamhub_app.cameras.hikvision import camera_native_ccdparamcfg as reader
        packet = encode_request(device.command(WIRE_SET)[:32], channel, abi, SIZE, channel_tail=reader.channel_tail_form(device))
        digest = hashlib.sha256(packet[32:]).hexdigest()
        with device.wire() as wire:
            attempted = True
            wire.send(packet)
            data, how = _receive_completion(wire)
    except Exception:
        return attempted, ('uncertain' if attempted else 'not_sent'), None, digest
    kind, ack = _classify(data, how)
    return True, kind, ack, digest


def _ack_report(kind, ack):
    return {'class': kind, 'origin': ack['origin'] if ack else None,
            'observed_SDK_error_if_false': ack['observed_SDK_error_if_false'] if ack else None}


def apply(device=None, channel=None, blob=None, revision=None, changes=None, *, _allow_write=False, **unexpected):
    """Guarded single native SET1068 with revision check, verification and one restore.

    device: logged-in camera_native.Session (or compatible) whose `first` is the
    first lens and `count` the number of lenses; channel: SDK lChannel, one of the
    session's lenses (first .. first + count - 1);
    blob/revision: GET1067 wire bytes and their sha256 hex (Settings.revision);
    changes: {ABI offset: int} on documented extents only (bytes or LE DWORDs).
    Returns the outcome dict on verified success; raises WriteRefused when nothing
    was sent and WriteOutcomeError (with .outcome) for every other ending.
    """
    if _allow_write is not True:
        raise PhysicalWriteBlocked('Physical SET1068 is unavailable.')
    if unexpected:
        raise InputPolicyError('Argomenti non previsti: nessuna modifica eseguita.')
    blob, before, after, requested = _validate(device, channel, blob, revision, changes)
    from localcamhub_app.cameras.hikvision import camera_native_ccdparamcfg as reader
    outcome = {'contract': 'private_SET1068_guarded_single_send', 'channel': channel,
               'requested_offsets': requested, 'sent': False, 'set_transmissions': 0,
               'ack': None, 'mismatched_offsets': [], 'other_field_changes': [],
               'restore': None, 'retry_safe': False, 'physical_effect_verified': False}

    # 1) Fresh GET: refuse when the camera bytes no longer match the revision.
    try:
        current = _get(device, channel)
    except Exception:
        outcome['status'] = 'not_sent_check_unavailable'
        raise WriteRefused('Lettura di controllo non riuscita: nessuna modifica eseguita.', outcome) from None
    if current != blob:
        outcome['status'] = 'not_sent_revision_changed'
        raise WriteRefused('Impostazioni cambiate da un altro accesso. Rileggere prima di salvare.', outcome)

    # 2-4) Measured serializer, one transmission, measured ACK forms only.
    sent, kind, ack, digest = _send_once(device, channel, after)
    outcome.update(sent=sent, set_transmissions=int(sent), request_sha256=digest, ack=_ack_report(kind, ack))
    if kind == 'not_sent':
        outcome['status'] = 'not_sent_connection_failed'
        raise WriteRefused('Collegamento non disponibile: nessuna modifica inviata.', outcome)
    if kind == 'uncertain':
        outcome['status'] = 'write_uncertain'
        raise WriteOutcomeError('Esito del salvataggio incerto: rileggere i valori prima di riprovare.', outcome)
    if kind == 'negative':
        outcome['status'] = 'write_rejected'
        raise WriteOutcomeError('La telecamera ha rifiutato il salvataggio: rileggere i valori prima di riprovare.', outcome)

    # 5) Reread and compare the requested extents.
    try:
        reread = _get(device, channel)
        reread_abi = reader.sdk_view(reread)
    except Exception:
        outcome['status'] = 'readback_unavailable'
        raise WriteOutcomeError('Salvataggio confermato ma rilettura non riuscita: rileggere prima di riprovare.', outcome) from None
    outcome['mismatched_offsets'] = _changed(after, reread_abi, requested)
    outcome['other_field_changes'] = _changed(before, reread_abi, [o for o in FIELD_WIDTH if o not in changes])
    if not outcome['mismatched_offsets']:
        outcome.update(status='applied_verified', revision=hashlib.sha256(reread).hexdigest(), _blob=reread)
        return outcome

    # 6) One restore attempt of the original bytes, reported, never repeated.
    restore = {'attempted': True}
    outcome['restore'] = restore
    r_sent, r_kind, r_ack, r_digest = _send_once(device, channel, before)
    outcome['set_transmissions'] += int(r_sent)
    restore.update(sent=r_sent, ack=_ack_report(r_kind, r_ack), request_sha256=r_digest, verified=False, wire_identical=None)
    if r_kind == 'positive':
        try:
            final = _get(device, channel)
            restore['verified'] = reader.sdk_view(final) == before
            restore['wire_identical'] = final == blob
        except Exception:
            pass
    if restore['verified']:
        outcome['status'] = 'readback_mismatch_restored'
        raise WriteOutcomeError('La telecamera non ha mantenuto i valori: ripristinati quelli originali. Rileggere prima di riprovare.', outcome)
    outcome['status'] = 'readback_mismatch_restore_failed'
    raise WriteOutcomeError('Valori non mantenuti e ripristino non confermato: rileggere subito i valori.', outcome)
