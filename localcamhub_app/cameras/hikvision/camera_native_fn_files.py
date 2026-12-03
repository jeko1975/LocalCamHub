# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Private native file transfers of the maintenance family: configuration file, upgrade,
upload and download sessions. Serializers, stream framing and state machines.

Never selected by production HTTP or the worker; it does not load the vendor SDK. Every
form here was measured black-box on the loopback bench of tools/sdk_oracle.py
(tools/fn_maintenance_sdk_capture.py, fixture test_fn_maintenance_sdk_fixtures.json,
2026-11-27) with synthetic data only; no camera was contacted.

Configuration file (GetConfigFile/_EX/_V30, SetConfigFile/_EX):

* read: request 0x20a00 without tail; the device answers ONE frame whose body is the
  file (status 1; the fourth header word is ignored by the SDK). The SDK copies it into the
  caller buffer (error 43 when the buffer is smaller, nothing written beyond it) and _V30
  reports the length. Header-only status 0 -> SDK error 9, 2 -> 2, 3 -> 1, 13 -> 23; a closed
  connection -> 9. GetConfigFile writes the body to a file (folder missing -> 34).
* write: request 0x20a01 with the BE32 file length as tail, IMMEDIATELY followed by the
  raw file bytes on the same connection (the SDK does not wait for an answer before
  streaming); then one reply: the positive ACK -> TRUE, status 13 -> 23. Length 0 -> 17
  locally. Writing a configuration file replaces the device configuration: destructive,
  ``_allow_destructive=True`` is required before anything else is checked.

Nothing here was sent to a real camera; field meaning of the configuration file is opaque.
"""
import struct

from localcamhub_app.cameras.hikvision.camera_native_fn_common import FunctionError as MaintenanceError, NotMeasured, OptInRequired

CONFIG_GET = 0x20a00
CONFIG_SET = 0x20a01
MAX_CONFIG_BYTES = 64 * 1024 * 1024
STATUS_ERRORS = {0: 9, 2: 2, 3: 1, 13: 23}  # header-only status -> SDK error, measured
SDK_PARAMETER_ERROR = 17
SDK_BUFFER_SMALL = 43
SDK_CLOSED = 9


class FileTransferError(MaintenanceError):
    pass


class UnmeasuredReply(FileTransferError):
    def __init__(self, message):
        super().__init__(message, outcome='uncertain')


def _require(flag, keyword):
    if flag is not True:
        raise OptInRequired('Operazione protetta: serve %s=True esplicito.' % keyword)


def read_frame(wire, limit=MAX_CONFIG_BYTES + 16):
    size, family, status, returned = struct.unpack('!4I', wire.read(16))
    if not 16 <= size <= limit:
        raise UnmeasuredReply('Intestazione di risposta non misurata.')
    return family, status, returned, wire.read(size - 16)


def status_error(status, body):
    """SDK error for a header-only refusal, or None when the status is not measured."""
    if not body and status in STATUS_ERRORS:
        return STATUS_ERRORS[status]
    return None


# ---------------------------------------------------------------- configuration file

def config_get_request(device):
    return device.command(CONFIG_GET)


def config_from_reply(frame, capacity=MAX_CONFIG_BYTES):
    """SDK result of GetConfigFile_V30/_EX for one reply frame: the file bytes."""
    _family, status, _returned, body = frame
    if type(capacity) is not int or capacity < 0:
        raise FileTransferError('Buffer non valido.', sdk_error=SDK_PARAMETER_ERROR)
    if status != 1:
        error = status_error(status, body)
        if error is None:
            raise UnmeasuredReply('Risposta al file di configurazione non misurata.')
        raise FileTransferError('File di configurazione rifiutato dal dispositivo.', outcome='acknowledged', sdk_error=error)
    if len(body) > capacity:
        raise FileTransferError('Buffer troppo piccolo per il file di configurazione.', outcome='acknowledged', sdk_error=SDK_BUFFER_SMALL)
    return bytes(body)


def get_config_file(device, capacity=MAX_CONFIG_BYTES):
    """GetConfigFile_V30 equivalent: one request, one frame, no retry."""
    with device.wire() as wire:
        wire.send(config_get_request(device))
        return config_from_reply(read_frame(wire), capacity)


def save_config_file(device, path):
    """GetConfigFile equivalent: the file bytes written to ``path`` (folder must exist)."""
    from pathlib import Path
    target = Path(path)
    if not target.parent.is_dir():
        raise FileTransferError('Cartella di destinazione inesistente.', sdk_error=34)
    data = get_config_file(device)
    target.write_bytes(data)
    return len(data)


def config_set_packets(device, data):
    """Request (BE32 length tail) followed by the raw file bytes, as the SDK streams them."""
    if type(data) not in (bytes, bytearray) or not data:
        raise FileTransferError('File di configurazione vuoto o non valido.', sdk_error=SDK_PARAMETER_ERROR)
    if len(data) > MAX_CONFIG_BYTES:
        raise FileTransferError('File di configurazione oltre il limite.', sdk_error=SDK_PARAMETER_ERROR)
    return device.command(CONFIG_SET, struct.pack('!I', len(data))) + bytes(data)


def set_config_file(device, data, *, _allow_destructive=False):
    """SetConfigFile_EX equivalent. One attempt; an unclear outcome is never retried."""
    _require(_allow_destructive, '_allow_destructive')
    stream = config_set_packets(device, data)
    from localcamhub_app.cameras.hikvision import camera_native as native
    stage = 'connect'
    try:
        with device.wire() as wire:
            stage = 'send'
            wire.send(stream)
            stage = 'reply'
            frame = read_frame(wire, 1024)
    except native.NativeError:
        if stage == 'connect':
            raise FileTransferError('Collegamento non riuscito: nessun file inviato.') from None
        raise UnmeasuredReply('Esito dell\'invio incerto: rileggere prima di riprovare.') from None
    _family, status, returned, body = frame
    if (status, returned, body) == (1, 0, b''):
        return {'acknowledged': True, 'bytes': len(data), 'device_state_verified': False}
    error = status_error(status, body)
    if error is not None and status != 0:
        raise FileTransferError('File di configurazione rifiutato.', outcome='acknowledged', sdk_error=error)
    raise UnmeasuredReply('Conferma non misurata: rileggere prima di riprovare.')


# ---------------------------------------------------------------- upgrade
#
# Measured sequences (Upgrade, Upgrade_V40 type 0/1, AdapterUpgrade):
# * Upgrade / Upgrade_V40 type 0: 0x113028 (raw LE32 1 as tail), then 0x11124c (no tail).
#   When the device refuses 0x11124c with header-only status 13 the SDK falls back to the
#   legacy form: 0x111163 (no tail), then 0x30b00. When 0x11124c is acknowledged the SDK uses
#   a newer form (0x11124d: BE32 length + the first 40 bytes of the file, then a stream whose
#   framing was not measured): the native client stops BEFORE 0x11124d.
# * Upgrade_V40 type 1 and AdapterUpgrade: 0x111163, then 0x30b01.
# * After the positive ACK of 0x30b00/0x30b01 the SDK streams BE32(length + 4) followed by
#   the file on the same connection; the device then sends one 8-byte block: kind 1 ->
#   GetUpgradeState 1 and GetUpgradeProgress 100; any other kind -> state 3. Before it: state
#   2, progress 0; GetUpgradeStep 0 with sub-progress 0 on this form.
# * Upgrade_V40 types 2..5 -> 17 locally; a missing file -> 35; status 13 on 0x30b01 -> 23.

UPGRADE_QUERY = 0x113028
UPGRADE_CAPABILITY = 0x11124c
UPGRADE_NEW_START = 0x11124d
UPGRADE_PREPARE = 0x111163
UPGRADE_LEGACY = 0x30b00
UPGRADE_ADAPTER = 0x30b01
UPGRADE_STATE_SUCCESS, UPGRADE_STATE_RUNNING, UPGRADE_STATE_FAILED = 1, 2, 3
MAX_FIRMWARE_BYTES = 512 * 1024 * 1024


def upgrade_stream(data):
    if type(data) not in (bytes, bytearray) or not data or len(data) > MAX_FIRMWARE_BYTES:
        raise FileTransferError('File di aggiornamento non valido.', sdk_error=SDK_PARAMETER_ERROR)
    return struct.pack('!I', len(data) + 4) + bytes(data)


def upgrade_state(kind):
    """(GetUpgradeState, GetUpgradeProgress) after the device's end block of ``kind``."""
    if kind is None:
        return UPGRADE_STATE_RUNNING, 0
    return (UPGRADE_STATE_SUCCESS, 100) if kind == 1 else (UPGRADE_STATE_FAILED, 0)


def upgrade_sequence(upgrade_type, legacy_fallback=True):
    """Wire commands the SDK sends, in order, before streaming (type 0 or 1)."""
    if upgrade_type == 1:
        return [(UPGRADE_PREPARE, b''), (UPGRADE_ADAPTER, b'')]
    if upgrade_type == 0:
        head = [(UPGRADE_QUERY, struct.pack('<I', 1)), (UPGRADE_CAPABILITY, b'')]
        return head + ([(UPGRADE_PREPARE, b''), (UPGRADE_LEGACY, b'')] if legacy_fallback else [])
    raise FileTransferError('Tipo di aggiornamento non misurato.', sdk_error=SDK_PARAMETER_ERROR)


def _ack_or_raise(frame):
    _family, status, returned, body = frame
    if (status, returned, body) == (1, 0, b''):
        return
    error = status_error(status, body)
    if error is not None and status != 0:
        raise FileTransferError('Richiesta rifiutata dal dispositivo.', outcome='acknowledged', sdk_error=error)
    raise UnmeasuredReply('Risposta non misurata: rileggere prima di riprovare.')


def upgrade(device, data, upgrade_type=1, *, _allow_destructive=False):
    """Firmware upgrade (legacy/adapter form only). Destructive; never retried."""
    _require(_allow_destructive, '_allow_destructive')
    stream = upgrade_stream(data)
    if upgrade_type == 0:
        status = body = None
        for command, tail in upgrade_sequence(0, legacy_fallback=False):
            with device.wire() as wire:
                wire.send(device.command(command, tail))
                _family, status, _returned, body = read_frame(wire, 4096)
        if (status, body) != (13, b''):
            raise NotMeasured('Forma di aggiornamento recente (0x11124d) non misurata: nessun file inviato.')
        steps = [(UPGRADE_PREPARE, b''), (UPGRADE_LEGACY, b'')]
    elif upgrade_type == 1:
        steps = upgrade_sequence(1)
    else:
        raise FileTransferError('Tipo di aggiornamento non misurato.', sdk_error=SDK_PARAMETER_ERROR)
    with device.wire() as wire:
        wire.send(device.command(*steps[0]))
        _ack_or_raise(read_frame(wire, 4096))
    with device.wire() as wire:
        wire.send(device.command(*steps[1]))
        _ack_or_raise(read_frame(wire, 4096))
        wire.send(stream)
        size, kind = struct.unpack('!2I', wire.read(8))
        if size != 8:
            raise UnmeasuredReply('Esito dell\'aggiornamento non misurato.')
    state, progress = upgrade_state(kind)
    return {'state': state, 'progress': progress, 'device_state_verified': False}


def upgrade_v50(device, upgrade_type, data, *, _allow_destructive=False):
    """Upgrade_V50(lUserID, NET_DVR_UPGRADE_PARAM*) equivalent.

    Measured (case ``upgrade_v50``): dwUpgradeType is the LE32 at offset 0 and the file name
    pointer is at offset 8 (x64); types 0 and 1 send exactly the Upgrade_V40 sequences and
    stream; type >= 2 and a NULL structure -> 17 locally. The newer form after an
    acknowledged 0x11124c (0x11124d, first chunk BE32 1028 + file[40:1064], later chunks not
    seen on the bench) is refused like in ``upgrade``.
    """
    _require(_allow_destructive, '_allow_destructive')
    if upgrade_type not in (0, 1):
        raise FileTransferError('Tipo di aggiornamento non valido.', sdk_error=SDK_PARAMETER_ERROR)
    return upgrade(device, data, upgrade_type, _allow_destructive=True)


# ---------------------------------------------------------------- StartUpgrade (request and reply)
#
# Measured (case ``start_upgrade``): StartUpgrade(lUserID, struct*, out*, outLen) accepts only a
# structure whose LE32 dwSize is 56 (every other size 0..4096 -> 6 locally, NULL -> 17); it sends
# 0x1119cb with a 56-byte tail: BE32 56, the DWORDs at structure offsets 4 and 8 as BE32, then
# 44 zero bytes (index-pattern map, checked on zero/0xFF/random structures). Replies: status 1
# (with or without a body) -> a handle; header-only 13 -> 23, 0 -> 9, 2 -> 2, 23 -> 49; closed
# connection -> 9. Nothing is streamed after the ACK; GetUpgradeState/Progress on the handle
# answer -1 (error 12): the handle is not an Upgrade handle. A block sent after the ACK crashed
# the SDK. StopUpgrade (lUserID, struct*) sends 0x1119cb too, but no reply made it TRUE
# (round 18, 2026-12-01: ACK -> 12 set by the SDK, no reply -> 10, 0 -> 9, 13 -> 23; any
# DWORD at 4, 0 included, is sent; during an Upgrade_V40 transfer it goes out on its own
# connection and the transfer goes on untouched - CloseUpgradeHandle is what stops it).

START_UPGRADE = 0x1119cb
START_UPGRADE_SIZE = 56
START_UPGRADE_STATUS_ERRORS = {13: 23, 0: 9, 2: 2, 23: 49}


def start_upgrade_tail(structure):
    if structure is None:
        raise FileTransferError('Struttura assente.', sdk_error=SDK_PARAMETER_ERROR)
    if type(structure) not in (bytes, bytearray) or len(structure) < 12 or struct.unpack_from('<I', structure)[0] != START_UPGRADE_SIZE:
        raise FileTransferError('dwSize diverso da 56.', sdk_error=6)
    first, second = struct.unpack_from('<II', structure, 4)
    return struct.pack('!III', START_UPGRADE_SIZE, first, second) + bytes(44)


def start_upgrade(device, structure, *, _allow_destructive=False):
    """StartUpgrade equivalent: one request, never retried. Destructive class (device upgrade)."""
    _require(_allow_destructive, '_allow_destructive')
    packet = device.command(START_UPGRADE, start_upgrade_tail(structure))
    from localcamhub_app.cameras.hikvision import camera_native as native
    stage = 'connect'
    try:
        with device.wire() as wire:
            stage = 'send'
            wire.send(packet)
            stage = 'reply'
            _family, status, _returned, body = read_frame(wire, 4096)
    except native.NativeError:
        if stage == 'connect':
            raise FileTransferError('Collegamento non riuscito: nessuna richiesta inviata.') from None
        raise UnmeasuredReply('Connessione chiusa prima della risposta: rileggere prima di riprovare.') from None
    if status == 1:
        return {'acknowledged': True, 'device_state_verified': False}
    if not body and status in START_UPGRADE_STATUS_ERRORS:
        raise FileTransferError('Avvio aggiornamento rifiutato.', outcome='acknowledged', sdk_error=START_UPGRADE_STATUS_ERRORS[status])
    raise UnmeasuredReply('Risposta a StartUpgrade non misurata: rileggere prima di riprovare.')


def stop_upgrade_tail(structure):
    """Tail StopUpgrade sends (BE32 56, DWORDs at 4 and 8 as BE32, then bytes 12..55 as given);
    the SDK needs dwSize 56 (else 17; a zero DWORD at 4 is sent too). No sender: success not found."""
    if type(structure) not in (bytes, bytearray) or len(structure) != START_UPGRADE_SIZE or \
            struct.unpack_from('<I', structure)[0] != START_UPGRADE_SIZE:
        raise FileTransferError('Struttura di StopUpgrade non valida.', sdk_error=SDK_PARAMETER_ERROR)
    first, second = struct.unpack_from('<II', structure, 4)
    return struct.pack('!III', START_UPGRADE_SIZE, first, second) + bytes(structure[12:])


# ---------------------------------------------------------------- upload / download

from localcamhub_app.cameras.hikvision.camera_native_fn_layouts import DOWNLOAD_TYPES, UPLOAD_TYPES  # noqa: E402

UPLOAD_STATE_SUCCESS, UPLOAD_STATE_RUNNING, UPLOAD_STATE_FAILED = 1, 2, 3


def transfer_tail(form, name=b'', size=0, value=0):
    """Request tail of an UploadFile_V40/StartDownload form (see camera_native_fn_layouts)."""
    if form == 'none':
        return b''
    if form == 'size':
        return struct.pack('!I', size)
    if form == 'name36_size':
        return name[:36].ljust(36, b'\0') + struct.pack('!I', size)
    if form == 'name64_size':
        return name[:64].ljust(64, b'\0') + struct.pack('!I', size)
    if form == 'size_name64':
        return struct.pack('!I', size) + name[:64].ljust(64, b'\0')
    if form == 'input4':
        return struct.pack('<I', value)
    if form == 'input_be32':
        return struct.pack('!I', value)
    if form == 'input_be32_size':
        return struct.pack('!II', value, size)
    if form == 'h72_size_name64':
        return struct.pack('!HHI', 72, 0, size) + name[:64].ljust(64, b'\0')
    raise ValueError('Forma sconosciuta.')


def upload_request(device, upload_type, name, size, input_value=0):
    """UploadFile_V40 request: ``name`` is the file's base name (bytes), truncated as the SDK does."""
    row = UPLOAD_TYPES.get(upload_type)
    if row is None:
        raise FileTransferError('Tipo di caricamento non misurato.', sdk_error=SDK_PARAMETER_ERROR)
    if type(name) is not bytes or b'\0' in name or type(size) is not int or not 0 <= size <= 0xFFFFFFFF:
        raise FileTransferError('Nome o dimensione non validi.', sdk_error=SDK_PARAMETER_ERROR)
    return device.command(row[0], transfer_tail(row[1], name, size, input_value))


def upload_stream(data):
    """Measured for type 3: BE32 length + the file bytes, sent after the positive ACK."""
    if type(data) not in (bytes, bytearray) or len(data) > MAX_CONFIG_BYTES:
        raise FileTransferError('File non valido.', sdk_error=SDK_PARAMETER_ERROR)
    return struct.pack('!I', len(data)) + bytes(data)


def upload_state(kind):
    """(GetUploadState, progress): None = data sent, no end block yet (2, 99)."""
    if kind is None:
        return UPLOAD_STATE_RUNNING, 99
    return (UPLOAD_STATE_SUCCESS, 100) if kind == 1 else (UPLOAD_STATE_FAILED, 99)


def upload(device, upload_type, name, data, *, _allow_destructive=False):
    """UploadFile_V40 for the measured stream form (type 3 only). Destructive-class."""
    _require(_allow_destructive, '_allow_destructive')
    if upload_type != 3:
        raise NotMeasured('Flusso di caricamento misurato solo per il tipo 3.')
    request = upload_request(device, upload_type, name, len(data))
    stream = upload_stream(data)
    with device.wire() as wire:
        wire.send(request)
        _ack_or_raise(read_frame(wire, 4096))
        wire.send(stream)
        size, kind = struct.unpack('!2I', wire.read(8))
        if size < 8:
            raise UnmeasuredReply('Esito del caricamento non misurato.')
        if size > 8:
            wire.read(size - 8)
    state, progress = upload_state(kind)
    return {'state': state, 'progress': progress, 'device_state_verified': False}


# UploadSend / GetUploadResult (case ``upload_send``): UploadSend(handle, NET_DVR_SEND_PARAM_IN*,
# out) sends, on the upload connection, BE32 length + the bytes pointed to by the QWORD at
# offset 0, length = the DWORD at offset 8 (fields 12..127 had no effect); two calls append two
# frames. Every UploadSend issued right after the start ACK reached the device BEFORE the file
# stream of UploadFile_V40 (BE32 length + file), for the 27 types below. Type 25: UploadSend ->
# 12; types 43 and 46 stream a different form: refused natively. GetUploadResult(handle, out,
# size), sizes 0..1096 and 4096 tried: 384 and 652 -> TRUE and the whole buffer zeroed, other
# sizes >= 500 -> TRUE and 240 zero bytes, below 500 -> 17; the content stayed zero whatever
# end block the device sent (1, 2 or none).
UPLOAD_SEND_TYPES = frozenset((3, 7, 8, 11, 12, 13, 16, 18, 22, 23, 26, 28, 29, 30, 31, 32, 33, 37, 40, 45, 53, 54, 56, 57, 61, 63, 64))
UPLOAD_RESULT_EXACT = (384, 652)  # buffer zeroed entirely
UPLOAD_RESULT_LARGE_MIN, UPLOAD_RESULT_LARGE_BYTES, UPLOAD_RESULT_MEASURED_MAX = 500, 240, 1096


def upload_send_frame(data):
    """Bytes UploadSend puts on the upload connection for ``data``."""
    if type(data) not in (bytes, bytearray) or len(data) > MAX_CONFIG_BYTES:
        raise FileTransferError('Dati non validi.', sdk_error=SDK_PARAMETER_ERROR)
    return struct.pack('!I', len(data)) + bytes(data)


def upload_result(capacity):
    """GetUploadResult output for a buffer of ``capacity`` bytes, as measured (zeros)."""
    if type(capacity) is not int or capacity < 0:
        raise FileTransferError('Dimensione non valida.', sdk_error=SDK_PARAMETER_ERROR)
    if capacity in UPLOAD_RESULT_EXACT:
        return bytes(capacity)
    if UPLOAD_RESULT_LARGE_MIN <= capacity <= UPLOAD_RESULT_MEASURED_MAX or capacity == 4096:
        return bytes(UPLOAD_RESULT_LARGE_BYTES)
    if capacity > UPLOAD_RESULT_MEASURED_MAX:
        raise NotMeasured('Dimensione del buffer del risultato non misurata.')
    raise FileTransferError('Buffer del risultato non accettato.', sdk_error=SDK_PARAMETER_ERROR)


def upload_with_sends(device, upload_type, name, file_data, sends, *, _allow_destructive=False):
    """UploadFile_V40 + UploadSend in the measured order (send frames, then the file stream),
    then the end block as in ``upload``. Destructive-class; one attempt, never retried."""
    _require(_allow_destructive, '_allow_destructive')
    if upload_type not in UPLOAD_SEND_TYPES:
        raise NotMeasured('UploadSend non misurato per questo tipo di caricamento.')
    request = upload_request(device, upload_type, name, len(file_data))
    stream = b''.join(upload_send_frame(item) for item in sends) + upload_stream(file_data)
    with device.wire() as wire:
        wire.send(request)
        _ack_or_raise(read_frame(wire, 4096))
        wire.send(stream)
        size, kind = struct.unpack('!2I', wire.read(8))
        if size < 8:
            raise UnmeasuredReply('Esito del caricamento non misurato.')
        if size > 8:
            wire.read(size - 8)
    state, progress = upload_state(kind)
    return {'state': state, 'progress': progress, 'device_state_verified': False}


# Legacy UploadFile(lUserID, dwType, sFileName) (case ``upload_legacy``, types 0..63, four file
# contents): the result depends on the type only. Type 25 sends 0x11619f without a tail and
# without reading the file (a missing file is accepted) and streams nothing after the ACK;
# GetUploadState is then 2/0, after end block 1 -> 1/0, block 2 -> 3/0. Status 13 -> 23, 0 -> 9,
# a closed connection -> 9. The types below -> 35 locally; every other type -> 17.
LEGACY_UPLOAD_COMMAND, LEGACY_UPLOAD_TYPE = 0x11619f, 25
LEGACY_UPLOAD_FILE_ERROR_TYPES = frozenset((1, 3, 5, 7, 8, 10, 12, 20, 22, 23, 28, 29, 31, 33, 35, 36, 37, 40, 41, 44, 45, 47, 48, 51, 57, 63))
LEGACY_UPLOAD_STATUS_ERRORS = {13: 23, 0: 9}


def legacy_upload_request(device, upload_type):
    if upload_type == LEGACY_UPLOAD_TYPE:
        return device.command(LEGACY_UPLOAD_COMMAND)
    if type(upload_type) is int and upload_type in LEGACY_UPLOAD_FILE_ERROR_TYPES:
        raise FileTransferError('Tipo di caricamento rifiutato (file).', sdk_error=35)
    raise FileTransferError('Tipo di caricamento non valido.', sdk_error=SDK_PARAMETER_ERROR)


def legacy_upload(device, upload_type=LEGACY_UPLOAD_TYPE, *, _allow_destructive=False):
    """Legacy UploadFile equivalent for type 25: request, ACK, then the end block -> state."""
    _require(_allow_destructive, '_allow_destructive')
    packet = legacy_upload_request(device, upload_type)
    from localcamhub_app.cameras.hikvision import camera_native as native
    stage = 'connect'
    try:
        with device.wire() as wire:
            stage = 'send'
            wire.send(packet)
            stage = 'reply'
            _family, status, _returned, body = read_frame(wire, 4096)
            if status != 1:
                if not body and status in LEGACY_UPLOAD_STATUS_ERRORS:
                    raise FileTransferError('Caricamento rifiutato.', outcome='acknowledged', sdk_error=LEGACY_UPLOAD_STATUS_ERRORS[status])
                raise UnmeasuredReply('Risposta al caricamento non misurata.')
            stage = 'end'
            size, kind = struct.unpack('!2I', wire.read(8))
            if size > 8:
                wire.read(size - 8)
    except native.NativeError:
        if stage == 'connect':
            raise FileTransferError('Collegamento non riuscito: nessuna richiesta inviata.') from None
        if stage == 'reply':
            raise FileTransferError('Connessione chiusa prima della risposta.', outcome='uncertain', sdk_error=SDK_CLOSED) from None
        return {'state': UPLOAD_STATE_RUNNING, 'progress': 0, 'outcome': 'closed', 'device_state_verified': False}
    if kind not in (1, 2):
        raise UnmeasuredReply('Blocco di fine del caricamento non misurato.')
    state = UPLOAD_STATE_SUCCESS if kind == 1 else UPLOAD_STATE_FAILED
    return {'state': state, 'progress': 0, 'outcome': 'finished', 'device_state_verified': False}


def download_request(device, download_type, input_value=0):
    """StartDownload request form (the download data stream itself was not measured)."""
    row = DOWNLOAD_TYPES.get(download_type)
    if row is None:
        raise FileTransferError('Tipo di scaricamento non misurato.', sdk_error=SDK_PARAMETER_ERROR)
    if type(input_value) is not int or not 0 <= input_value <= 0xFFFFFFFF:
        raise FileTransferError('Valore di ingresso non valido.', sdk_error=SDK_PARAMETER_ERROR)
    return device.command(row[0], transfer_tail(row[1], value=input_value))


# ---------------------------------------------------------------- download data flow
#
# Measured on StartDownload type 1 (wire 0x11628b, case ``download_flow``) and replayed on every
# type of DOWNLOAD_TYPES (case ``download_type_flows``): the start reply is a status-1 frame
# whose body starts with the total size as BE32 (bodies of 4..512 bytes accepted; 1,024 -> 43;
# header-only status 13 -> 23, 0 -> 9; an empty body followed by data crashed the SDK, refused
# here). Then 8-byte-header blocks: kind 20 = data appended to the file; GetDownloadState
# returns the state with progress = received * 100 // total (not capped: 150 is possible);
# kind 21 -> state 1 (success), 22 and 25 -> 3, 23/24/26 ignored, any other kind -> 4 and no
# later data is written; the connection closing before an end block -> 3. The file is
# created (empty) when the start is acknowledged.

DOWNLOAD_DATA_BLOCK, DOWNLOAD_END_SUCCESS = 20, 21
DOWNLOAD_END_FAILED = frozenset((22, 25))
DOWNLOAD_IGNORED = frozenset((23, 24, 26))
DOWNLOAD_SUCCESS, DOWNLOAD_RUNNING, DOWNLOAD_FAILED, DOWNLOAD_ABNORMAL = 1, 2, 3, 4
DOWNLOAD_START_BODY_MAX = 512
DOWNLOAD_STATUS_ERRORS = {13: 23, 0: 9}
MAX_DOWNLOAD_BLOCK = 16 * 1024 * 1024
# Replay on every type (blocks 20 then 21 or 22): same flow, except type 23 (data blocks not
# written, progress stays 0: flow not measured) and types 25, 26, 29 (end 22 -> progress 0).
# The full end-kind table (25, 23/24/26 ignored, others -> 4) was measured on type 1 only.
DOWNLOAD_FLOW_UNMEASURED = frozenset((23,))
DOWNLOAD_FAILURE_RESETS = frozenset((25, 26, 29))


class DownloadProgress:
    """GetDownloadState values (state, progress) of one download, fed with the reply stream."""
    def __init__(self, total, download_type=1):
        if download_type in DOWNLOAD_FLOW_UNMEASURED or download_type not in DOWNLOAD_TYPES:
            raise NotMeasured('Flusso dati del tipo di scaricamento %r non misurato.' % (download_type,))
        if type(total) is not int or not 0 < total <= 0xFFFFFFFF:
            raise UnmeasuredReply('Dimensione totale dello scaricamento non misurata.')
        self.total, self.received, self.state, self.finished = total, 0, DOWNLOAD_RUNNING, False
        self.download_type, self.reset = download_type, False

    @property
    def progress(self):
        return 0 if self.reset else self.received * 100 // self.total

    def block(self, kind, payload=b''):
        """Data to append for this block (b'' when nothing is written)."""
        if self.finished:
            return b''
        if kind == DOWNLOAD_DATA_BLOCK:
            self.received += len(payload)
            return bytes(payload)
        if kind == DOWNLOAD_END_SUCCESS:
            self.state, self.finished = DOWNLOAD_SUCCESS, True
        elif kind == 22:
            self.state, self.finished = DOWNLOAD_FAILED, True
            self.reset = self.download_type in DOWNLOAD_FAILURE_RESETS
        elif self.download_type != 1:
            raise UnmeasuredReply('Blocco di fine non misurato per questo tipo di scaricamento.')
        elif kind in DOWNLOAD_END_FAILED:
            self.state, self.finished = DOWNLOAD_FAILED, True
        elif kind not in DOWNLOAD_IGNORED:
            self.state, self.finished = DOWNLOAD_ABNORMAL, True
        return b''

    def closed(self):
        if not self.finished:
            self.state, self.finished = DOWNLOAD_FAILED, True
        return self.values()

    def values(self):
        return self.state, self.progress


def download_total(frame):
    """Total size announced by the start reply (raises for every refusal or unmeasured form)."""
    _family, status, _returned, body = frame
    if status != 1:
        if not body and status in DOWNLOAD_STATUS_ERRORS:
            raise FileTransferError('Scaricamento rifiutato dal dispositivo.', outcome='acknowledged', sdk_error=DOWNLOAD_STATUS_ERRORS[status])
        raise UnmeasuredReply('Risposta allo scaricamento non misurata.')
    if len(body) > DOWNLOAD_START_BODY_MAX:
        raise FileTransferError('Risposta allo scaricamento oltre il limite.', outcome='acknowledged', sdk_error=SDK_BUFFER_SMALL)
    if len(body) < 4:
        raise UnmeasuredReply('Risposta allo scaricamento senza dimensione: forma non misurata.')
    return struct.unpack_from('!I', body)[0]


DOWNLOAD_CONTROL_QOS = 1
SDK_ORDER_ERROR = 12


def download_control(kind, value=b''):
    """DownloadControl local contract on a StartDownload handle (measured, no wire traffic):
    kind 1 (speed limit) -> TRUE for any input length; any other kind -> 12. The SDK's effect
    on the transfer speed is not reproduced: the native download reads as fast as the device
    sends, and nothing is sent to the device either way. A NULL output buffer crashed the SDK."""
    if kind != DOWNLOAD_CONTROL_QOS:
        raise FileTransferError('Controllo di scaricamento non misurato.', sdk_error=SDK_ORDER_ERROR)
    if type(value) not in (bytes, bytearray):
        raise FileTransferError('Valore non valido.', sdk_error=SDK_PARAMETER_ERROR)
    return True


def download(device, download_type, sink, input_value=0, *, on_progress=None, max_blocks=1 << 24):
    """StartDownload + GetDownloadState until the end, data written with ``sink.write``.

    Read-only on the device side (it sends a file). One request, never retried. Returns the
    final state and progress with ``outcome`` 'finished' or 'closed'.
    """
    packet = download_request(device, download_type, input_value)
    if not callable(getattr(sink, 'write', None)):
        raise FileTransferError('Destinazione non valida.', sdk_error=SDK_PARAMETER_ERROR)
    if download_type in DOWNLOAD_FLOW_UNMEASURED:
        raise NotMeasured('Flusso dati del tipo di scaricamento %r non misurato: nessuna richiesta inviata.' % download_type)
    from localcamhub_app.cameras.hikvision import camera_native as native
    stage, progress = 'connect', None
    try:
        with device.wire() as wire:
            stage = 'send'
            wire.send(packet)
            stage = 'reply'
            progress = DownloadProgress(download_total(read_frame(wire, 16 + 4096)), download_type)
            stage = 'data'
            for _ in range(max_blocks):
                size, kind = struct.unpack('!2I', wire.read(8))
                if not 8 <= size <= MAX_DOWNLOAD_BLOCK:
                    raise UnmeasuredReply('Blocco di scaricamento non misurato.')
                data = progress.block(kind, wire.read(size - 8))
                if data:
                    sink.write(data)
                if on_progress is not None:
                    on_progress(progress.values())
                if progress.finished:
                    return {'state': progress.state, 'progress': progress.progress, 'bytes': progress.received, 'outcome': 'finished'}
    except native.NativeError:
        if stage == 'connect':
            raise FileTransferError('Collegamento non riuscito: nessuna richiesta inviata.') from None
        if stage != 'data':
            raise UnmeasuredReply('Connessione chiusa prima della risposta: rileggere prima di riprovare.') from None
    state, value = progress.closed()
    return {'state': state, 'progress': value, 'bytes': progress.received, 'outcome': 'closed'}


# ---------------------------------------------------------------- StartDownloadFile / StartUploadFile
#
# Measured in case ``file_transfer``. The structure was found through the SDK's ISAPI login mode
# (a 0x01-filled 416-byte structure answered 35 instead of 17), then mapped on the private login.
# NET_DVR_StartDownloadFile / StartUploadFile(lUserID, structure*, out, out size): 416 bytes,
# LE32 dwSize = 416 (any other -> 17), byte 4 = mode (download: 1 = local file, 2 = no local
# file; upload: 1; anything else -> 17), byte 5 = 1 (else 17), byte 6 = file number, byte 7 =
# extra byte (sent by the upload only), NUL-terminated path at offset 8. Download mode 1 creates
# (truncates) the file before the request, a missing folder -> 35; upload reads the file, a
# missing file -> 35.
# Requests: download 0x11124a + BE32 number. Upload 0x111249 + BE32 number, the extra byte, 0,
# BE16 of the file bytes 22..23 and BE32 of the file bytes 24..27 read little-endian (zeros where
# the file is shorter: the WAVE channels and sample rate), 20 zero bytes, BE32 file size.
# Start reply: header-only status 0 -> 9, 2 -> 2, 3 -> 1, 13 -> 23, 23 -> 49; closed -> 9.
# Download: status 1 with a body of 0..32 bytes (longer -> 43; the fourth header word ignored);
# the total is the BE32 at body offset 28 (the body zero-padded to 32 bytes). Upload: status 1
# without a body (any body -> 43).
# Download flow (device-pushed): kind-20 blocks are appended to the file; kind 5 -> state 1 and
# nothing after it is written; a connection closed earlier -> 3; any other kind stops the writing
# and the state stays 2. Upload flow (device-driven): each kind-3 block (payload ignored) makes
# the SDK send BE32 (4 + n) and the next n <= 1024 file bytes (an empty file: one 4-byte chunk;
# nothing once the file is sent); kind 5 -> 1, kind 4 -> 3, a closed connection -> 3; any other
# kind: the SDK stops answering and the state stays 2. Progress (both): ((done * 100) mod 2**32)
# // total, 0 when total is 0 (32-bit arithmetic, measured with 46 MB and 45 MB transfers).
# Get*FileProgress / Get*FileState return the value (2 while running); after Stop*File or on an
# unknown handle -1 with error 12; Stop*File: TRUE (error 0) once, then FALSE with error 12.

FILE_DOWNLOAD, FILE_UPLOAD = 0x11124a, 0x111249
FILE_STRUCT_SIZE, FILE_PATH_OFFSET = 416, 8
FILE_DOWNLOAD_MODES, FILE_UPLOAD_MODES = frozenset((1, 2)), frozenset((1,))
FILE_MODE_LOCAL, FILE_MODE_NO_FILE = 1, 2
FILE_REPLY_BODY_MAX, FILE_TOTAL_OFFSET = 32, 28
FILE_CHUNK = 1024
FILE_BLOCK_NEXT, FILE_BLOCK_FAILED, FILE_BLOCK_DONE, FILE_BLOCK_DATA = 3, 4, 5, 20
FILE_NEXT_PAYLOADS = frozenset((0, 4, 8, 16))  # measured kind-3 payload lengths (ignored by the SDK)
FILE_DONE_PAYLOADS = frozenset((0, 4))
FILE_SUCCESS, FILE_RUNNING, FILE_FAILED = 1, 2, 3
FILE_STATUS_ERRORS = {0: 9, 2: 2, 3: 1, 13: 23, 23: 49}
SDK_FILE_ERROR = 35
MAX_FILE_BLOCK = 16 * 1024 * 1024
MAX_UPLOAD_FILE = MAX_CONFIG_BYTES


def _file_byte(value, label):
    if type(value) is not int or not 0 <= value <= 255:
        raise FileTransferError('%s fuori da 0..255.' % label, sdk_error=SDK_PARAMETER_ERROR)
    return value


def file_structure(mode, number, path=b'', extra=0, *, size=FILE_STRUCT_SIZE, check=1):
    """The 416-byte SDK structure with these fields (for comparisons with the SDK)."""
    if type(path) is not bytes or b'\0' in path or len(path) >= FILE_STRUCT_SIZE - FILE_PATH_OFFSET:
        raise FileTransferError('Percorso non valido.', sdk_error=SDK_PARAMETER_ERROR)
    body = bytearray(FILE_STRUCT_SIZE)
    struct.pack_into('<I', body, 0, size)
    body[4:8] = bytes([_file_byte(mode, 'Modo'), _file_byte(check, 'Controllo'), _file_byte(number, 'Numero'), _file_byte(extra, 'Extra')])
    body[FILE_PATH_OFFSET:FILE_PATH_OFFSET + len(path)] = path
    return bytes(body)


def parse_file_structure(structure, upload):
    """The SDK's checks on the structure: (mode, number, extra, path) or the SDK error 17."""
    if type(structure) not in (bytes, bytearray) or len(structure) < FILE_STRUCT_SIZE \
            or struct.unpack_from('<I', structure)[0] != FILE_STRUCT_SIZE:
        raise FileTransferError('Struttura non valida.', sdk_error=SDK_PARAMETER_ERROR)
    mode, check, number, extra = structure[4:8]
    if check != 1 or mode not in (FILE_UPLOAD_MODES if upload else FILE_DOWNLOAD_MODES):
        raise FileTransferError('Modo non valido.', sdk_error=SDK_PARAMETER_ERROR)
    return mode, number, extra, bytes(structure[FILE_PATH_OFFSET:FILE_STRUCT_SIZE]).split(b'\0')[0]


def file_download_tail(number):
    return struct.pack('!I', _file_byte(number, 'Numero'))


def file_upload_tail(number, extra, data):
    """36-byte tail: number, extra, 0, the file's bytes 22..27 (LE16 + LE32 as BE), size."""
    if type(data) not in (bytes, bytearray) or len(data) > MAX_UPLOAD_FILE:
        raise FileTransferError('File non valido.', sdk_error=SDK_PARAMETER_ERROR)
    head = bytes(data[22:28]).ljust(6, b'\0')
    return (struct.pack('!IBBHI', _file_byte(number, 'Numero'), _file_byte(extra, 'Extra'), 0, struct.unpack_from('<H', head)[0],
                        struct.unpack_from('<I', head, 2)[0]) + bytes(20) + struct.pack('!I', len(data)))


def file_progress(done, total):
    """Get*FileProgress value: the SDK's 32-bit ((done * 100) mod 2**32) // total."""
    if not total:
        return 0
    value = ((done * 100) & 0xFFFFFFFF) // total
    return value - (1 << 32) if value >= 1 << 31 else value


def file_total(body):
    """Download total announced by the start reply body (zero-padded to 32 bytes)."""
    return struct.unpack_from('!I', bytes(body).ljust(FILE_REPLY_BODY_MAX, b'\0'), FILE_TOTAL_OFFSET)[0]


def file_upload_chunks(data):
    """What the SDK sends for successive kind-3 blocks: BE32 (4 + n) + n <= 1024 bytes."""
    data = bytes(data)
    if not data:
        return [struct.pack('!I', 4)]
    return [struct.pack('!I', 4 + len(data[i:i + FILE_CHUNK])) + data[i:i + FILE_CHUNK] for i in range(0, len(data), FILE_CHUNK)]


class FileTransfer:
    """Native handle of one StartDownloadFile / StartUploadFile transfer.

    ``run()`` drives the measured flow in the caller's thread until it ends (kind 5, kind 4 for
    uploads, a closed connection) or a block outside the measured flow arrives: then it stops
    like the SDK (the state stays 2, nothing more is written or sent) and closes the
    connection. ``progress()``/``state()`` mirror Get*FileProgress/State and ``stop()``
    Stop*File. One request, never retried."""
    def __init__(self, device, kind, tail, *, data=b'', sink=None, max_blocks=1 << 24):
        self.device, self.kind, self._tail, self._sink, self._max_blocks = device, kind, tail, sink, max_blocks
        self._chunks = file_upload_chunks(data) if kind == 'upload' else []
        self.size = len(data) if kind == 'upload' else 0
        self.total, self.done, self._state, self.end = 0, 0, FILE_RUNNING, None
        self._context = self._wire = None
        self._stopped = False
        self.last_error = 0

    # -- start
    def start(self):
        from localcamhub_app.cameras.hikvision import camera_native as native
        packet = self.device.command(FILE_UPLOAD if self.kind == 'upload' else FILE_DOWNLOAD, self._tail)
        try:
            self._context = self.device.wire(); self._wire = self._context.__enter__()
        except native.NativeError:
            raise FileTransferError('Collegamento non riuscito: nessuna richiesta inviata.') from None
        try:
            self._wire.send(packet)
            try:
                _family, status, _returned, body = read_frame(self._wire, 16 + 65536)
            except native.NativeError:
                raise FileTransferError('Connessione chiusa prima della risposta.', outcome='uncertain', sdk_error=SDK_CLOSED) from None
            if status != 1:
                if not body and status in FILE_STATUS_ERRORS:
                    raise FileTransferError('Trasferimento rifiutato dal dispositivo.', outcome='acknowledged', sdk_error=FILE_STATUS_ERRORS[status])
                raise UnmeasuredReply('Risposta di avvio non misurata.')
            limit = 0 if self.kind == 'upload' else FILE_REPLY_BODY_MAX
            if len(body) > limit:
                raise FileTransferError('Risposta di avvio oltre il limite.', outcome='acknowledged', sdk_error=SDK_BUFFER_SMALL)
            if self.kind == 'download':
                self.total = file_total(body)
        except Exception:
            self._close()
            raise
        return self

    # -- SDK-shaped queries
    def progress(self):
        if self._stopped:
            self.last_error = SDK_ORDER_ERROR
            return -1
        return file_progress(self.done, self.size if self.kind == 'upload' else self.total)

    def state(self):
        if self._stopped:
            self.last_error = SDK_ORDER_ERROR
            return -1
        return self._state

    def stop(self):
        """Stop*File: closes the connection; TRUE once, then FALSE with error 12."""
        if self._stopped:
            self.last_error = SDK_ORDER_ERROR
            return False
        self._stopped = True; self.last_error = 0
        self._close()
        return True

    # -- flow
    def run(self, on_progress=None):
        if self._wire is None:
            raise FileTransferError('Trasferimento non attivo.', sdk_error=SDK_ORDER_ERROR)
        from localcamhub_app.cameras.hikvision import camera_native as native
        try:
            for _ in range(self._max_blocks):
                try:
                    size, kind = struct.unpack('!2I', self._wire.read(8))
                    if not 8 <= size <= 8 + MAX_FILE_BLOCK:
                        raise UnmeasuredReply('Blocco di trasferimento non misurato.')
                    payload = self._wire.read(size - 8)
                except native.NativeError:
                    self._state, self.end = FILE_FAILED, 'closed'
                    break
                if not (self._upload_block(kind, payload) if self.kind == 'upload' else self._download_block(kind, payload)):
                    break
                if on_progress is not None:
                    on_progress((self._state, self.progress()))
        finally:
            self._close()
        return {'state': self._state, 'progress': file_progress(self.done, self.size if self.kind == 'upload' else self.total),
                'bytes': self.done, 'end': self.end, 'device_state_verified': False}

    def _download_block(self, kind, payload):
        if kind == FILE_BLOCK_DATA:
            if payload:
                self._sink.write(bytes(payload))
            self.done += len(payload)
            return True
        if kind == FILE_BLOCK_DONE:
            self._state, self.end = FILE_SUCCESS, 'done'
        else:
            self.end = 'unmeasured_block_kind_%d' % kind  # the SDK stops writing, state stays 2
        return False

    def _upload_block(self, kind, payload):
        if kind == FILE_BLOCK_NEXT and len(payload) in FILE_NEXT_PAYLOADS:
            if self._chunks:
                chunk = self._chunks.pop(0)
                self._wire.send(chunk)  # never retried: a failure leaves the device file unknown
                self.done += len(chunk) - 4
            return True
        if kind == FILE_BLOCK_DONE and len(payload) in FILE_DONE_PAYLOADS:
            self._state, self.end = FILE_SUCCESS, 'done'
        elif kind == FILE_BLOCK_FAILED and not payload:
            self._state, self.end = FILE_FAILED, 'device_failed'
        else:
            self.end = 'unmeasured_block_kind_%d' % kind  # the SDK stops answering, state stays 2
        return False

    def _close(self):
        context, self._context, self._wire = self._context, None, None
        if context is not None:
            context.__exit__(None, None, None)


def start_download_file(device, number, sink, *, mode=FILE_MODE_LOCAL):
    """NET_DVR_StartDownloadFile equivalent (mode 1: data written with ``sink.write``).

    Read-class on the device side. Mode 2 (no local file) is accepted by the SDK, but where it
    puts the data was not found: refused here before anything is sent."""
    if mode == FILE_MODE_NO_FILE:
        raise NotMeasured('Modo 2 (senza file locale): destinazione dei dati non misurata.')
    if mode != FILE_MODE_LOCAL:
        raise FileTransferError('Modo non valido.', sdk_error=SDK_PARAMETER_ERROR)
    if not callable(getattr(sink, 'write', None)):
        raise FileTransferError('Destinazione non valida.', sdk_error=SDK_FILE_ERROR)
    return FileTransfer(device, 'download', file_download_tail(number), sink=sink).start()


def start_upload_file(device, number, data, *, extra=0, mode=FILE_MODE_LOCAL, _allow_destructive=False):
    """NET_DVR_StartUploadFile equivalent: writes a file on the device (destructive-class,
    ``_allow_destructive=True`` checked before anything else); ``data`` is the whole file."""
    _require(_allow_destructive, '_allow_destructive')
    if mode != FILE_MODE_LOCAL:
        raise FileTransferError('Modo non valido.', sdk_error=SDK_PARAMETER_ERROR)
    return FileTransfer(device, 'upload', file_upload_tail(number, extra, data), data=bytes(data)).start()
