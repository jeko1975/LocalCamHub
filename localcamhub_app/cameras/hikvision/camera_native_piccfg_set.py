# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Private SET1003 serializers and the gated native OSD/motion write.

`encode_payload` is the sparse serializer independently observed on synthetic
SDK input; unsupported nonzero ABI regions are rejected. `encode_settings_payload`
extends it to the regions a real GET1002 contains, using the inverse of the
GET1002 view that matched the SDK on installed cameras. It is byte-identical to
the SDK on every measured fixture; the extended regions are derived, not SDK-SET
measurements (see DERIVED_WIRE_RANGES). The SDK input-mutation contract remains
unknown: one measured aggregate input-plus-canary check was false and no
post-call buffer was captured.

`apply` sends a real SET only with the private `_allow_write=True` argument.
No HTTP route or worker request reaches it. It never loads a vendor library.
"""
import hashlib
import socket
import struct
import time

ABI_SIZE = 7752
WIRE_SIZE = 1968
SDK_SET = 1003
WIRE_SET = 0x110011

class InputPolicyError(ValueError):
    """A local constraint, with no inferred SDK error code."""

class ObservedInputSizeRejected(InputPolicyError):
    observed_SDK_error = 17

class PhysicalWriteBlocked(RuntimeError):
    """No physical application is exposed by this staging module."""

def verification_scope():
    return {'contract': 'private_SET1003_sparse_synthetic_subset',
            'physical_application_verified': False,
            'full_SDK_contract_verified': False,
            'SDK_input_mutation_contract_verified': False,
            'SDK_canary_integrity_verified_for_all_profiles': False}

def _copy_number(out, raw, source, target, fmt):
    struct.pack_into('!'+fmt, out, target, struct.unpack_from('<'+fmt, raw, source)[0])

def _bits(values):
    return bytes(sum(bool(v) << bit for bit, v in enumerate(values[n:n+8]))
                 for n in range(0, len(values), 8))

def encode_payload(raw, capacity=ABI_SIZE):
    if type(raw) is not bytes or len(raw) != ABI_SIZE or type(capacity) is not int:
        raise InputPolicyError('Exact immutable picture ABI input required.')
    declared = struct.unpack_from('<I', raw)[0]
    if (declared, capacity) == (7751, 7752):
        raise ObservedInputSizeRejected('Observed SDK size rejection.')
    if declared != ABI_SIZE or capacity not in (7751, ABI_SIZE):
        raise InputPolicyError('Unobserved picture size policy.')
    # Nonzero support is intentionally sparse, rather than implying full ABI7752.
    for start, end in ((113,116), (220,440), (6915,7016), (7020,7240),
                       (7304,7640), (7652,7676), (7695,7696), (7703,7704)):
        if any(raw[start:end]):
            raise InputPolicyError('Nonzero picture region not measured.')
    if raw[440:768] not in (bytes(328), b'\xa5'*328):
        raise InputPolicyError('Reserved alarm region not measured.')
    if raw[7712:] not in (bytes(40), b'\x5a'*40):
        raise InputPolicyError('Reserved picture tail not measured.')
    if raw[112] not in (0,1) or any(x not in (0,1) for x in raw[120:216]+raw[768:6912]+raw[7240:7304]):
        raise InputPolicyError('Unobserved nonbinary picture flags.')
    x, y = struct.unpack_from('<HH', raw, 7680)
    if (x,y) == (0,0):
        osd = (0,0)
    elif (x,y) == (837,1110):
        # Exactly one observed over-range pair. No general clamp formula claimed.
        osd = (704,576)
    else:
        raise InputPolicyError('OSD coordinate pair not measured.')
    out = bytearray(WIRE_SIZE)
    struct.pack_into('!I', out, 0, WIRE_SIZE)
    out[4:36] = raw[4:36]
    _copy_number(out,raw,36,36,'I');out[40:104] = raw[40:104]
    _copy_number(out,raw,104,104,'I')
    _copy_number(out,raw,108,108,'H');_copy_number(out,raw,110,110,'H')
    struct.pack_into('!I',out,112,raw[112])
    _copy_number(out,raw,116,116,'I');out[120:132] = _bits(raw[120:216])
    out[136:140] = raw[216:220]
    if raw[440:768] == b'\xa5'*328:
        out[360] = 0xa5
        out[364:368] = b'\xa5'*4
        out[368:380] = b'\xff'*12
        out[384:608] = b'\xa5'*224
    out[608:1376] = _bits(raw[768:6912])
    out[1376:1379] = raw[6912:6915]
    out[1400:1404] = raw[7016:7020]
    out[1624:1632] = _bits(raw[7240:7304])
    _copy_number(out,raw,7640,1896,'I')
    for offset in range(0,8,2):_copy_number(out,raw,7644+offset,1900+offset,'H')
    _copy_number(out,raw,7676,1932,'I')
    struct.pack_into('!HH',out,1936,*osd)
    out[1940:1951] = raw[7684:7695]
    _copy_number(out,raw,7696,1952,'I');out[1956:1959] = raw[7700:7703]
    out[1960:1964] = raw[7704:7708]
    _copy_number(out,raw,7708,1964,'H');_copy_number(out,raw,7710,1966,'H')
    return bytes(out)

OBSERVED_CHANNELS = (1, 2)

def _frame(header, channel, body):
    if type(header) is not bytes or len(header) != 32 or type(channel) is not int or channel not in OBSERVED_CHANNELS:
        raise InputPolicyError('Only observed picture channels and header shape allowed.')
    out = bytearray(header)
    struct.pack_into('!I',out,0,32+4+len(body))
    struct.pack_into('!I',out,4,0x63000002)
    struct.pack_into('!I',out,12,WIRE_SET)
    struct.pack_into('!H',out,30,channel)
    return bytes(out)+struct.pack('!I',channel)+body

def encode_request(header, channel, raw, capacity=ABI_SIZE):
    if type(header) is not bytes or len(header) != 32 or type(channel) is not int or channel not in OBSERVED_CHANNELS:
        raise InputPolicyError('Only observed picture channels and header shape allowed.')
    return _frame(header, channel, encode_payload(raw, capacity))


# --- Extended serializer -----------------------------------------------------
# Wire ranges written from ABI bytes whose SET mapping was NOT observed on the
# SDK: they are the inverse of the GET1002 view (itself byte-identical to the SDK
# on one C6N, H8c and C90). Hardware confirmation is still required.
DERIVED_WIRE_RANGES = (
    (140, 360, 'signal_lost_schedule_slots_after_first'),
    (1380, 1396, 'motion_handle_mask_and_output_linkages'),
    (1404, 1624, 'motion_schedule_slots_after_first'),
    (1640, 1672, 'tamper_enable_rectangle_handle_linkages'),
    (1672, 1896, 'tamper_schedule'),
    (1908, 1932, 'privacy_rectangles_2_to_4'),
    (1936, 1940, 'osd_and_name_coordinates_inside_0_704_x_0_576'),
)
# Wire bytes the GET1002 view ignores; the SDK emitted zero there in every profile.
ZERO_WIRE_RANGES = ((132,136),(1379,1380),(1396,1400),(1632,1640),(1668,1672),(1951,1952),(1959,1960))
OSD_LIMIT = (704, 576)

def _coordinates(x, y, measured_pair):
    if measured_pair and (x, y) == (837, 1110):
        return (704, 576)  # The only observed SDK over-range transformation.
    if 0 <= x <= OSD_LIMIT[0] and 0 <= y <= OSD_LIMIT[1]:
        return (x, y)  # Derived identity; consistent with every observation.
    raise InputPolicyError('OSD coordinate pair not measured.')

def encode_settings_payload(raw):
    """SET1003 body for a full GET1002-shaped ABI; fixture-identical to the SDK.

    Fails closed on padding, reserved-alarm and tail patterns not observed, on
    nonbinary bit arrays and on coordinates outside 0..704 x 0..576.
    """
    if type(raw) is not bytes or len(raw) != ABI_SIZE:
        raise InputPolicyError('Exact immutable picture ABI input required.')
    declared = struct.unpack_from('<I', raw)[0]
    if declared == 7751:
        raise ObservedInputSizeRejected('Observed SDK size rejection.')
    if declared != ABI_SIZE:
        raise InputPolicyError('Unobserved picture size policy.')
    for start, end in ((113,116), (6915,6916), (7695,7696), (7703,7704)):
        if any(raw[start:end]):
            raise InputPolicyError('Nonzero picture padding not measured.')
    if raw[440:768] not in (bytes(328), b'\xa5'*328):
        raise InputPolicyError('Reserved alarm region not measured.')
    if raw[7712:] not in (bytes(40), b'\x5a'*40):
        raise InputPolicyError('Reserved picture tail not measured.')
    if raw[112] not in (0,1) or any(x not in (0,1) for x in
            raw[120:216]+raw[768:6912]+raw[6920:7016]+raw[7240:7304]+raw[7320:7416]):
        raise InputPolicyError('Unobserved nonbinary picture flags.')
    name = _coordinates(*struct.unpack_from('<HH', raw, 108), False)
    osd = _coordinates(*struct.unpack_from('<HH', raw, 7680), True)
    out = bytearray(WIRE_SIZE)
    struct.pack_into('!I', out, 0, WIRE_SIZE)
    out[4:36] = raw[4:36]
    _copy_number(out,raw,36,36,'I');out[40:104] = raw[40:104]
    _copy_number(out,raw,104,104,'I')
    struct.pack_into('!HH',out,108,*name)
    struct.pack_into('!I',out,112,raw[112])
    _copy_number(out,raw,116,116,'I');out[120:132] = _bits(raw[120:216])
    out[136:360] = raw[216:440]
    if raw[440:768] == b'\xa5'*328:
        out[360] = 0xa5
        out[364:368] = b'\xa5'*4
        out[368:380] = b'\xff'*12
        out[384:608] = b'\xa5'*224
    out[608:1376] = _bits(raw[768:6912])
    out[1376:1379] = raw[6912:6915]
    _copy_number(out,raw,6916,1380,'I');out[1384:1396] = _bits(raw[6920:7016])
    out[1400:1624] = raw[7016:7240]
    out[1624:1632] = _bits(raw[7240:7304])
    _copy_number(out,raw,7304,1640,'I')
    for offset in range(0,8,2):_copy_number(out,raw,7308+offset,1644+offset,'H')
    _copy_number(out,raw,7316,1652,'I');out[1656:1668] = _bits(raw[7320:7416])
    out[1672:1896] = raw[7416:7640]
    _copy_number(out,raw,7640,1896,'I')
    for offset in range(0,32,2):_copy_number(out,raw,7644+offset,1900+offset,'H')
    _copy_number(out,raw,7676,1932,'I')
    struct.pack_into('!HH',out,1936,*osd)
    out[1940:1951] = raw[7684:7695]
    _copy_number(out,raw,7696,1952,'I');out[1956:1959] = raw[7700:7703]
    out[1960:1964] = raw[7704:7708]
    _copy_number(out,raw,7708,1964,'H');_copy_number(out,raw,7710,1966,'H')
    return bytes(out)

def encode_settings_request(header, channel, raw):
    return _frame(header, channel, encode_settings_payload(raw))


# --- Gated physical write ----------------------------------------------------
# ABI extents of the fields camera_control.schema() exposes. The GET1002 blob is
# shared: every write re-sends both groups, so verification covers both.
FIELDS = {
    'osd': {'name':(4,32),'show_name':(104,4),'name_x':(108,2),'name_y':(110,2),
            'show_date':(7676,4),'date_x':(7680,2),'date_y':(7682,2),
            'date_format':(7684,1),'week':(7685,1),'style':(7686,1)},
    'motion': {'area':(768,6144),'sensitivity':(6912,1),'enabled':(6913,1),
               'show_motion':(6914,1),'schedule':(7016,224)},
}
_CHOICES = {'show_name':{0,1},'show_date':{0,1},'week':{0,1},'date_format':{0,1,4,6,7,8},
            'style':{1,2,3,4},'enabled':{0,1},'show_motion':{0,1}}
ACK_LIMIT = 64

class PictureWriteError(RuntimeError):
    """Italian user message plus a value-free `outcome` dictionary."""
    def __init__(self, message, outcome):
        super().__init__(message);self.outcome = outcome

class WriteRefused(PictureWriteError):
    """Refused before any SET byte was sent."""

class RevisionChanged(WriteRefused):
    """The camera bytes differ from the caller revision; nothing was sent."""

class UncertainOutcome(PictureWriteError):
    """The SET may have reached the camera; only a new read can tell."""

class CameraRejected(PictureWriteError):
    """A complete measured negative ACK; reread before any new attempt."""
    observed_SDK_error = None

class VerificationFailed(PictureWriteError):
    """Positive ACK but the reread did not confirm; restore reported in outcome."""

def _validate(key, abi):
    start, size = FIELDS['osd'].get(key) or FIELDS['motion'][key]
    value = abi[start:start+size]
    if key == 'name':
        text = value.split(b'\0', 1)[0]
        if len(text) > 31 or any(value[len(text):]) or any(c < 32 for c in text):
            raise InputPolicyError('Invalid channel name bytes.')
    elif key in ('name_x','date_x','name_y','date_y'):
        limit = OSD_LIMIT[key.endswith('_y')]
        if not 0 <= struct.unpack('<H', value)[0] <= limit:
            raise InputPolicyError('Coordinate outside 0..704 x 0..576.')
    elif key in _CHOICES:
        if int.from_bytes(value, 'little') not in _CHOICES[key]:
            raise InputPolicyError('Option code not exposed by the panel.')
    elif key == 'schedule':
        for day in range(7):
            ranges = []
            for slot in range(8):
                h, m, h2, m2 = value[(day*8+slot)*4:(day*8+slot)*4+4]
                begin, end = h*60+m, h2*60+m2
                if h > 23 or m > 59 or m2 > 59 or h2 > 24 or (h2 == 24 and m2) or begin > end or (begin == end and begin):
                    raise InputPolicyError('Invalid schedule slot.')
                if end > begin:
                    if any(begin < b and end > a for a, b in ranges):
                        raise InputPolicyError('Overlapping schedule slots.')
                    ranges.append((begin, end))
    elif key == 'area' and any(x not in (0,1) for x in value):
        raise InputPolicyError('Nonbinary motion grid.')

def _mismatch(actual, expected):
    return [key for group in FIELDS.values() for key, (start, size) in group.items()
            if actual[start:start+size] != expected[start:start+size]]

def _receive(wire):
    """One completion: complete frame, EOF (possibly partial) or transport error."""
    from localcamhub_app.cameras.hikvision import camera_native as native
    data = bytearray()
    while True:
        want = 16 if len(data) < 16 else struct.unpack_from('!I', data)[0]
        if len(data) >= 16 and not 16 <= want <= ACK_LIMIT:
            return bytes(data), 'frame'  # Unmeasured size: the normalizer rejects it.
        if len(data) >= want:
            return bytes(data), 'frame'
        wire.check()
        try:
            chunk = wire.sock.recv(want - len(data))
        except socket.timeout:
            continue
        except OSError:
            raise native.NativeNetworkError('Picture ACK read failed.') from None
        if not chunk:
            return bytes(data), 'eof'
        data.extend(chunk);wire.last = time.monotonic()

def _send_once(device, channel, abi, outcome, step):
    """Exactly one SET transmission; returns the normalized measured completion."""
    from localcamhub_app.cameras.hikvision import camera_native as native
    from localcamhub_app.cameras.hikvision import camera_native_piccfg_contract as contract
    try:
        request = encode_settings_request(device.command(WIRE_SET)[:32], channel, abi)
        with device.wire() as wire:
            outcome[step+'_sent'] = True;outcome['set_requests_sent'] += 1
            wire.send(request)
            frame, delivery = _receive(wire)
    except (native.NativeError, OSError):
        outcome[step+'_completion'] = 'transport_error_after_send' if outcome.get(step+'_sent') else 'connection_failed'
        return None
    try:
        result = contract.normalize_completion(frame, delivery)
    except contract.UnobservedCompletion:
        outcome[step+'_completion'] = 'unmeasured_' + delivery
        return None
    outcome[step+'_completion'] = result['origin']
    return result

def _read(device, channel):
    from localcamhub_app.cameras.hikvision import camera_native as native
    from localcamhub_app.cameras.hikvision import camera_native_settings as existing
    from localcamhub_app.cameras.sd_recordings import RecordingError
    try:
        data = existing.Settings(device).read(0x110010, struct.pack('!I', channel))
    except (native.NativeError, RecordingError, OSError):
        return None
    return data if type(data) is bytes and len(data) == WIRE_SIZE else None

def _apply(device, channel, group, wire, revision, before, after):
    from localcamhub_app.cameras.hikvision import camera_native_settings as existing
    from localcamhub_app.cameras.hikvision import camera_native_piccfg_v30 as reader
    outcome = {**verification_scope(), 'group': group, 'channel': channel, 'sent': False,
               'set_requests_sent': 0, 'retries': 0, 'verified': False, 'restore': None,
               'derived_unmeasured_regions_used': [name for _, _, name in DERIVED_WIRE_RANGES]}
    def refuse(message, cls=WriteRefused):
        outcome['refused_before_send'] = True
        return cls(message, outcome)
    if group not in FIELDS or type(channel) is not int or channel not in OBSERVED_CHANNELS:
        raise refuse('Gruppo o canale non verificato per la scrittura nativa: nessuna modifica eseguita.')
    if type(wire) is not bytes or type(revision) is not str or hashlib.sha256(wire).hexdigest() != revision:
        raise refuse('Revisione dei parametri non valida: rileggere prima di salvare.', RevisionChanged)
    try:
        original = reader.sdk_view(wire)
        if type(before) is not bytes or before not in (original, existing.view('osd', wire)):
            raise InputPolicyError('Stale view.')
        if type(after) is not bytes or len(after) != ABI_SIZE:
            raise InputPolicyError('Invalid view.')
        changed = []
        target = bytearray(original)
        for key, (start, size) in FIELDS[group].items():
            if after[start:start+size] != before[start:start+size]:
                changed.append(key);target[start:start+size] = after[start:start+size]
        allowed = bytearray(ABI_SIZE)
        for start, size in FIELDS[group].values():allowed[start:start+size] = b'\1'*size
        if any(a != b and not allowed[i] for i, (a, b) in enumerate(zip(after, before))):
            raise InputPolicyError('Change outside the group fields.')
        for key in changed:_validate(key, target)
        for key in ('name_x','name_y','date_x','date_y'):_validate(key, original)
        target = bytes(target)
        encode_settings_payload(target);encode_settings_payload(original)
    except InputPolicyError as error:
        outcome['observed_SDK_error'] = getattr(error, 'observed_SDK_error', None)
        raise refuse('Valori non supportati dalla scrittura nativa verificata: nessuna modifica eseguita.') from None
    except (reader.PictureConfigError, ValueError, LookupError):
        raise refuse('Versione dei parametri non compatibile: nessuna modifica eseguita.') from None
    outcome['changed_fields'] = changed
    if not changed:
        raise refuse('Nessuna modifica da salvare.')
    current = _read(device, channel)
    if current is None:
        raise refuse('Rilettura preliminare non riuscita: nessuna modifica eseguita, riprovare.')
    if current != wire:
        raise refuse('Impostazioni cambiate da un altro accesso. Rileggere prima di salvare.', RevisionChanged)
    result = _send_once(device, channel, target, outcome, 'write')
    outcome['sent'] = bool(outcome.get('write_sent'))
    if not outcome['sent']:
        raise refuse('Collegamento non disponibile: nessuna modifica inviata, riprovare.')
    if result is None or not result['complete_reply']:
        if result is not None:outcome['observed_SDK_error'] = result['observed_SDK_error_if_false']
        raise UncertainOutcome('Salvataggio inviato con esito incerto: rileggere i valori prima di riprovare.', outcome)
    if not result['observed_SDK_bool']:
        error = CameraRejected('La telecamera ha rifiutato il salvataggio: rileggere i valori prima di riprovare.', outcome)
        error.observed_SDK_error = outcome['observed_SDK_error'] = result['observed_SDK_error_if_false']
        raise error
    reread = _read(device, channel)
    try:
        actual = None if reread is None else reader.sdk_view(reread)
    except reader.PictureConfigError:
        actual = None
    if actual is None:
        outcome['reread'] = 'failed'
        raise VerificationFailed('Salvataggio confermato ma rilettura non riuscita: rileggere i valori prima di riprovare.', outcome)
    outcome['reread'] = 'ok'
    outcome['mismatched_fields'] = _mismatch(actual, target)
    if not outcome['mismatched_fields']:
        outcome['verified'] = True
        outcome['other_ABI_bytes_differing'] = sum(a != b for a, b in zip(actual, target))
        outcome['new_revision'] = hashlib.sha256(reread).hexdigest()
        return outcome
    restore = outcome['restore'] = {'attempted': False, 'verified': False}
    if reread == wire:
        restore.update(reason='camera_state_equals_original', verified=True)
        raise VerificationFailed('La telecamera non ha applicato i valori: impostazioni originali invariate.', outcome)
    restore['attempted'] = True
    restored = _send_once(device, channel, original, outcome, 'restore')
    restore['completion'] = outcome.get('restore_completion')
    if restored is not None and restored['complete_reply'] and restored['observed_SDK_bool']:
        final = _read(device, channel)
        try:
            final_view = None if final is None else reader.sdk_view(final)
        except reader.PictureConfigError:
            final_view = None
        restore['reread'] = 'ok' if final_view is not None else 'failed'
        if final_view is not None and not _mismatch(final_view, original):
            restore['verified'] = True
            restore['wire_identical_to_original'] = final == wire
            raise VerificationFailed('La telecamera non ha confermato i valori richiesti: ripristinati e verificati i valori originali.', outcome)
    raise VerificationFailed('La telecamera non ha confermato i valori e il ripristino non e\' verificato: rileggere i valori prima di riprovare.', outcome)

def apply(*args, _allow_write=False, **kwargs):
    """apply(device, channel, group, wire, revision, before, after, *, _allow_write=True)

    device: logged-in camera_native.Session (or same command/wire interface);
    channel: 1 or 2; group: 'osd' or 'motion'; wire: the 1968-byte GET1002 blob
    the view came from; revision: its sha256 hex; before: the 7752-byte view the
    panel decoded (existing.view or sdk_view of wire); after: the edited view.
    Returns a value-free outcome on verified success, otherwise raises a
    PictureWriteError subclass carrying the outcome. Never retries.
    """
    if _allow_write is not True:
        raise PhysicalWriteBlocked('Physical image configuration writes are blocked.')
    return _apply(*args, **kwargs)
