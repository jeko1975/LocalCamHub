# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Private native VCA / smart-analytics functions (family vca_analytics). No production use.

Thin named wrappers over camera_native_devfam: the wire forms are the ones measured from
the original SDK on the loopback bench (camera_native_devfam_layouts). Structures go in
and come out as the SDK's own structure bytes; the few decoded fields below follow the
public structure order (open.hikvision.com) and only their byte placement is measured.
None of these functions was answered by the owner's cameras (VcaDevAbility unanswered):
no physical behaviour is claimed.
"""
import struct
import threading

from localcamhub_app.cameras.hikvision import camera_native_devfam as devfam

READS = ('NET_DVR_GetVCAVersion', 'NET_DVR_GetVcaDevWorkState', 'NET_DVR_GetSceneMode', 'NET_DVR_GetBehaviorParamKey',
         'NET_DVR_GetVCADrawMode', 'NET_DVR_GetPositionLimitAngle', 'NET_DVR_GetPatrolLimitAngle', 'NET_DVR_GetPatrolTrack',
         'NET_DVR_GetPositionRule', 'NET_DVR_GetPositionRule_V41', 'NET_DVR_GetPictureModel')
WRITES = ('NET_DVR_SetSceneMode', 'NET_DVR_SetBehaviorParamKey', 'NET_DVR_SetVCADrawMode', 'NET_DVR_SetPositionLimitAngle',
          'NET_DVR_SetPatrolLimitAngle', 'NET_DVR_SetPatrolTrack', 'NET_DVR_SetPositionRule', 'NET_DVR_SetPositionRule_V41')


def read(device, name, structure=None, **values):
    if name not in READS:
        raise ValueError('Funzione VCA di lettura sconosciuta.')
    return devfam.call(device, name, values, structure)


def write(device, name, structure=None, *, _allow_write=False, **values):
    if _allow_write is not True:
        raise devfam.OptInRequired('Scrittura: serve _allow_write=True esplicito.')
    if name not in WRITES:
        raise ValueError('Funzione VCA di scrittura sconosciuta.')
    return devfam.call(device, name, values, structure, _allow_write=_allow_write)


def decode_version(abi):
    """NET_DVR_VCA_VERSION as the SDK writes it (12 bytes): four WORD version parts,
    WORD year, BYTE month, BYTE day (public field order)."""
    if type(abi) is not bytes or len(abi) != 12:
        raise ValueError('Struttura della versione VCA non valida.')
    major, minor, revision, build, year, month, day = struct.unpack('<5H2B', abi)
    return {'major': major, 'minor': minor, 'revision': revision, 'build': build, 'year': year, 'month': month, 'day': day}


def version(device, channel):
    return decode_version(read(device, 'NET_DVR_GetVCAVersion', channel=channel))


def scene_mode(device, channel):
    """GetSceneMode: the SDK writes one DWORD (the reply's four bytes)."""
    abi = read(device, 'NET_DVR_GetSceneMode', channel=channel)
    return struct.unpack('<I', abi[:4])[0]


def set_scene_mode(device, channel, mode, *, _allow_write=False):
    return write(device, 'NET_DVR_SetSceneMode', channel=channel, scene_mode=mode, _allow_write=_allow_write)


def behavior_param(device, channel, key):
    abi = read(device, 'NET_DVR_GetBehaviorParamKey', channel=channel, parameter_key=key)
    return struct.unpack('<i', abi[:4])[0]


def set_behavior_param(device, channel, key, value, *, _allow_write=False):
    if _allow_write is not True:
        raise devfam.OptInRequired('Scrittura: serve _allow_write=True esplicito.')
    if type(value) is not int or not -2 ** 31 <= value < 2 ** 31:
        raise ValueError('Valore del parametro non valido.')
    return write(device, 'NET_DVR_SetBehaviorParamKey', channel=channel, parameter_key=key, value=value & 0xFFFFFFFF, _allow_write=_allow_write)


def work_state(device):
    """GetVcaDevWorkState: the SDK structure bytes (field meaning not verified)."""
    return read(device, 'NET_DVR_GetVcaDevWorkState')


# -- picture model (NET_DVR_GetPictureModel) --------------------------------------------
# Measured on the loopback bench (tools/rest_functions_sdk_capture.py section
# 'picture_model', test_rest_functions_sdk_fixtures.json): request 0x11501c, header bytes
# 30..31 zero, tail = the DWORDs at structure offsets 0 and 4 as BE32, then 28 zero bytes
# (the rest of the structure is not sent). Positive reply body: BE32 first length, BE32
# second length, 20 bytes the SDK does not copy, then the first data and the second data.
# The SDK writes the two lengths (little endian) at output offsets 0 and 4, whatever the
# body (a body shorter than 8 bytes gives zero lengths), and copies the data into the
# caller buffers whose pointers sit at output offsets 32 and 40; output bytes 8..31 are
# left untouched. A body shorter than its lengths is completed with zero bytes by the SDK
# (from its own receive buffer) and huge lengths crashed it: the native side refuses any
# body that does not contain both data blocks. Status 13 / 0 -> 23 / 9, output untouched.
PICTURE_MODEL_WIRE = 0x11501c
PICTURE_MODEL_HEAD = 28
PICTURE_MODEL_ERRORS = {13: 23, 0: 9}
MAX_PICTURE_MODEL = 16 * 1024 ** 2


def picture_model_tail(structure):
    """(header bytes 30..31, tail) the SDK sends for this input structure."""
    if type(structure) not in (bytes, bytearray) or not 8 <= len(structure) <= 1024:
        raise ValueError('Struttura della richiesta non valida (8..1024 byte).')
    first, second = struct.unpack_from('<2I', structure)
    return b'\0\0', struct.pack('!2I', first, second) + bytes(28)


def picture_model_reply(body):
    """Positive reply body -> what the SDK writes: the two lengths and the two caller buffers."""
    if type(body) not in (bytes, bytearray):
        raise ValueError('Risposta non valida.')
    body = bytes(body)
    first, second = struct.unpack_from('!2I', body + bytes(max(0, 8 - len(body))))
    if first + second > MAX_PICTURE_MODEL:
        raise devfam.DevfamError("Lunghezze del modello fuori misura (l'SDK si e' fermato).", outcome='acknowledged')
    if first + second and len(body) < PICTURE_MODEL_HEAD + first + second:
        raise devfam.DevfamError("Risposta piu' corta delle sue lunghezze: l'SDK la completa con zeri del proprio buffer, "
                                 'forma non riprodotta.', outcome='acknowledged')
    start = PICTURE_MODEL_HEAD
    return {'lengths': (first, second), 'first': body[start:start + first], 'second': body[start + first:start + first + second]}


def picture_model_packet(device, structure):
    bytes30, tail = picture_model_tail(structure)
    packet = bytearray(device.command(PICTURE_MODEL_WIRE, tail))
    struct.pack_into('!I', packet, 4, devfam.FAMILY); packet[30:32] = bytes30
    return bytes(packet)


def picture_model(device, structure):
    """Read-only GetPictureModel: ``{'lengths', 'first', 'second'}``."""
    packet = picture_model_packet(device, structure)
    try:
        _family, status, _returned, body = devfam._send_once(device, packet)
    except devfam.CommandUncertain:
        raise devfam.DevfamError('Lettura non completata.', outcome='uncertain') from None
    if status != 1:
        raise devfam.DevfamError('Richiesta rifiutata dal dispositivo (stato %d).' % status, outcome='acknowledged',
                                 sdk_error=PICTURE_MODEL_ERRORS.get(status))
    return picture_model_reply(body)


# -- calibration file upload (NET_DVR_VcalibUpgrade) ------------------------------------
# Measured on the loopback bench (section 'vcalib_upgrade'): VcalibUpgrade(user, channel,
# local file) sends 0x111163 with no tail on its own connection (the SDK ignores the reply:
# status 13, status 0 and a closed connection all go on), then 0x30b02 with the BE32
# channel on a new one; status 13 / 0 / 2 / closed -> 23 / 9 / 2 / 9. After the positive
# ACK it streams BE32 (file size + 4) and the file on that connection; the device answers
# with one block (8, 12 and 16 byte blocks measured): kind 1 -> GetUpgradeState 1 and
# GetUpgradeProgress 100, kinds 0 / 2 / 3 -> state 3, progress 0; the device closing the
# connection -> state 4, progress 0; while waiting: state 2, progress 0. After
# CloseUpgradeHandle the state call fails (12). A missing file -> 35 and an empty file ->
# 39, nothing sent. Same sequence as Upgrade_V40 type 1 (camera_native_fn_files) with the
# calibration command and its channel.
VCALIB_PREPARE = 0x111163
VCALIB_START = 0x30b02
VCALIB_ERRORS = {13: 23, 0: 9, 2: 2}
VCALIB_STATE_DONE, VCALIB_STATE_RUNNING, VCALIB_STATE_FAILED, VCALIB_STATE_DISCONNECTED = 1, 2, 3, 4
MAX_CALIBRATION = 64 * 1024 ** 2
MAX_RESULT_BLOCK = 64


class VcalibClosed(devfam.DevfamError):
    pass


def vcalib_state(kind):
    """(GetUpgradeState, GetUpgradeProgress) after the device's result block of ``kind``."""
    return (VCALIB_STATE_DONE, 100) if kind == 1 else (VCALIB_STATE_FAILED, 0)


class VcalibUpgrade:
    """One VcalibUpgrade handle: ``state()`` / ``progress()`` play GetUpgradeState /
    GetUpgradeProgress, ``close()`` CloseUpgradeHandle. It writes the device calibration:
    ``_allow_destructive=True`` required (checked before any other argument)."""
    def __init__(self, device, channel, data, *, _allow_destructive=False, idle=600):
        if _allow_destructive is not True:
            raise devfam.OptInRequired('Calibrazione scritta sul dispositivo: serve _allow_destructive=True esplicito.')
        if type(channel) is not int or not 0 <= channel <= 0xFFFFFFFF:
            raise ValueError('Canale non valido.')
        if type(data) not in (bytes, bytearray) or len(data) > MAX_CALIBRATION:
            raise devfam.DevfamError('File di calibrazione assente (errore SDK 35).', sdk_error=35)
        if not data:
            raise devfam.DevfamError('File di calibrazione vuoto (errore SDK 39).', sdk_error=39)
        data = bytes(data)
        self._state = (VCALIB_STATE_RUNNING, 0); self._lock = threading.Lock(); self._opened = threading.Event()
        self._error = None; self._wire = None; self._closed = False
        try:
            with device.wire() as wire:
                wire.send(device.command(VCALIB_PREPARE, b''))
                try:
                    wire.frame()  # ignored by the SDK (any status, or a closed connection)
                except devfam.native.NativeError:
                    pass
        except devfam.native.NativeError:
            raise devfam.CommandNotSent('Collegamento non riuscito: nessun file inviato.') from None
        packet = device.command(VCALIB_START, struct.pack('!I', channel))
        self._thread = threading.Thread(target=self._run, args=(device, packet, data, idle), daemon=True)
        self._thread.start(); self._opened.wait(30)
        if self._error is not None:
            raise self._error
        if not self._opened.is_set():
            self.close(); raise devfam.DevfamError('Nessuna risposta: verificare prima di riprovare.', outcome='uncertain')

    def _run(self, device, packet, data, idle):
        stage = 'connect'
        try:
            with device.wire(idle=idle) as wire:
                self._wire = wire
                stage = 'send'; wire.send(packet)
                stage = 'reply'; _family, status, _returned, body = wire.frame()
                if status != 1 or body:
                    error = VCALIB_ERRORS.get(status) if not body else None
                    self._error = devfam.DevfamError('Calibrazione rifiutata (stato %d).' % status, outcome='acknowledged', sdk_error=error)
                    self._opened.set(); return
                stage = 'open'; self._opened.set()
                wire.send(struct.pack('!I', len(data) + 4) + data)
                size, kind = struct.unpack('!2I', wire.read(8))
                if not 8 <= size <= MAX_RESULT_BLOCK:
                    return  # not measured: the state stays "running"
                wire.read(size - 8)
                with self._lock:
                    self._state = vcalib_state(kind)
        except Exception:
            if stage == 'connect':
                self._error = devfam.CommandNotSent('Collegamento non riuscito: nessun file inviato.')
            elif stage != 'open':
                self._error = devfam.DevfamError('Richiesta interrotta: verificare prima di riprovare.', outcome='uncertain', sdk_error=9)
            elif not self._closed:
                with self._lock:
                    if self._state[0] == VCALIB_STATE_RUNNING:
                        self._state = (VCALIB_STATE_DISCONNECTED, 0)
            self._opened.set()

    def _check(self):
        if self._closed:
            raise VcalibClosed('Handle di calibrazione chiuso (errore SDK 12).', outcome='acknowledged', sdk_error=12)

    def state(self):
        with self._lock:
            self._check(); return self._state[0]

    def progress(self):
        with self._lock:
            self._check(); return self._state[1]

    def close(self):
        with self._lock:
            self._closed = True
        if self._wire is not None:
            self._wire.close()
        return True


# -- position rules (NET_DVR_SetPositionRule) -------------------------------------------
# Measured on the loopback bench (field-by-field scans from an all-zero structure, then the
# section 'position_rule' of tools/rest_functions_sdk_capture.py, 2026-11-30): request
# 0x100066, header bytes 30..31 zero, 1916-byte tail. The structure (4096 bytes read) has a
# 108-byte head and 8 rules of 392 bytes; on the wire the head takes 118 bytes (with the
# channel and position arguments) and each rule 216 bytes. Per rule: the name is copied, a
# DWORD becomes BE32, a WORD is copied, two rectangles of four floats (x, y, w, h) become BE16
# thousandths by the SDK's float-to-WORD rule (see _milli) - a rectangle whose w or h is negative
# or above 65.535 (x 1000 > 65535) is sent as zeros -, 56 bytes are copied, a DWORD becomes BE32, the 160-byte area grid
# becomes 20 bytes (each = OR of input byte i << i over 8 bytes, the grid rule of
# SmartSearch_V40) and one byte is copied. No union: the earlier "converted bytes" were random
# floats outside the valid range.
POSITION_RULE_WIRE = 0x100066
POSITION_RULE_STRUCT = 4096
POSITION_RULE_READ = 3236
POSITION_RULE_WIRE_SIZE = 1918  # header bytes 30..31 + 1916-byte tail
POSITION_RULE_ERRORS = {13: 23, 0: 9}
_RULE_HEAD = (  # (wire offset, length, source in channel LE32 + position LE32 + structure, step) or a constant
    (2, 4, 3, -1), (6, 4, 7, -1), (12, 1, None, 7), (13, 1, None, 116), (14, 1, 12, 1), (18, 32, 16, 1),
    (50, 2, 49, -1), (52, 2, 51, -1), (54, 2, 53, -1), (56, 2, 55, -1), (100, 1, None, 6), (101, 1, None, 204),
    (102, 3, 100, 1), (106, 2, 105, -1), (108, 2, 107, -1), (110, 1, 108, 1))
_RULE_IN, _RULE_OUT, _RULE_IN_SIZE, _RULE_OUT_SIZE, _RULES = 108, 118, 392, 216, 8


def _f32(value):
    try:
        return struct.unpack('<f', struct.pack('<f', value))[0]
    except OverflowError:  # beyond float32: the float32 result is an infinity
        return float('inf') if value > 0 else float('-inf')


def _int64(value):
    """C float-to-integer conversion through 64 bits: truncation; NaN, infinities and values
    beyond 64 bits -> 2**63 (low WORD 0)."""
    if value != value or not -2 ** 63 <= value < 2 ** 63:
        return -2 ** 63
    return int(value)


def _milli(raw):
    """Wire WORD of one float as the SDK converts it to thousandths.

    Measured on the loopback bench (DetectImage, 288 values: ties, negatives, the 6.5536 edge,
    overflows; it also reproduces every SetPositionRule wire captured): w = WORD(int(x * 1000));
    when w <= 6553 the digit WORD(int(x * 10000)) - 10 * w (in int) rounds w up when >= 5, larger
    WORDs stay truncated. Both products are float32. So 0.0025 -> 3, 0.0045 -> 4, 12.3456 ->
    12345, -0.0004 -> 1, -0.0014 -> 0xFFFF. The integer conversion goes through 64 bits (found by
    the maintenance session on SET_CALIBRATION, 78 values; rechecked here on the position_rule and
    detect_image 'large' cases): 238616.64 -> 0x41, 61466844.0 -> 0xA000 (low WORD kept); NaN,
    infinities and values beyond 64 bits -> 0."""
    x = _f32(raw)
    w = _int64(_f32(x * 1000.0)) & 0xFFFF
    if w <= 6553 and (_int64(_f32(x * 10000.0)) & 0xFFFF) - 10 * w >= 5:
        w += 1
    return w


def _valid_size(size):
    return not (size < 0 or _f32(_f32(size) * 1000.0) > 65535)  # NaN passes (comparisons are false)


def _rectangles(floats):
    """Both rectangles in order; the first one with a negative or too large w / h is sent as
    zeros together with every rectangle after it (an invalid second one leaves the first)."""
    out = b''
    for r in range(2):
        x, y, w, h = floats[4 * r:4 * r + 4]
        if not (_valid_size(w) and _valid_size(h)):
            return out + bytes(16 - len(out))
        out += b''.join(struct.pack('!H', _milli(v)) for v in (x, y, w, h))
    return out


def _grid(data):
    out = bytearray(len(data) // 8)
    for k in range(len(out)):
        value = 0
        for i in range(8):
            value |= data[8 * k + i] << i
        out[k] = value & 0xFF
    return bytes(out)


# Structure layouts: the V30 form (NET_DVR_SetPositionRule) and the V41 form, whose rules are 620
# bytes apart and whose 56 copied bytes come from seven 8-byte pieces 32 bytes apart; the wire is
# the same (measured field by field for both).
POSITION_RULE_LAYOUTS = {
    'v30': {'read': 3236, 'stride': 392, 'copy': ((164, 56),), 'be32': 220, 'grid': 224, 'last': 384, 'head_third_byte': True},
    'v41': {'read': 5172, 'stride': 620, 'copy': tuple((164 + 32 * k, 8) for k in range(7)), 'be32': 388, 'grid': 392, 'last': 612,
            'head_third_byte': False},
}


def position_rule_wire(channel, position, structure, form='v30'):
    """Wire bytes 30.. (header bytes 30..31 + tail) of SetPositionRule (``form`` 'v30') or
    SetPositionRule_V41 ('v41') for this structure."""
    layout = POSITION_RULE_LAYOUTS[form]
    for value, name in ((channel, 'canale'), (position, 'posizione')):
        if type(value) is not int or not 0 <= value <= 0xFFFFFFFF:
            raise ValueError('Valore di %s non valido.' % name)
    size = max(POSITION_RULE_STRUCT, layout['read'])
    if type(structure) not in (bytes, bytearray) or len(structure) > size:
        raise ValueError('Struttura delle regole non valida (al massimo %d byte).' % size)
    # Only the structure size is read (the GetPositionRule output size): bytes past it are zero.
    v = struct.pack('<II', channel, position) + bytes(structure[:layout['read']]).ljust(size + 1024, bytes(1))
    out = bytearray(POSITION_RULE_WIRE_SIZE)
    for start, length, source, step in _RULE_HEAD:
        if source is None:
            out[start] = step
        else:
            out[start:start + length] = bytes(v[source + step * k] for k in range(length))
    if not layout['head_third_byte']:
        out[104] = 0  # the V41 form copies two bytes there, the V30 form three
    for rule in range(_RULES):
        i = 8 + _RULE_IN + layout['stride'] * rule; o = _RULE_OUT + _RULE_OUT_SIZE * rule
        out[o:o + 32] = v[i:i + 32]
        out[o + 32:o + 36] = v[i + 32:i + 36][::-1]
        out[o + 96:o + 98] = v[i + 128:i + 130]
        floats = struct.unpack_from('<8f', v, i + 132)
        out[o + 100:o + 116] = _rectangles(floats)
        at = o + 116
        for offset, length in layout['copy']:
            out[at:at + length] = v[i + offset:i + offset + length]; at += length
        out[o + 172:o + 176] = v[i + layout['be32']:i + layout['be32'] + 4][::-1]
        grid = _grid(v[i + layout['grid']:i + layout['grid'] + 160])
        out[o + 176:o + 188] = grid[:12]; out[o + 192:o + 200] = grid[12:]
        out[o + 208] = v[i + layout['last']] if rule < _RULES - 1 else 0  # rule 8: always zero (both forms)
    return bytes(out[:2]), bytes(out[2:])


def set_position_rule(device, channel, position, structure, *, form='v30', _allow_write=False):
    """SetPositionRule (form 'v30') / SetPositionRule_V41 ('v41'): one 0x100066 request in the
    measured form, never retried."""
    if _allow_write is not True:  # checked before any other argument
        raise devfam.OptInRequired('Scrittura: serve _allow_write=True esplicito.')
    bytes30, tail = position_rule_wire(channel, position, structure, form)
    packet = bytearray(device.command(POSITION_RULE_WIRE, tail))
    struct.pack_into('!I', packet, 4, devfam.FAMILY); packet[30:32] = bytes30
    _family, status, _returned, body = devfam._send_once(device, bytes(packet))
    if status == 1 and not body:
        return {'acknowledged': True, 'device_state_verified': False}
    if not body and status in POSITION_RULE_ERRORS:
        raise devfam.DevfamError('Regole rifiutate dal dispositivo (stato %d).' % status, outcome='acknowledged',
                                 sdk_error=POSITION_RULE_ERRORS[status])
    raise devfam.CommandUncertain('Conferma non misurata: rileggere prima di riprovare.')


# -- NET_DVR_GetPositionRule (reply -> structure) ------------------------------------------
# Measured (section 'position_rule_get'): request 0x100067 (channel and position as BE32, as in
# the devfam layouts); the reply body is the SetPositionRule wire from its size word on (1908
# bytes, BE32 1908 first). The SDK writes the 3236-byte structure back: copies inverse of the
# Set ones, each coordinate WORD as the float32 nearest WORD / 1000, each grid bit as a 0 / 1
# byte; the bytes listed in POSITION_RULE_UNTOUCHED are not written (the caller's content stays).
POSITION_RULE_GET_WIRE = 0x100067
POSITION_RULE_BODY = 1908
_VIEW_HEAD = ((0, 1, None, 244), (1, 1, None, 12), (4, 1, 4, 1), (8, 32, 8, 1), (40, 2, 41, -1), (42, 2, 43, -1), (44, 2, 45, -1),
              (46, 2, 47, -1), (88, 1, None, 76), (89, 1, None, 12), (92, 3, 92, 1), (96, 2, 97, -1), (98, 2, 99, -1), (100, 1, 100, 1))


def _untouched():
    runs = [(5, 8), (48, 88), (95, 96), (101, 108)]
    for rule in range(_RULES):
        s = _RULE_IN + _RULE_IN_SIZE * rule
        runs += [(s + 36, s + 128), (s + 130, s + 132), (s + 385, s + 392)]
    return tuple((a, min(b, POSITION_RULE_READ)) for a, b in runs if a < POSITION_RULE_READ)


POSITION_RULE_UNTOUCHED = _untouched()


def position_rule_view(body, form='v30'):
    """Reply body -> the structure the SDK writes: 3236 bytes for GetPositionRule ('v30', bytes it
    leaves untouched are zero), 5172 bytes for GetPositionRule_V41 ('v41', every byte written)."""
    layout = POSITION_RULE_LAYOUTS[form]
    if type(body) not in (bytes, bytearray) or len(body) != POSITION_RULE_BODY or struct.unpack_from('!I', body)[0] != POSITION_RULE_BODY:
        raise devfam.DevfamError('Risposta delle regole non riconosciuta.', outcome='acknowledged')
    b = bytes(body); out = bytearray(layout['read'])
    for start, length, source, step in _VIEW_HEAD:
        if source is None:
            if form == 'v30':  # the V41 structure keeps zero there
                out[start] = step
        else:
            if source == 92 and not layout['head_third_byte']:
                length = 2  # V41: two bytes, as in the Set form
            out[start:start + length] = bytes(b[source + step * k] for k in range(length))
    for rule in range(_RULES):
        i = _RULE_OUT - 10 + _RULE_OUT_SIZE * rule; s = _RULE_IN + layout['stride'] * rule
        out[s:s + 32] = b[i:i + 32]
        out[s + 32:s + 36] = b[i + 32:i + 36][::-1]
        out[s + 128:s + 130] = b[i + 96:i + 98]
        for k in range(8):
            word = struct.unpack_from('!H', b, i + 100 + 2 * k)[0]
            struct.pack_into('<f', out, s + 132 + 4 * k, _f32(word / 1000.0))
        at = i + 116
        for offset, length in layout['copy']:
            out[s + offset:s + offset + length] = b[at:at + length]; at += length
        out[s + layout['be32']:s + layout['be32'] + 4] = b[i + 172:i + 176][::-1]
        grid = b[i + 176:i + 188] + b[i + 192:i + 200]
        for k, value in enumerate(grid):
            for bit in range(8):
                out[s + layout['grid'] + 8 * k + bit] = (value >> bit) & 1
        if s + layout['last'] < layout['read'] and rule < _RULES - 1:
            out[s + layout['last']] = b[i + 208]  # rule 8: not written back (zero), as on the Set side
    return bytes(out)


POSITION_RULE_GET_ERRORS = {13: 23, 0: 9}


def get_position_rule(device, channel, position, form='v30'):
    """Read-only GetPositionRule: the 3236-byte structure as the SDK writes it (untouched bytes
    zero). Request 0x100067, tail BE32 channel + BE32 position; an empty ACK or a shorter body
    -> SDK error 6, a longer one -> 43, status 13 / 0 -> 23 / 9 (devfam capture)."""
    for value, name in ((channel, 'canale'), (position, 'posizione')):
        if type(value) is not int or not 0 <= value <= 0xFFFFFFFF:
            raise ValueError('Valore di %s non valido.' % name)
    packet = bytearray(device.command(POSITION_RULE_GET_WIRE, struct.pack('!II', channel, position)))
    struct.pack_into('!I', packet, 4, devfam.FAMILY)
    try:
        _family, status, _returned, body = devfam._send_once(device, bytes(packet))
    except devfam.CommandUncertain:
        raise devfam.DevfamError('Lettura non completata.', outcome='uncertain') from None
    if status != 1:
        raise devfam.DevfamError('Richiesta rifiutata dal dispositivo (stato %d).' % status, outcome='acknowledged',
                                 sdk_error=POSITION_RULE_GET_ERRORS.get(status))
    if len(body) > POSITION_RULE_BODY:
        raise devfam.DevfamError('Risposta piu\' lunga della struttura (errore SDK 43).', outcome='acknowledged', sdk_error=43)
    if len(body) < POSITION_RULE_BODY:
        raise devfam.DevfamError('Risposta piu\' corta della struttura (errore SDK 6).', outcome='acknowledged', sdk_error=6)
    return position_rule_view(body, form)


# -- smart picture search results (NET_DVR_FindNextSmartPicture) ----------------------------
# Measured on the loopback bench (section 'smart_picture' of tools/rest_functions_sdk_capture.py,
# 2026-11-30): after the SmartSearchPicture open, block 27 carries a BE32 count (zero only turns
# the final state into 1001) and 368-byte records; a partial record is ignored, several blocks
# add up, each record is one FindNextSmartPicture result (state 1000). The SDK writes 368 bytes
# per result: copies, swapped WORDs, a BE32 made little endian, then a union selected by the BE
# WORD at 76 (see smart_picture_view), the rest zero. (The earlier "184-byte entries" were half
# records: two of them make one; the "nothing written" came from a handle closed too early.)
SMART_PICTURE_RECORD = 368


def _milli_floats(out, at, record, source, count):
    for k in range(count):
        struct.pack_into('<f', out, at + 4 * k, _f32(struct.unpack_from('!H', record, source + 2 * k)[0] / 1000.0))


def smart_picture_view(record):
    """One 368-byte result record -> the 368 bytes FindNextSmartPicture writes.

    The BE WORD at record offset 76 selects the result union (measured for every value 0..24):
    0 -> the full form below; 1, 2 -> a BE32 at 80 and four coordinates at 84..91; 3..20 -> four
    coordinates at 80..87 (19 adds the BE WORD at 88 as a little-endian WORD at output 96);
    21 and above -> nothing there. Coordinates are BE16 thousandths written as float32."""
    if type(record) not in (bytes, bytearray) or len(record) != SMART_PICTURE_RECORD:
        raise ValueError('Record di ricerca immagini non valido (368 byte).')
    r = bytes(record); out = bytearray(SMART_PICTURE_RECORD)
    out[0:64] = r[0:64]
    out[64], out[65] = r[65], r[64]
    out[66:72] = r[66:72]
    out[72:76] = r[72:76][::-1]
    out[76], out[77] = r[77], r[76]
    out[336:339] = r[336:339]
    kind = (r[76] << 8) | r[77]
    if kind == 0:
        out[80:86] = r[80:86]
        word = (r[90] << 8) | r[91]
        if word:
            out[86] = word if word <= 255 else 0xFD
            out[90:92] = struct.pack('<H', word)
        else:
            out[86] = out[90] = r[86]
        out[87] = r[87]; out[88] = r[88]
        out[104:112] = r[108:116]
        _milli_floats(out, 128, r, 120, 4)
        out[144:176] = r[128:160]
    elif kind in (1, 2):
        out[80:84] = r[80:84][::-1]
        _milli_floats(out, 84, r, 84, 4)
    elif 3 <= kind <= 20:
        _milli_floats(out, 80, r, 80, 4)
        if kind == 19:
            out[96], out[97] = r[89], r[88]
    return bytes(out)


def smart_picture_records(blocks):
    """(kind, payload) blocks after the open ACK -> (result records, final FindNext state): every
    complete 368-byte record of every block 27 (a partial one is ignored), then 1003, or 1001 when
    no block 27 had a nonzero count (records are still delivered)."""
    records = []; counted = False
    for kind, payload in blocks:
        if kind != 27 or len(payload) < 4:
            continue
        counted = counted or struct.unpack_from('!I', payload)[0] != 0
        body = payload[4:]
        records += [body[k:k + SMART_PICTURE_RECORD] for k in range(0, len(body) - SMART_PICTURE_RECORD + 1, SMART_PICTURE_RECORD)]
    return records, (devfam.FIND_NO_MORE if counted else devfam.FIND_NO_FILE)


def smart_search_picture(device, structure):
    """SmartSearchPicture + FindNextSmartPicture: every result as the SDK writes it (read only).
    Reply shape measured: positive ACK, block 25, blocks 27, block 26; anything else fails closed."""
    packet = devfam.request(device, 'NET_DVR_SmartSearchPicture', {}, structure)
    blocks = []; total = 0
    try:
        with device.wire() as wire:
            wire.send(packet)
            _family, status, _returned, body = wire.frame()
            if status != 1 or body:
                raise devfam.DevfamError('Ricerca rifiutata dal dispositivo (stato %d).' % status, outcome='acknowledged')
            kind, payload = wire.block()
            if kind != 25 or payload:
                raise devfam.DevfamError('Elenco dei risultati non riconosciuto.', outcome='acknowledged')
            while True:
                kind, payload = wire.block(); total += 8 + len(payload)
                if total > devfam.MAX_SEARCH_BYTES:
                    raise devfam.DevfamError('Troppi risultati.', outcome='acknowledged')
                if kind == 26 and not payload:
                    break
                if kind != 27:
                    raise devfam.DevfamError('Elenco dei risultati non riconosciuto.', outcome='acknowledged')
                blocks.append((kind, payload))
    except devfam.native.NativeError:
        raise devfam.DevfamError('Ricerca non completata.', outcome='uncertain') from None
    records, final = smart_picture_records(blocks)
    return {'entries': [smart_picture_view(record) for record in records], 'final_state': final}


# -- background picture (NET_DVR_FindBackgroundPic) ---------------------------------------
# Measured on the loopback bench (tools/rest_functions_sdk_capture.py section 'background_pic',
# 2026-11-30). Prototype (user, channel, picture buffer, pointer to a DWORD length): the SDK sends
# 0x115009 with the BE32 channel and, on a positive reply, copies the picture into the buffer
# and writes its length. It gets no buffer size: a picture larger than the caller's buffer
# overruns it (the heap corruption of the earlier probe). Reply body: BE32 picture length S,
# then the picture; the SDK copies S bytes from body offset 4 (S larger than the bytes sent ->
# it reads past them; a body of 1..3 bytes or S = 0xFFFFFFFF crashed it), bytes after the
# picture are ignored; an empty body -> TRUE with length 0. Status 0 / 2 / 13 / 23 -> 9 / 2 /
# 23 / 49. Natively a body shorter than 4 + S or of 1..3 bytes is refused.
BACKGROUND_PIC_WIRE = 0x115009
BACKGROUND_PIC_ERRORS = {0: 9, 2: 2, 13: 23, 23: 49}


def background_pic_tail(channel):
    if type(channel) is not int or not -2 ** 31 <= channel < 2 ** 31:
        raise ValueError('Canale non valido (intero a 32 bit).')
    return b'\x00\x00', struct.pack('!i', channel)


def background_pic_from_reply(status, body):
    """The picture FindBackgroundPic copies for this reply, or the SDK error."""
    if status != 1:
        raise devfam.DevfamError('Immagine di sfondo rifiutata (stato %d).' % status, outcome='acknowledged',
                                 sdk_error=BACKGROUND_PIC_ERRORS.get(status))
    if not body:
        return b''
    if len(body) < 4:
        raise devfam.DevfamError("Risposta di 1..3 byte: l'SDK va in errore di accesso, qui e' rifiutata.", outcome='acknowledged')
    size = struct.unpack_from('!I', body)[0]
    if size > len(body) - 4:
        raise devfam.DevfamError("Immagine piu' corta della lunghezza dichiarata (l'SDK legge oltre).", outcome='acknowledged')
    return bytes(body[4:4 + size])


def find_background_pic(device, channel):
    """Read-only: the background picture of ``channel`` (one request, never retried)."""
    bytes30, tail = background_pic_tail(channel)
    packet = bytearray(device.command(BACKGROUND_PIC_WIRE, tail))
    struct.pack_into('!I', packet, 4, devfam.FAMILY); packet[30:32] = bytes30
    try:
        _family, status, _returned, body = devfam._send_once(device, bytes(packet))
    except devfam.CommandUncertain:
        raise devfam.DevfamError("Lettura dell'immagine di sfondo non completata.", outcome='uncertain') from None
    return background_pic_from_reply(status, body)


# -- calibration check (NET_DVR_VerifyCalibration) ---------------------------------------
# Measured on the loopback bench (tools/rest_functions_sdk_capture.py section
# 'verify_calibration', 2026-11-30). Prototype (user, command, channel, input, input size,
# output, output size): the earlier "pointer bits on the wire" were the channel argument. Input
# or output size 0 and commands other than 1..3 -> 17 with nothing sent. Command 1 sends
# 0x100084 with the BE32 channel and the floats at input 0 and 4 as WORD thousandths (_milli);
# commands 2 and 3 send 0x100085 with the BE32 channel, input byte 0, three zero bytes, the
# floats at input 4, 8, 12, 16 as WORD thousandths and the float at 20 as a BE32 thousandths
# rounded half up (int(f32(f32(x * 1000) + 0.5))); bytes from 24 on are not read. Reply:
# command 1 needs exactly 8 bytes (four BE16 thousandths -> four floats written), commands 2 / 3
# exactly 4 (a BE32 thousandths, made a float before the division -> one float); a shorter body ->
# 6, a longer one -> 43; status 0 / 2 / 13 / 23 -> 9 / 2 / 23 / 49. The output size is not
# checked beyond 0 (16 bytes are written into a 3-byte output): the native side returns the
# floats instead.
VERIFY_CALIBRATION_WIRES = {1: 0x100084, 2: 0x100085, 3: 0x100085}
VERIFY_CALIBRATION_ERRORS = {0: 9, 2: 2, 13: 23, 23: 49}


def verify_calibration_tail(command, channel, data):
    """(bytes 30..31, tail) of the request; ``data``: the input structure bytes (8 for command 1,
    24 for commands 2 and 3; missing bytes count as zero)."""
    if type(command) is not int or command not in VERIFY_CALIBRATION_WIRES:
        raise ValueError('Comando di verifica non valido (1..3; altri -> errore SDK 17).')
    if type(channel) is not int or not -2 ** 31 <= channel < 2 ** 31:
        raise ValueError('Canale non valido (intero a 32 bit).')
    if type(data) not in (bytes, bytearray) or not data:
        raise ValueError('Ingresso vuoto (dimensione 0 -> errore SDK 17).')
    data = bytes(data[:24]).ljust(24, b'\0')
    if command == 1:
        floats = struct.unpack_from('<2f', data)
        return b'\x00\x00', struct.pack('!i2H', channel, *(_milli(v) for v in floats))
    floats = struct.unpack_from('<5f', data, 4)
    words = [_milli(v) for v in floats[:4]]
    last = _int64(_f32(_f32(floats[4] * 1000.0) + 0.5)) & 0xFFFFFFFF  # rounded half up, then truncated
    return b'\x00\x00', struct.pack('!iB3x4HI', channel, data[0], *words, last)


def verify_calibration_result(command, status, body):
    """The output bytes VerifyCalibration writes (16 for command 1, 4 for 2 / 3), or the SDK error."""
    if status != 1:
        raise devfam.DevfamError('Verifica rifiutata dal dispositivo (stato %d).' % status, outcome='acknowledged',
                                 sdk_error=VERIFY_CALIBRATION_ERRORS.get(status))
    size = 8 if command == 1 else 4
    if len(body) != size:
        raise devfam.DevfamError('Risposta di %d byte invece di %d.' % (len(body), size), outcome='acknowledged',
                                 sdk_error=6 if len(body) < size else 43)
    if command == 1:
        return struct.pack('<4f', *(_f32(v / 1000.0) for v in struct.unpack('!4H', body)))
    return struct.pack('<f', _f32(_f32(struct.unpack('!I', body)[0]) / 1000.0))  # the DWORD is made a float first


def verify_calibration(device, command, channel, data):
    """Read-only calibration check: the floats the SDK would write (one request, never retried)."""
    bytes30, tail = verify_calibration_tail(command, channel, data)
    packet = bytearray(device.command(VERIFY_CALIBRATION_WIRES[command], tail))
    struct.pack_into('!I', packet, 4, devfam.FAMILY); packet[30:32] = bytes30
    try:
        _family, status, _returned, body = devfam._send_once(device, bytes(packet))
    except devfam.CommandUncertain:
        raise devfam.DevfamError('Verifica non completata.', outcome='uncertain') from None
    out = verify_calibration_result(command, status, body)
    return list(struct.unpack('<%df' % (len(out) // 4), out))
