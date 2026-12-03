# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Private native miscellaneous device functions (family other_device): front panel,
zero-channel turn-over, picture control, SMS and dial parameters, address queries to a
DDNS / IP server. No production use.

Thin named wrappers over camera_native_devfam (wire forms measured from the original SDK
on the loopback bench). These are DVR/NVR front-panel and 3G/dial-up router functions;
the owner has no such device, so no physical behaviour is claimed.

Access: reads need nothing; panel lock/unlock, panel-key mode, zero-channel turn-over and
picture control need ``_allow_write=True``; a simulated front-panel key press and sending
an SMS need ``_allow_destructive=True`` (their effect cannot be undone).
"""
import re
import socket
import struct

from localcamhub_app.cameras.hikvision import camera_native_devfam as devfam
from localcamhub_app.cameras.hikvision import camera_native_resolve as resolve

READS = ('NET_DVR_GetSmsContent', 'NET_DVR_GetDialParam')
WRITES = ('NET_DVR_LockPanel', 'NET_DVR_UnLockPanel', 'NET_DVR_StartPanelKey', 'NET_DVR_StopPanelKey',
          'NET_DVR_ZeroTurnOver', 'NET_DVR_PicControl')
DESTRUCTIVE = ('NET_DVR_ClickKey', 'NET_DVR_SendSms')


def read(device, name, structure=None, **values):
    if name not in READS:
        raise ValueError('Lettura sconosciuta.')
    return devfam.call(device, name, values, structure)


def control(device, name, structure=None, *, _allow_write=False, _allow_destructive=False, **values):
    if name in DESTRUCTIVE:
        if _allow_destructive is not True:
            raise devfam.OptInRequired('Operazione distruttiva: serve _allow_destructive=True esplicito.')
    elif name in WRITES:
        if _allow_write is not True:
            raise devfam.OptInRequired('Scrittura: serve _allow_write=True esplicito.')
    else:
        raise ValueError('Comando sconosciuto.')
    return devfam.call(device, name, values, structure, _allow_write=_allow_write, _allow_destructive=_allow_destructive)


def lock_panel(device, *, _allow_write=False):
    return control(device, 'NET_DVR_LockPanel', _allow_write=_allow_write)


def unlock_panel(device, *, _allow_write=False):
    return control(device, 'NET_DVR_UnLockPanel', _allow_write=_allow_write)


def click_key(device, key, *, _allow_destructive=False):
    return control(device, 'NET_DVR_ClickKey', key=key, _allow_destructive=_allow_destructive)


def zero_turn_over(device, channel, next_preview, *, _allow_write=False):
    return control(device, 'NET_DVR_ZeroTurnOver', channel=channel, next_preview=next_preview, _allow_write=_allow_write)


# -- device picture by file name (NET_DVR_GetPicture_V30) -------------------------------
# Measured on the loopback bench (tools/devfam_picture_sdk_capture.py, fixture
# test_devfam_picture_sdk_fixtures.json): request 0x111149 whose tail is the file name
# exactly as given (no NUL, 17 and 200 bytes measured); the positive reply body is copied
# verbatim into the caller buffer and its length returned; a body longer than the buffer
# or an empty positive reply gives error 43, status 13 -> 23, status 0 -> 9.
PICTURE_WIRE = 0x111149
PICTURE_NAME_MAX = 200  # longest name measured; longer names are refused (not measured)


def picture_tail(name):
    if type(name) is not bytes or not 1 <= len(name) <= PICTURE_NAME_MAX or b'\0' in name:
        raise ValueError('Nome del file immagine non valido (1..%d byte, senza NUL).' % PICTURE_NAME_MAX)
    return name


def picture_from_reply(status, body, capacity):
    """What GetPicture_V30 writes into a ``capacity``-byte buffer for this reply."""
    if type(capacity) is not int or not 1 <= capacity <= 64 * 1024 ** 2:
        raise ValueError('Dimensione del buffer non valida.')
    if status == 13:
        raise devfam.DevfamError('Immagine non supportata (errore SDK 23).', outcome='acknowledged', sdk_error=23)
    if status == 0:
        raise devfam.DevfamError('Immagine rifiutata (errore SDK 9).', outcome='acknowledged', sdk_error=9)
    if status != 1:
        raise devfam.DevfamError('Risposta non misurata (stato %d).' % status, outcome='acknowledged')
    if not body or len(body) > capacity:
        raise devfam.DevfamError('Immagine vuota o oltre il buffer (errore SDK 43).', outcome='acknowledged', sdk_error=43)
    return bytes(body)


def get_picture_v30(device, name, capacity):
    """Read-only: the picture bytes the SDK would return for this device file name."""
    tail = picture_tail(name)
    packet = device.command(PICTURE_WIRE, tail)
    try:
        with device.wire() as wire:
            wire.send(packet)
            _family, status, _returned, body = wire.frame()
    except devfam.native.NativeError:
        raise devfam.DevfamError('Lettura dell\'immagine non completata.', outcome='uncertain') from None
    return picture_from_reply(status, body, capacity)


# -- device picture into a local file (NET_DVR_GetPicture) ------------------------------
# Measured on the loopback bench (tools/rest_functions_sdk_capture.py section
# 'picture_file', test_rest_functions_sdk_fixtures.json): the same 0x111149 request as
# GetPicture_V30 (the device file name, no NUL); on a positive reply the SDK creates or
# truncates the local file and writes the body verbatim (an empty ACK gives an empty file,
# 70000 bytes measured, a set "returned" word changes nothing) and returns TRUE. Status 13 /
# 0 / 2 / closed connection -> 23 / 9 / 2 / 9 and an existing file is left untouched; a
# local folder that does not exist -> 34 after the request was sent; no local file name ->
# 17 with nothing sent. The native side writes the file only after a positive reply.
PICTURE_FILE_ERRORS = {13: 23, 0: 9, 2: 2}


def picture_to_file_from_reply(status, body, path):
    if status in PICTURE_FILE_ERRORS:
        raise devfam.DevfamError('Immagine rifiutata (stato %d).' % status, outcome='acknowledged', sdk_error=PICTURE_FILE_ERRORS[status])
    if status != 1:
        raise devfam.DevfamError('Risposta non misurata (stato %d).' % status, outcome='acknowledged')
    try:
        with open(path, 'wb') as handle:
            handle.write(body)
    except OSError:
        raise devfam.DevfamError('File locale non creato (errore SDK 34).', outcome='acknowledged', sdk_error=34) from None
    return {'written': len(body), 'path': path}


def get_picture_to_file(device, name, path):
    """Read-only on the device: GetPicture(user, device file name, local file name)."""
    if not isinstance(path, (str, bytes)) or not path:
        raise devfam.DevfamError('Nome del file locale mancante (errore SDK 17).', sdk_error=17)
    tail = picture_tail(name)
    packet = device.command(PICTURE_WIRE, tail)
    try:
        with device.wire() as wire:
            wire.send(packet)
            _family, status, _returned, body = wire.frame()
    except devfam.native.NativeError:
        raise devfam.DevfamError("Lettura dell'immagine non completata (errore SDK 9).", outcome='uncertain', sdk_error=9) from None
    return picture_to_file_from_reply(status, body, path)


# -- SMS list (NET_DVR_GetSmsListInfo) ---------------------------------------------------
# Measured on the loopback bench (tools/rest_functions_sdk_capture.py section 'sms_list',
# 2026-11-30), private login: the call takes (user, start time, end time, list structure).
# Request 0x111307, header bytes 30..31 zero, tail of 16 bytes: the first 8 bytes of each time
# (WORD year swapped to big endian, then 6 bytes copied). The list structure holds a buffer
# pointer at +16 (NULL -> error 17, nothing sent) and its size at +24. Reply: body whose BE32
# at 4 is the SMS count (bytes 0..3 and 8..15 ignored), then records of 20 bytes. The SDK writes
# 32 and the count as DWORDs at 0 and 4 of the structure (nothing else); when the buffer size is
# not larger than 20 x count it returns FALSE with error 0, otherwise it copies each record into
# the buffer (BE32 -> DWORD, 8 bytes copied, WORD swapped, 6 bytes copied) and returns TRUE. An
# empty body gives count 0. The SDK reads past a body holding fewer records than its count (and
# takes a body of 1..7 bytes as count 0); natively both are refused. Status 0 / 2 / 13 / 23 / 47
# -> SDK error 9 / 2 / 23 / 49 / 63.
SMS_LIST_WIRE = 0x111307
SMS_RECORD = 20
SMS_LIST_ERRORS = {0: 9, 2: 2, 13: 23, 23: 49, 47: 63}


def _time8(value, name):
    if type(value) not in (bytes, bytearray) or len(value) != 8:
        raise ValueError('Tempo %s non valido (8 byte).' % name)
    return bytes([value[1], value[0]]) + bytes(value[2:8])


def sms_list_tail(start, end):
    """(header bytes 30..31, 16-byte tail) of GetSmsListInfo for these two 8-byte times."""
    return b'\x00\x00', _time8(start, 'iniziale') + _time8(end, 'finale')


def sms_list_result(body, buffer_size):
    """Reply body -> {'structure': the 8 bytes written at 0 of the list structure, 'ok': the SDK's
    return value, 'records': the records copied into the buffer (empty when not ok)}."""
    if type(buffer_size) is not int or not 0 <= buffer_size <= 0xFFFFFFFF:
        raise ValueError('Dimensione del buffer non valida.')
    if body and len(body) < 8:
        raise devfam.DevfamError('Risposta troppo corta (non misurata).', outcome='acknowledged')
    count = struct.unpack_from('!I', body, 4)[0] if body else 0
    head = struct.pack('<II', 32, count)
    if buffer_size <= SMS_RECORD * count:
        return {'structure': head, 'ok': False, 'records': []}
    if count and len(body) < 16 + SMS_RECORD * count:
        raise devfam.DevfamError('Meno SMS del numero dichiarato (l\'SDK legge oltre).', outcome='acknowledged')
    records = []
    for k in range(count):
        r = body[16 + SMS_RECORD * k:16 + SMS_RECORD * (k + 1)]
        records.append(bytes(r[3::-1]) + bytes(r[4:12]) + bytes([r[13], r[12]]) + bytes(r[14:20]))
    return {'structure': head, 'ok': True, 'records': records}


def get_sms_list(device, start, end, buffer_size):
    """Read-only GetSmsListInfo: one request, never retried. ``buffer_size`` is the size of the
    caller's record buffer (the SDK's +24 field)."""
    bytes30, tail = sms_list_tail(start, end)
    packet = bytearray(device.command(SMS_LIST_WIRE, tail)); packet[30:32] = bytes30
    try:
        with device.wire() as wire:
            wire.send(bytes(packet))
            _family, status, _returned, body = wire.frame()
    except devfam.native.NativeError:
        raise devfam.DevfamError('Lettura degli SMS non completata.', outcome='uncertain') from None
    if status != 1:
        raise devfam.DevfamError('Elenco SMS rifiutato dal dispositivo (stato %d).' % status, outcome='acknowledged',
                                 sdk_error=SMS_LIST_ERRORS.get(status))
    return sms_list_result(body, buffer_size)


# -- dial parameters write (NET_DVR_SetDialParam) ----------------------------------------
# Measured on the loopback bench (tools/rest_functions_sdk_capture.py section 'dial_param_set',
# 2026-11-30): the call takes (user, dial request, NET_DVR_DIALPARAM) like GetDialParam; dwSize
# must be 532 (anything else -> error 17, nothing sent: the earlier 17). Request 0x111303: the
# GetDialParam request form (header bytes 30..31 zero, the request's first byte, 7 zero bytes)
# then a 292-byte body that is the GetDialParam reply rebuilt from the structure: bytes 01 24 01
# 00 first, copies, swapped WORDs, the IPv4 / IPv6 text fields converted back to binary (IPv4 as
# "%d.%d.%d.%d" with values 0..255, IPv6 as inet_pton; anything else -> zeros) and zero bytes at
# 168 and 192. Natively only empty or well-formed address texts are accepted: the SDK's lenient
# parsing of other text (spaces, trailing characters) is not reproduced, such text is refused.
# Replies: empty ACK -> TRUE; an ACK with a body -> 43; status 0 / 2 / 13 / 23 -> 9 / 2 / 23 / 49.
DIAL_SET_WIRE = 0x111303
DIAL_PARAM_SIZE = 532
DIAL_SET_ERRORS = {0: 9, 2: 2, 13: 23, 23: 49}
_DIAL_COPIES = ((4, 4, 14, 1), (18, 19, 2, -1), (20, 20, 128, 1), (196, 437, 2, -1), (198, 438, 26, 1), (224, 465, 2, -1),
                (226, 467, 2, -1), (228, 468, 64, 1))  # (body offset, structure origin, length, step)


def _field_text(data, name):
    end = data.find(b'\0')
    if end < 0:
        raise ValueError('Campo %s senza terminatore.' % name)
    try:
        return data[:end].decode('ascii')
    except UnicodeDecodeError:
        raise ValueError('Campo %s non ASCII.' % name) from None


def _dial_v4(data, name):
    text = _field_text(data, name)
    if not text:
        return bytes(4)
    parts = text.split('.')
    if len(parts) != 4 or not all(p.isdigit() and len(p) <= 3 and int(p) <= 255 for p in parts):
        raise ValueError('Indirizzo IPv4 %s non valido (non misurato).' % name)
    return bytes(int(p) for p in parts)


def _dial_v6(data, name):
    import ipaddress
    text = _field_text(data, name)
    if not text:
        return bytes(16)
    if '%' in text or text != text.strip():
        raise ValueError('Indirizzo IPv6 %s non valido (non misurato).' % name)
    try:
        return ipaddress.IPv6Address(text).packed
    except ValueError:
        raise ValueError('Indirizzo IPv6 %s non valido (non misurato).' % name) from None


def dial_param_wire(request, structure):
    """(header bytes 30..31, tail) of SetDialParam for this 64-byte dial request and 532-byte
    NET_DVR_DIALPARAM."""
    if type(request) not in (bytes, bytearray) or len(request) != 64:
        raise ValueError('Richiesta di composizione non valida (64 byte).')
    if type(structure) not in (bytes, bytearray) or len(structure) != DIAL_PARAM_SIZE:
        raise ValueError('Struttura dei parametri non valida (532 byte).')
    s = bytes(structure)
    if struct.unpack_from('<I', s)[0] != DIAL_PARAM_SIZE:
        raise ValueError("dwSize diverso da 532: l'SDK rifiuta (errore 17) senza inviare.")
    body = bytearray(292); body[0:4] = b'\x01\x24\x01\x00'
    for at, origin, length, step in _DIAL_COPIES:
        body[at:at + length] = bytes(s[origin + step * k] for k in range(length))
    body[148:152] = _dial_v4(s[148:164], '1'); body[152:168] = _dial_v6(s[164:292], '1')
    body[172:176] = _dial_v4(s[292:308], '2'); body[176:192] = _dial_v6(s[308:436], '2')
    return b'\x00\x00', bytes([request[0]]) + bytes(7) + bytes(body)


def set_dial_param(device, request, structure, *, _allow_write=False):
    """SetDialParam: one 0x111303 request in the measured form, never retried."""
    if _allow_write is not True:  # checked before any other argument
        raise devfam.OptInRequired('Scrittura: serve _allow_write=True esplicito.')
    bytes30, tail = dial_param_wire(request, structure)
    packet = bytearray(device.command(DIAL_SET_WIRE, tail)); packet[30:32] = bytes30
    _family, status, _returned, body = devfam._send_once(device, bytes(packet))
    if status == 1 and not body:
        return {'acknowledged': True, 'device_state_verified': False}
    if status == 1:  # measured: an ACK with a body -> FALSE, error 43
        raise devfam.DevfamError('Conferma con dati inattesi (errore SDK 43).', outcome='acknowledged', sdk_error=43)
    if status in DIAL_SET_ERRORS:
        raise devfam.DevfamError('Parametri rifiutati dal dispositivo (stato %d).' % status, outcome='acknowledged',
                                 sdk_error=DIAL_SET_ERRORS[status])
    raise devfam.CommandUncertain('Conferma non misurata: rileggere prima di riprovare.')


# -- device picture into a caller buffer (NET_DVR_GetPicture_V50) ------------------------
# Measured on the loopback bench (tools/rest_functions_sdk_capture.py section 'picture_v50',
# 2026-11-30): NET_DVR_PIC_PARAM is a pointer structure - file name pointer at 0, picture buffer
# at 8, its size at 16, an optional pointer to the picture length at 24, bytes 32..63 reserved
# (a NULL name or buffer or a size 0 -> error 17, nothing sent: the earlier 17 and the faults of
# 0x01 fills). The request is GetPicture_V30's 0x111149 with the name as typed (empty and 201-byte
# names are sent too). Reply: a body of 1..size bytes is copied and its length written -> TRUE;
# an empty body -> 43 with length 0; a body larger than the buffer -> 43 with its length written
# and nothing copied; status 0 / 2 / 13 / 23 -> 9 / 2 / 23 / 49. Natively the reserved bytes are
# zero (0xFF in byte 32 together with bytes 48..55 gave 17; not mapped further).
PICTURE_V50_NAME_MAX = 201  # longest name measured
PICTURE_V50_ERRORS = {0: 9, 2: 2, 13: 23, 23: 49}


def picture_v50_tail(name):
    if type(name) is not bytes or len(name) > PICTURE_V50_NAME_MAX or b'\0' in name:
        raise ValueError('Nome del file immagine non valido (0..%d byte, senza NUL).' % PICTURE_V50_NAME_MAX)
    return b'\x00\x00', name


def picture_v50_from_reply(status, body, capacity):
    """{'picture', 'length'} as GetPicture_V50 leaves them for this reply, or the SDK error."""
    if type(capacity) is not int or not 1 <= capacity <= 64 * 1024 ** 2:
        raise ValueError('Dimensione del buffer non valida (0 -> errore SDK 17).')
    if status != 1:
        raise devfam.DevfamError('Immagine rifiutata (stato %d).' % status, outcome='acknowledged', sdk_error=PICTURE_V50_ERRORS.get(status))
    if not body:
        raise devfam.DevfamError('Immagine vuota (errore SDK 43, lunghezza 0).', outcome='acknowledged', sdk_error=43)
    if len(body) > capacity:
        raise devfam.DevfamError('Immagine oltre il buffer (errore SDK 43, lunghezza %d).' % len(body), outcome='acknowledged', sdk_error=43)
    return {'picture': bytes(body), 'length': len(body)}


def get_picture_v50(device, name, capacity):
    """Read-only: the picture GetPicture_V50 would copy for this device file name."""
    bytes30, tail = picture_v50_tail(name)
    if type(capacity) is not int or not 1 <= capacity <= 64 * 1024 ** 2:
        raise ValueError('Dimensione del buffer non valida (0 -> errore SDK 17).')
    packet = bytearray(device.command(PICTURE_WIRE, tail)); packet[30:32] = bytes30
    try:
        with device.wire() as wire:
            wire.send(bytes(packet))
            _family, status, _returned, body = wire.frame()
    except devfam.native.NativeError:
        raise devfam.DevfamError("Lettura dell'immagine non completata.", outcome='uncertain') from None
    return picture_v50_from_reply(status, body, capacity)


# -- address queries to a DDNS / IP server (NET_DVR_GetAddrInfoByServer) ------------------
# Measured on the loopback bench (tools/rest_functions_sdk_capture.py section 'addr_info',
# 2026-11-30) with every socket and name lookup of the SDK process held to 127.0.0.1 by
# tools/loopback_netguard.py. The function takes (query type, input, input length, output,
# output length); the lengths must be exactly 512 and 1152 (type 0), 512 (types 1, 2, 3, 6,
# 7) or 1024 (types 4, 5), any other type or length -> error 17. The SDK opens one TCP
# connection to the server named in the input and sends:
#
# * types 0..5: an HTTP POST to port 80 (fixed) with an XML body. Type 0 country code
#   (WORD at 0, "%03d"), type 1 server type (WORD at 0); their server address at 2 and the
#   client-version suffix at 66. Types 2..5: server at 0, nickname at 64 (types 2, 4),
#   serial at 128 (types 3, 5), client-version suffix at 176. The suffix is required (empty
#   -> 17) and cut to 64 bytes; values are sent without any XML escaping.
# * types 6, 7: the resolve-server binary request of camera_native_resolve (command 1) to
#   the port at 64 (0 -> 80); type 6 sends the nickname at 66 (cut to 32 bytes), type 7
#   the serial at 130. The reply is decoded like GetDVRIPByResolveSvr_EX (the dotted IPv4
#   and its NUL at output 0, the port WORD at 48) except the size word: below 4 or above
#   260 -> 43 at once. No HTTP fallback.
#
# Server address: an IPv4 literal (inet_addr: 255.255.255.255 -> 17) or, if it contains a
# dot, a name resolved by the SDK; a dotless name ('localhost') or a leading space -> 17.
# Natively only canonical dotted IPv4 (not 0.0.0.0 / 255.255.255.255) and dotted host names
# of letters, digits and hyphens are accepted (the SDK also took '127.1', '1.2.3' -> 1.2.0.3,
# a trailing space, '_' and empty labels, and IPv6 literals).
#
# HTTP reply: the status line is ignored; a 'Content-Length:' header (exact case) is needed
# (missing -> 97; 0 -> FALSE with error 0; more than the bytes sent -> 9, fewer -> 97: the
# SDK stops reading once it has them); headers and body are read into 2048 bytes (headers not
# ending inside them -> 9; a body running past them is cut and the call returns TRUE with
# error 11 - refused here). The body is searched as text,
# not parsed as XML: a field is the text between the first '<name>' and the first '</name>'
# (raw: no entities, CDATA or trimming; case-sensitive; nesting and position ignored; either
# tag missing -> field not set). '</name>' before '<name>' made the SDK crash (access
# violation): refused here. 'ret' (missing -> 97): types 0..3 look only at the character after
# '<ret>': '1' -> 164 (types 0, 1) / 96 (types 2, 3), '2' -> 97 (types 0, 1); types 4, 5 need
# both tags: first character '1' -> 96, otherwise the status byte is atoi(text). Numbers are
# C atoi (leading blanks, sign, saturating at 32 bits) cut to 16 bits. Output layouts (the SDK
# zero-fills the part it writes): type 0 ddnsdomain at 0 and alarmdomain at 64 (64 bytes
# each); type 1 ip at 0 (64 bytes), port at 64; types 2, 3 ip at 0 (48 bytes), command port
# at 48 (always 0: no element fills it), httpport at 50; types 4, 5 status at 0, the types 2/3
# block at 2, region at 514 (bytes 1 and 54..513 untouched). A text longer than its field is
# refused here (the SDK copies past the field into the next ones).
ADDR_QUERY_SIZES = {0: 1152, 1: 512, 2: 512, 3: 512, 4: 1024, 5: 1024, 6: 512, 7: 512}  # output; the input is 512
ADDR_INPUT_SIZE = 512
ADDR_HTTP_PORT = 80
ADDR_REPLY_MAX = 2048
ADDR_BINARY_MAX = 260  # largest size word of a types 6/7 reply the SDK waits for
ADDR_CLIENT = b'HCNetSDK V6.1.9.4,'
ADDR_CLIENT_MAX = 64
ADDR_NICKNAME_MAX = {2: 63, 4: 63, 6: 64}  # 64 bytes run into the serial field (types 2, 4); type 6 sends 32
ADDR_SERIAL_MAX = {3: 47, 5: 47, 7: 48}
ADDR_SERVER_MAX = 63
_ADDR_PATHS = {0: (b'/mobileService/queryRegisterServer.do', True), 1: (b'/mobileService/queryServerInfo.do', False),
               2: (b'/deviceService/queryDeviceInfoByNickName.do', True), 3: (b'/deviceService/queryDeviceInfoBySerial.do', True),
               4: (b'/deviceService/checkDeviceInfo.do', False), 5: (b'/deviceService/checkDeviceInfo.do', False)}
_ADDR_XML = b'<?xml version="1.0" encoding="UTF-8"?>'
# result key -> (element, output offset, size: bytes of text or 2 for a WORD)
ADDR_FIELDS = {0: (('resolve_server', b'ddnsdomain', 0, 64), ('alarm_server', b'alarmdomain', 64, 64)),
               1: (('address', b'ip', 0, 64), ('port', b'port', 64, 2)),
               2: (('address', b'ip', 0, 48), ('http_port', b'httpport', 50, 2)),
               4: (('address', b'ip', 2, 48), ('http_port', b'httpport', 52, 2), ('region', b'region', 514, 2))}
ADDR_FIELDS[3], ADDR_FIELDS[5] = ADDR_FIELDS[2], ADDR_FIELDS[4]
_HOST_NAME = re.compile(r'[A-Za-z0-9-]+(\.[A-Za-z0-9-]+)+\Z')
_TEXT_REFUSED = frozenset(b'"&<>')


def _addr_server(server):
    if type(server) is not str or not 1 <= len(server) <= ADDR_SERVER_MAX or not server.isascii():
        raise ValueError('Indirizzo del server non valido (1..%d caratteri ASCII).' % ADDR_SERVER_MAX)
    parts = server.split('.')
    if all(part.isdigit() for part in parts):
        if len(parts) != 4 or any(len(p) > 3 or (len(p) > 1 and p[0] == '0') or int(p) > 255 for p in parts) \
                or server in ('0.0.0.0', '255.255.255.255'):
            raise ValueError('Indirizzo IPv4 non valido (solo la forma a.b.c.d canonica).')
        return server
    if not _HOST_NAME.match(server):
        raise ValueError('Nome del server non valido (lettere, cifre, trattini e almeno un punto).')
    return server


def _addr_text(value, limit, name, *, empty=True):
    if type(value) is not bytes or len(value) > limit or (not value and not empty):
        raise ValueError('%s non valido (%s..%d byte).' % (name, '0' if empty else '1', limit))
    if any(b < 0x20 or b == 0x7F or b in _TEXT_REFUSED for b in value):
        raise ValueError("%s non valido: niente caratteri di controllo ne' \" & < > (l'SDK non li codifica)." % name)
    return value


def addr_query_request(query_type, server, *, code=0, nickname=b'', serial=b'', client=b'', port=0):
    """(host, port, request bytes) NET_DVR_GetAddrInfoByServer sends for this query, byte for byte."""
    if type(query_type) is not int or query_type not in ADDR_QUERY_SIZES:
        raise ValueError('Tipo di interrogazione non valido (0..7).')
    host = _addr_server(server)
    if query_type >= 6:
        if code or client:
            raise ValueError('Codice e versione client non si usano nei tipi 6 e 7.')
        if type(port) is not int or not 0 <= port <= 0xFFFF:
            raise ValueError('Porta del server non valida (0..65535; 0 -> 80).')
        if query_type == 6:
            if serial:
                raise ValueError('Il tipo 6 interroga per nickname: niente seriale.')
            name = _addr_text(nickname, ADDR_NICKNAME_MAX[6], 'Nickname')[:resolve.NAME_MAX]
            return host, port or ADDR_HTTP_PORT, resolve.ip_by_name_request(name, b'')
        if nickname:
            raise ValueError('Il tipo 7 interroga per seriale: niente nickname.')
        return host, port or ADDR_HTTP_PORT, resolve.ip_by_name_request(b'', _addr_text(serial, ADDR_SERIAL_MAX[7], 'Seriale'))
    if port:
        raise ValueError('I tipi 0..5 usano sempre la porta 80.')
    client = _addr_text(client, ADDR_CLIENT_MAX, 'Versione client', empty=False)
    if query_type < 2:
        if nickname or serial:
            raise ValueError('Nickname e seriale non si usano nei tipi 0 e 1.')
        if type(code) is not int or not 0 <= code <= 0xFFFF:
            raise ValueError('Codice non valido (0..65535).')
        head = (b'<request country ="%03d" version="2.3"' if query_type == 0 else b'<request servertype="%d" version="1.0"') % code
    elif query_type in (2, 4):
        if code or serial:
            raise ValueError('Il tipo %d interroga per nickname: niente codice o seriale.' % query_type)
        head = b'<request nickname="%s" version="1.0"' % _addr_text(nickname, ADDR_NICKNAME_MAX[query_type], 'Nickname')
    else:
        if code or nickname:
            raise ValueError('Il tipo %d interroga per seriale: niente codice o nickname.' % query_type)
        head = b'<request serial="%s" version="1.0"' % _addr_text(serial, ADDR_SERIAL_MAX[query_type], 'Seriale')
    body = _ADDR_XML + head + b' clientversion="' + ADDR_CLIENT + client + b'"></request>'
    path, spaced = _ADDR_PATHS[query_type]
    form = (b'POST %s HTTP/1.1\r\nHost: %s\r\nContent-Type: text/xml; charset=utf-8\r\nContent-Length: %d\r\n\r\n' if spaced
            else b'POST %s HTTP/1.1\r\nHost:%s\r\nContent-Type:text/xml; charset=utf-8\r\nContent-Length: %d\r\n\r\n')
    return host, ADDR_HTTP_PORT, form % (path, host.encode('ascii'), len(body)) + body


def _atoi(text):
    """C atoi as the SDK runtime does it: leading blanks, one sign, digits; saturates at 32 bits."""
    text = text.lstrip(b' \t\n\v\f\r')
    sign = -1 if text[:1] == b'-' else 1
    if text[:1] in (b'-', b'+'):
        text = text[1:]
    digits = re.match(rb'[0-9]*', text).group()
    value = sign * int(digits) if digits else 0
    return max(-2 ** 31, min(2 ** 31 - 1, value))


def _addr_error(message, sdk_error):
    return devfam.DevfamError(message, outcome='acknowledged', sdk_error=sdk_error)


def _addr_tag(body, element):
    opening, closing = b'<' + element + b'>', b'</' + element + b'>'
    start, end = body.find(opening), body.find(closing)
    if start < 0 or end < 0:
        return None
    if end < start + len(opening):
        raise _addr_error("'</%s>' prima di '<%s>': l'SDK va in errore di accesso, risposta rifiutata." % (element.decode(), element.decode()), None)
    return body[start + len(opening):end]


def addr_query_http_body(response):
    """The body the SDK parses from an HTTP reply, or its error (see the notes above)."""
    if type(response) is not bytes:
        raise ValueError('Risposta non valida.')
    end = response.find(b'\r\n\r\n')
    if end < 0 or end + 4 > ADDR_REPLY_MAX:
        raise _addr_error('Intestazioni HTTP assenti o oltre 2048 byte (errore SDK 9).', 9)
    lengths = [line[15:] for line in response[:end].split(b'\r\n')[1:] if line.startswith(b'Content-Length:')]
    if not lengths:
        raise _addr_error('Content-Length assente (errore SDK 97).', 97)
    size = lengths[0].strip(b' ')
    if len(lengths) > 1 or not size.isdigit() or len(size) > 9:
        raise _addr_error('Content-Length non misurato: risposta rifiutata.', None)
    size = int(size)
    if end + 4 + size > ADDR_REPLY_MAX:
        raise _addr_error("Risposta oltre 2048 byte: l'SDK la tronca (TRUE con errore 11), qui e' rifiutata.", 11)
    body = response[end + 4:]
    if len(body) < size:
        raise _addr_error("Corpo piu' corto di Content-Length (errore SDK 9).", 9)
    if len(body) > size:
        raise _addr_error('Byte oltre Content-Length (errore SDK 97).', 97)
    if not size:
        raise _addr_error("Corpo vuoto: l'SDK restituisce FALSE senza codice d'errore.", 0)
    return body


def addr_query_binary_reply(response):
    """Types 6, 7: the resolve-server reply (LE32 size, 8 bytes, status byte, 4 bytes, IPv4 at
    17..20, LE16 port at 21..22; missing bytes count as zero). Unlike GetDVRIPByResolveSvr a size
    word below 4 or above 260 gives 43 at once; above the bytes sent -> 9; status != 1 -> 9."""
    if type(response) is not bytes or len(response) < 4:
        raise _addr_error('Nessuna risposta dal server (errore SDK 9).', 9)
    size = struct.unpack_from('<I', response)[0]
    if not 4 <= size <= ADDR_BINARY_MAX:
        raise _addr_error('Dimensione della risposta non accettata (errore SDK 43).', 43)
    if size > len(response):
        raise _addr_error('Risposta piu\' corta della dimensione dichiarata (errore SDK 9).', 9)
    body = response[:size] + bytes(max(0, 23 - size))
    if body[12] != 1:
        raise _addr_error('Il server ha rifiutato la richiesta (errore SDK 9).', 9)
    return {'address': ('%d.%d.%d.%d' % tuple(body[17:21])).encode('ascii'), 'cmd_port': struct.unpack_from('<H', body, 21)[0]}


def addr_query_reply(query_type, response):
    """Result dict GetAddrInfoByServer fills for this reply (HTTP response for types 0..5,
    resolve-server reply for types 6, 7), or DevfamError with the SDK error."""
    if type(query_type) is not int or query_type not in ADDR_QUERY_SIZES:
        raise ValueError('Tipo di interrogazione non valido (0..7).')
    if query_type >= 6:
        return addr_query_binary_reply(response)
    body = addr_query_http_body(response)
    result = {}
    if query_type in (4, 5):
        value = _addr_tag(body, b'ret')
        if value is None:
            raise _addr_error("'ret' assente o senza chiusura (errore SDK 97).", 97)
        if value[:1] == b'1':
            raise _addr_error('Il server ha risposto %r (errore SDK 96).' % value[:16], 96)
        result['status'] = _atoi(value) & 0xFF
    else:
        start = body.find(b'<ret>')
        if start < 0:
            raise _addr_error("'ret' assente (errore SDK 97).", 97)
        first = body[start + 5:start + 6]
        if first == b'1':
            code = 164 if query_type < 2 else 96
            raise _addr_error('Il server ha risposto 1... (errore SDK %d).' % code, code)
        if first == b'2' and query_type < 2:
            raise _addr_error('Il server ha risposto 2... (errore SDK 97).', 97)
    for key, element, _offset, size in ADDR_FIELDS[query_type]:
        value = _addr_tag(body, element)
        if size == 2:
            result[key] = 0 if value is None else _atoi(value) & 0xFFFF
        elif value is not None and len(value) > size:
            raise _addr_error("'%s' piu' lungo del campo (%d byte): l'SDK lo copia oltre, qui e' rifiutato." % (element.decode(), size), None)
        else:
            result[key] = value or b''
    if query_type in (2, 3, 4, 5):
        result['cmd_port'] = 0
    return result


def addr_query_output(query_type, result, canvas):
    """The output buffer as the SDK leaves it (``canvas``: its previous content) for ``result``."""
    out = bytearray(canvas[:ADDR_QUERY_SIZES[query_type]])
    if query_type >= 6:
        text = result['address'] + b'\0'
        out[0:len(text)] = text; struct.pack_into('<H', out, 48, result['cmd_port'])
        return bytes(out)
    base = 2 if query_type in (4, 5) else 0
    span = {0: 128, 1: 66}.get(query_type, 52)
    out[base:base + span] = bytes(span)
    if query_type in (4, 5):
        out[0] = result['status']; struct.pack_into('<H', out, 514, result['region'])
    for key, _element, offset, size in ADDR_FIELDS[query_type]:
        if size == 2:
            struct.pack_into('<H', out, offset, result[key])
        else:
            out[offset:offset + len(result[key])] = result[key]
    return bytes(out)


def _addr_receive(sock, binary):
    limit = ADDR_BINARY_MAX if binary else ADDR_REPLY_MAX
    data = b''
    while len(data) < limit:
        if binary and len(data) >= 4:
            size = struct.unpack_from('<I', data)[0]
            if not 4 <= size <= ADDR_BINARY_MAX or len(data) >= size:
                break
        if not binary:
            end = data.find(b'\r\n\r\n')
            if end >= 0:
                lengths = [line[15:].strip(b' ') for line in data[:end].split(b'\r\n')[1:] if line.startswith(b'Content-Length:')]
                if not lengths or not lengths[0].isdigit() or len(data) >= end + 4 + int(lengths[0][:9]):
                    break
        chunk = sock.recv(limit - len(data))
        if not chunk:
            break
        data += chunk
    return data


def get_addr_info_by_server(query_type, server, *, code=0, nickname=b'', serial=b'', client=b'', port=0, timeout=5, _http_port=None):
    """Read-only query of a DDNS / IP server: one connection, one request, never retried.
    ``_http_port`` replaces port 80 (loopback tests only)."""
    host, target, request = addr_query_request(query_type, server, code=code, nickname=nickname, serial=serial, client=client, port=port)
    if _http_port is not None and query_type < 6:
        target = _http_port
    try:
        sock = socket.create_connection((host, target), timeout=timeout)
    except OSError:
        raise devfam.DevfamError('Server non raggiungibile (errore SDK 7).', outcome='not_sent', sdk_error=7) from None
    try:
        with sock:
            sock.sendall(request)
            response = _addr_receive(sock, query_type >= 6)
    except OSError:
        raise devfam.DevfamError('Nessuna risposta dal server (errore SDK 9).', outcome='uncertain', sdk_error=9) from None
    return addr_query_reply(query_type, response)


# -- raw ("naked") data listener (NET_DVR_StartRecvNakedDataListen / SetNakedDataRecvCallBack /
# StopRecvNakedDataListen) --------------------------------------------------------------------
# Measured on the loopback bench (tools/rest_functions_sdk_capture.py section 'naked_data',
# 2026-11-30) with tools/loopback_netguard.py moving the SDK's listener to 127.0.0.1 (it binds the
# PC's LAN address). Any type is accepted and opens one TCP listener (UDP datagrams are ignored).
# Each connection carries one message: a LE32 total size, then the rest; the SDK ends the
# connection after it. A size of 0..3 or above 0x2000000 ends it at once; a size of 4 waits and
# ends without delivery when more bytes arrive; otherwise the first <size> bytes (size word
# included) are handed to the callback - type 1 only, with the sender's IPv4 text - and anything
# after them is dropped. A size above the bytes sent keeps the connection open. Stop and
# SetNakedDataRecvCallBack on an unknown handle -> FALSE / 17. Natively the listener binds the
# address the caller names (127.0.0.1 by default) and calls callback(sender_text, data).
NAKED_SIZE_MAX = 0x2000000
NAKED_DELIVERING_TYPE = 1


def naked_frame(received):
    """What the SDK does with the bytes received so far on one connection: 'wait', 'end' (no
    delivery) or the message bytes to deliver (the connection then ends)."""
    if len(received) < 4:
        return 'wait'
    size = struct.unpack_from('<I', received)[0]
    if size < 4 or size > NAKED_SIZE_MAX:
        return 'end'
    if size == 4:
        return 'wait' if len(received) == 4 else 'end'
    if len(received) < size:
        return 'wait'
    return bytes(received[:size])


class NakedDataListener:
    """Raw-data listener: TCP on ``host`` (127.0.0.1 unless the caller names another address),
    one message per connection as the SDK reads it; ``callback(sender_text, data)`` for type 1."""
    def __init__(self, kind, callback, host='127.0.0.1', port=0, *, idle=30):
        if type(kind) is not int or not -2 ** 31 <= kind < 2 ** 31:
            raise ValueError('Tipo non valido.')
        self.kind, self.callback, self.idle = kind, callback, idle
        self.server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.server.bind((host, port)); self.server.listen(16)
        self.address = self.server.getsockname(); self._stopped = False
        import threading
        self._thread = threading.Thread(target=self._accept, daemon=True); self._thread.start()

    def _accept(self):
        import threading
        while not self._stopped:
            try:
                conn, peer = self.server.accept()
            except OSError:
                return
            threading.Thread(target=self._serve, args=(conn, peer[0]), daemon=True).start()

    def _serve(self, conn, sender):
        received = b''
        with conn:
            conn.settimeout(self.idle)
            while True:
                state = naked_frame(received)
                if state == 'end':
                    return
                if state != 'wait':
                    if self.kind == NAKED_DELIVERING_TYPE and self.callback is not None:
                        self.callback(sender, state)
                    return
                try:
                    chunk = conn.recv(65536 if len(received) < 4 else min(1 << 20, max(1, struct.unpack_from('<I', received)[0] - len(received))))
                except OSError:
                    return
                if not chunk:
                    return
                received += chunk

    def stop(self):
        self._stopped = True
        try:
            self.server.close()
        except OSError:
            pass


# -- active-registration server (NET_DVR_StartServer / SetRegisterCallBack / StopServer) ----
# Measured on the loopback bench (tools/rest_functions_sdk_capture.py section 'register_server',
# 2026-11-30, with tools/loopback_netguard.py) by sampling what a fake device sends to the TCP
# listener of StartServer(address, port, 0). One message per connection: a LE32 size word, then
# the rest. The SDK waits at most 1 s for it (nothing, a partial message or a size of 4 -> reset
# after 1 s). It answers and calls the register callback only when the size is at least 32,
# byte 4 >= 3, byte 5 >= 32, bytes 8..11 are 00 01 00 00 and, in messages of 191 bytes or more,
# the BE32 at 187 does not exceed the bytes after 191 (a length); anything else is reset at once. Sizes up to 1 MiB were accepted (natively the limit).
# The callback gets a registration ID the SDK assigns (0 / 1 alternating on the bench), two
# structure pointers (the first one is described at REGISTER_ZERO_BLOCK below) and the user
# pointer. The answer is 60 bytes: the size word echoed,
# 03 20 03, byte 7 | 0x80, 00 01 00 00, message bytes 12..15, 00 00 00 03, message bytes 20..27,
# 00 00 00 1c 00 1c 01 00, the BE32 registration ID, 05 01 3d 4b, 16 zero bytes; then the
# connection is reset. StopServer: TRUE; on an unknown handle TRUE with error 12.
REGISTER_SIZE_MIN = 32
REGISTER_SIZE_MAX = 1 << 20
REGISTER_TIMEOUT = 1.0


def register_frame(received):
    """'wait', 'reject' or the complete message for the bytes received so far on one connection."""
    if len(received) < 4:
        return 'wait'
    size = struct.unpack_from('<I', received)[0]
    if size == 4:
        return 'wait' if len(received) == 4 else 'reject'
    if size < REGISTER_SIZE_MIN or size > REGISTER_SIZE_MAX:
        return 'reject'
    if len(received) < size:
        return 'wait'
    message = bytes(received[:size])
    if message[4] < 3 or message[5] < 32 or message[8:12] != b'\x00\x01\x00\x00':
        return 'reject'
    if size >= 191 and struct.unpack_from('!I', message, 187)[0] > size - 191:  # a length of the bytes from 191 on
        return 'reject'
    return message


def register_reply(message, registration_id):
    """The 60-byte answer the SDK sends to an accepted registration message."""
    out = bytearray(60)
    out[0:4] = message[0:4]
    out[4:8] = bytes([0x03, 0x20, 0x03, message[7] | 0x80])
    out[8:12] = b'\x00\x01\x00\x00'
    out[12:16] = message[12:16]
    out[16:20] = b'\x00\x00\x00\x03'
    out[20:28] = message[20:28]
    out[28:36] = bytes([0, 0, 0, 0x1C, 0, 0x1C, 1, 0])
    struct.pack_into('!I', out, 36, registration_id & 0xFFFFFFFF)
    out[40:44] = bytes([0x05, 0x01, 0x3D, 0x4B])
    return bytes(out)


# The register callback's first structure: bytes 0..31 are message bytes 199..230 and bytes
# 48..99 message bytes 247..298 (zero where the message is shorter), byte 100 is 1; bytes 32..47
# are message bytes 231..246 transformed as one 16-byte block (every input byte changes all 16;
# an all-zero block gives REGISTER_ZERO_BLOCK; neither a plain hash nor AES with an obvious key) -
# not reproduced, so SetRegisterCallBack stays not done. The native callback gets the raw message.
REGISTER_ZERO_BLOCK = bytes.fromhex('88f2db1ca6619e2e8f297709521c8820')


def register_device_fields(message):
    """The parts of the callback structure that are plain copies of the message (see above)."""
    padded = bytes(message) + bytes(max(0, 299 - len(message)))
    return {'first_32': padded[199:231], 'block_raw': padded[231:247], 'after_block': padded[247:299]}


class RegisterServer:
    """Active-registration listener on ``host`` (127.0.0.1 unless the caller names another
    address): one message per connection, ``callback(registration_id, sender_text, message)``
    for accepted ones, the SDK's answer, then the connection is closed."""
    def __init__(self, callback, host='127.0.0.1', port=0):
        import threading
        self.callback, self._next, self._lock = callback, 0, threading.Lock()
        self.server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.server.bind((host, port)); self.server.listen(16)
        self.address = self.server.getsockname(); self._stopped = False
        threading.Thread(target=self._accept, daemon=True).start()

    def _accept(self):
        import threading
        while not self._stopped:
            try:
                conn, peer = self.server.accept()
            except OSError:
                return
            threading.Thread(target=self._serve, args=(conn, peer[0]), daemon=True).start()

    def _serve(self, conn, sender):
        import time
        received = b''; deadline = time.monotonic() + REGISTER_TIMEOUT
        with conn:
            while True:
                state = register_frame(received)
                if state == 'reject':
                    return
                if state != 'wait':
                    with self._lock:
                        registration_id = self._next; self._next += 1
                    if self.callback is not None:
                        self.callback(registration_id, sender, state)
                    try:
                        conn.sendall(register_reply(state, registration_id))
                    except OSError:
                        pass
                    return
                left = deadline - time.monotonic()
                if left <= 0:
                    return
                conn.settimeout(left)
                try:
                    chunk = conn.recv(65536)
                except OSError:
                    return
                if not chunk:
                    return
                received += chunk

    def stop(self):
        self._stopped = True
        try:
            self.server.close()
        except OSError:
            pass
