# Copyright (C) 2026 LocalCamHub contributors
# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Private GET-only STDXML interoperability candidate, not enabled in production.

``read()`` recognizes only the named servicesSwitch JSON and deviceInfo XML GETs.
The generic tunnel at the end of this module (``isapi_request``) adds allowlisted
read-only GETs and PUT/POST/DELETE behind ``_allow_write=True``; no encryption
option, multipart or HTTP fallback exists.
The response prefix is three little-endian DWORDs: total body length, reserved
zero, format one. This shape was observed in one owner-camera SDK GET; native
read remains a private candidate. Unknown layouts fail closed. The earlier
zero-prefix fixture is accepted only by an explicit synthetic parser option.
"""
import json
import math
import re
import struct
import time
from datetime import datetime
import xml.etree.ElementTree as ET
from localcamhub_app.cameras.hikvision.camera_native import NativeError, Wire

COMMAND = 0x117000
STDXML_LOGIN_GATE = (79, 0x01)
MAX_JSON_BYTES = 4096
MAX_FRAME_BYTES = 16 + 12 + MAX_JSON_BYTES
_REQUESTS = {'services': b'GET /ISAPI/EZVIZ/IPC/System/servicesSwitch?format=json\r\n',
             'device_info': b'GET /ISAPI/System/deviceInfo\r\n'}
_XML_NS = 'http://www.hikvision.com/ver20/XMLSchema'
_DEVICE_FIELDS = frozenset(('deviceName','deviceID','deviceDescription','deviceLocation',
    'systemContact','model','serialNumber','macAddress','firmwareVersion',
    'firmwareReleasedDate','encoderVersion','encoderReleasedDate','bootVersion',
    'bootReleasedDate','hardwareVersion','deviceType','telecontrolID','supportBeep',
    'supportVideoLoss','firmwareVersionInfo'))


def _device_info(payload):
    """Strict bounded XML projection; identifiers and arbitrary text never escape."""
    try:
        if not payload or len(payload)>MAX_JSON_BYTES:raise ValueError()
        text=payload.decode('utf-8')
        # Ban all declarations other than a single UTF-8 XML declaration, all
        # entity references, comments/CDATA/DTD and processing instructions.
        if any(mark in text for mark in ('<!','&','\x00','\ufeff')):raise ValueError()
        if '<?' in text:
            declaration=re.match(r'''^<\?xml version=(["'])1\.0\1 encoding=(["'])UTF-8\2\?>''',text)
            if declaration is None or '<?' in text[declaration.end():]:raise ValueError()
        root=ET.fromstring(text)
        if root.tag!='{'+_XML_NS+'}DeviceInfo' or root.attrib!={'version':'2.0'} or (root.text or '').strip():raise ValueError()
        if len(root)>32:raise ValueError()
        values={}
        for node in root:
            if not isinstance(node.tag,str) or not node.tag.startswith('{'+_XML_NS+'}'):raise ValueError()
            name=node.tag[len(_XML_NS)+2:]
            if name not in _DEVICE_FIELDS or name in values or len(node) or node.attrib or (node.tail or '').strip():raise ValueError()
            value=(node.text or '').strip()
            if len(value)>256:raise ValueError()
            values[name]=value
        result={}
        for name in ('model','firmwareVersion'):
            value=values[name]
            pattern=r'[A-Za-z0-9][A-Za-z0-9._()/ +\-]{0,63}' if name=='model' else r'[Vv]?\d+(?:\.\d+){1,4}(?: build \d{6,8})?'
            if len(value)>64 or not re.fullmatch(pattern,value,flags=re.ASCII):raise ValueError()
            result[name]=value
        if 'firmwareReleasedDate' in values:
            value=values['firmwareReleasedDate']
            if not re.fullmatch(r'(?:build )?\d{6}|\d{8}|\d{4}-\d{2}-\d{2}',value,flags=re.ASCII):raise ValueError()
            date=value.removeprefix('build ')
            datetime.strptime(date,'%y%m%d' if len(date)==6 else '%Y%m%d' if len(date)==8 else '%Y-%m-%d')
            result['firmwareReleasedDate']=value
        for name in ('supportBeep','supportVideoLoss'):
            if name in values:
                if values[name] not in ('true','false'):raise ValueError()
                result[name]=values[name]=='true'
        return result
    except (ET.ParseError,UnicodeError,ValueError,TypeError,KeyError,RecursionError,OverflowError):
        raise NativeError('Risposta informazioni STDXML non riconosciuta o non riuscita.') from None


def _request(operation, body):
    if type(operation) is not str or operation not in _REQUESTS:
        raise NativeError('Lettura STDXML non consentita.')
    if type(body) is not bytes or body:
        raise NativeError('Le letture STDXML non accettano un corpo.')
    return _REQUESTS[operation]


def request_tail(operation='services', *, body=b''):
    """Original serializer, compared with the official SDK on loopback only."""
    request = _request(operation, body)
    return b'\0' * 8 + struct.pack('!2I', 12 + len(request), len(request)) + b'\1\0\0\0' + request


def _pairs(items):
    result = {}
    for key, value in items:
        if key in result: raise ValueError('duplicate key')
        result[key] = value
    return result


def _constant(value):
    raise ValueError('nonfinite JSON')


def _services(payload):
    try:
        if not payload or len(payload) > MAX_JSON_BYTES: raise ValueError()
        document = json.loads(payload.decode('utf-8'), object_pairs_hook=_pairs, parse_constant=_constant)
        if type(document) is not dict or not set(document) <= {'servicesSwitch', 'statusCode', 'statusString', 'subStatusCode'}:
            raise ValueError()
        if 'statusCode' in document and (type(document['statusCode']) is not int or document['statusCode'] != 1):
            raise ValueError()
        if 'statusString' in document and document['statusString'] != 'OK': raise ValueError()
        if 'subStatusCode' in document and document['subStatusCode'] != 'ok': raise ValueError()
        values = document['servicesSwitch']
        if type(values) is not dict or not {'hiksdk', 'web', 'rtsp'} <= set(values) <= {'hiksdk', 'web', 'rtsp', 'upnp'}:
            raise ValueError()
        if any(type(value) is not int or value not in (0, 1) for value in values.values()): raise ValueError()
        return {name: bool(value) for name, value in values.items()}
    except (UnicodeError, ValueError, TypeError, KeyError, RecursionError, OverflowError):
        # Do not include an error response, a URL or arbitrary device text.
        raise NativeError('Risposta servizi STDXML non riconosciuta o non riuscita.') from None


def _header(header):
    if type(header) is not bytes or len(header) != 16:
        raise NativeError('Intestazione STDXML non valida.')
    size, opaque_word, status, returned = struct.unpack('!4I', header)
    # The second word varies with content; it is not treated as a fixed family
    # or a verified checksum. Status and returned word are checked separately.
    if not 29 <= size <= MAX_FRAME_BYTES or status != 1 or returned != 0:
        raise NativeError('Lettura STDXML rifiutata o oltre il limite.')
    return size


def parse_response(frame, operation='services', *, synthetic_zero=False):
    """Return a minimal services DTO; never treat nonempty output as success."""
    _request(operation, b'')
    if type(frame) is not bytes or len(frame) < 16:
        raise NativeError('Risposta STDXML non valida.')
    size = _header(frame[:16])
    if len(frame) != size or type(synthetic_zero) is not bool:
        raise NativeError('Formato della risposta STDXML non verificato.')
    prefix = frame[16:28]
    if synthetic_zero:
        # Fixture-only compatibility; never selected by read or fallback.
        valid = prefix == b'\0' * 12
    else:
        length, reserved, format_code = struct.unpack('<3I', prefix)
        valid = length == size - 16 and reserved == 0 and format_code == 1
    if not valid: raise NativeError('Metadati della risposta STDXML non verificati.')
    return _device_info(frame[28:]) if operation=='device_info' else _services(frame[28:])


def read(device, operation='services', *, body=b'', timeout_seconds=5):
    """Use a caller-owned, already authenticated private native session.

    Input is validated before opening its command socket. The current command
    wire has an absolute maximum of 10 seconds, independent of the session's
    longer deadline. The session itself is not modified. No retry or fallback.
    This entry point is deliberately absent from HTTP routes and worker input.
    """
    tail = request_tail(operation, body=body)
    if type(timeout_seconds) not in (int, float) or not math.isfinite(timeout_seconds) or not .1 <= timeout_seconds <= 10:
        raise NativeError('Limite temporale STDXML non valido.')
    # Login gate (tools/server_login_gates_capture.py): with bit 0 of byte 79 of the second login
    # reply set, NET_DVR_STDXMLConfig fails locally with 23 and sends nothing; the same here.
    info = getattr(device, 'login_info', None)
    byte, mask = STDXML_LOGIN_GATE
    if type(info) in (bytes, bytearray) and len(info) > byte and info[byte] & mask:
        raise NativeError('STDXML non supportato da questa telecamera (errore SDK 23): nessuna richiesta inviata.')
    deadline = time.monotonic() + timeout_seconds
    # Supply the command deadline before connect, without mutating a shared
    # session deadline or relying on Session.wire's longer default budget.
    wire = Wire(device.host, min(device.deadline, deadline), device.stop, idle=timeout_seconds)
    try:
        wire.send(device.command(COMMAND, tail))
        header = wire.read(16)
        size = _header(header)
        frame = header + wire.read(size - 16)
        result = parse_response(frame, operation)
        # Native Wire checks before recv; the final recv/schema can cross the
        # deadline or observe cancellation, so also check before returning.
        wire.check()
        return result
    finally:
        wire.close()


# ---------------------------------------------------------------------------
# Generic ISAPI tunnel (NET_DVR_STDXMLConfig / _Conv), measured on HCNetSDK
# V6.1.9.4 against a loopback fake (tools/stdxml_sdk_capture.py ->
# test_stdxml_sdk_fixtures.json):
#   tail = 8 zero bytes + block(request line) [+ block(body) when a body is given],
#   block = BE32(12 + len) + BE32(len) + LE32(1) + data; the request line gets
#   "\r\n" appended when missing; GET/PUT/POST/DELETE -> 0x117000/1/2/3; a
#   lowercase method fails locally (error 17); byForceEncrpt=1 changed nothing on
#   the bench; _Conv produced identical requests.
#   Reply: the SDK skips the first 12 body bytes whatever they hold, returns
#   len(body) - 12 as dwReturnedXMLSize, copies the rest, fails with 43 when the
#   output buffer is smaller, returns TRUE for an ISAPI ResponseStatus document,
#   and maps wire status 2 -> 2, 13 -> 23, 23 -> 49.
# The native parser is stricter on the descriptor (little-endian length, zero,
# format 1: the only form seen on a real camera) and fails closed otherwise.
# GETs are limited to an allowlist of read-only endpoints; every other method
# needs ``_allow_write=True``, checked before any other argument.
# ---------------------------------------------------------------------------
METHOD_COMMANDS = {'GET': 0x117000, 'PUT': 0x117001, 'POST': 0x117002, 'DELETE': 0x117003}
STATUS_ERRORS = {2: 2, 13: 23, 23: 49}
BUFFER_TOO_SMALL = 43
MAX_TUNNEL_BYTES = 256 * 1024
MAX_PATH = 512
MAX_DEPTH = 32
MAX_NODES = 4096
_N = r'\d{1,4}'
_NAME = r'[A-Za-z][A-Za-z0-9_-]{0,63}'
READ_ALLOWLIST = tuple(re.compile(pattern) for pattern in (
    r'/ISAPI/System/deviceInfo', r'/ISAPI/System/capabilities', r'/ISAPI/System/time', r'/ISAPI/System/time/ntpServers',
    r'/ISAPI/System/status', r'/ISAPI/System/Network/capabilities', r'/ISAPI/System/Video/inputs/channels(?:/%s)?' % _N,
    r'/ISAPI/System/Audio/channels(?:/%s)?' % _N, r'/ISAPI/System/TwoWayAudio/channels(?:/%s)?' % _N,
    r'/ISAPI/Streaming/channels(?:/%s(?:/capabilities)?)?' % _N, r'/ISAPI/Streaming/status',
    r'/ISAPI/Image/channels(?:/%s(?:/%s)?(?:/capabilities)?)?' % (_N, _NAME),
    r'/ISAPI/Event/capabilities', r'/ISAPI/Event/triggers(?:/%s)?' % _NAME, r'/ISAPI/Event/notification/httpHosts/capabilities',
    r'/ISAPI/ContentMgmt/capabilities', r'/ISAPI/ContentMgmt/Storage', r'/ISAPI/ContentMgmt/Storage/hdd(?:/%s)?' % _N,
    r'/ISAPI/ContentMgmt/Storage/capabilities', r'/ISAPI/ContentMgmt/record/tracks(?:/%s)?' % _N,
    r'/ISAPI/PTZCtrl/channels/%s/capabilities' % _N, r'/ISAPI/Smart/capabilities',
    r'/ISAPI/EZVIZ/IPC/System/servicesSwitch',
))
_QUERY = re.compile(r'(?:\?format=json)?')
_WRITE_PATH = re.compile(r'/ISAPI/[A-Za-z0-9_/.-]{1,%d}(?:\?[A-Za-z0-9_=&.-]{1,128})?' % MAX_PATH)


class TunnelError(NativeError):
    """SDK-style failure: ``code`` is the NET_DVR_GetLastError value the SDK reports."""
    def __init__(self, code, returned_size=0):
        super().__init__('Richiesta ISAPI non riuscita (codice %d).' % code); self.code = code; self.returned_size = returned_size
        self.sdk_error = code


def _block(data):
    return struct.pack('!2I', 12 + len(data), len(data)) + b'\1\0\0\0' + data


def _request_line(method, path):
    if type(method) is not str or method not in METHOD_COMMANDS:
        raise NativeError('Metodo ISAPI non consentito.')
    if type(path) is not str or not path.isascii() or len(path) > MAX_PATH or '..' in path or '//' in path:
        raise NativeError('Percorso ISAPI non valido.')
    if method == 'GET':
        base, _, query = path.partition('?')
        if not any(rule.fullmatch(base) for rule in READ_ALLOWLIST) or not _QUERY.fullmatch('?' + query if query else ''):
            raise NativeError('Lettura ISAPI non nell\'elenco consentito.')
    elif not _WRITE_PATH.fullmatch(path):
        raise NativeError('Percorso ISAPI non valido.')
    return ('%s %s\r\n' % (method, path)).encode('ascii')


def isapi_tail(method, path, body=b'', *, _allow_write=False):
    """0x1170xx tail exactly as NET_DVR_STDXMLConfig sends it (compared with the SDK)."""
    if method != 'GET' and _allow_write is not True:
        raise PermissionError('Scrittura ISAPI non consentita senza autorizzazione esplicita.')
    line = _request_line(method, path)
    if type(body) is not bytes or len(body) > MAX_TUNNEL_BYTES:
        raise NativeError('Corpo ISAPI non valido.')
    if method == 'GET' and body:
        raise NativeError('Le letture ISAPI non accettano un corpo.')
    return b'\0' * 8 + _block(line) + (_block(body) if body else b'')


def isapi_command(method):
    if method not in METHOD_COMMANDS:
        raise NativeError('Metodo ISAPI non consentito.')
    return METHOD_COMMANDS[method]


def tunnel_header(header):
    """Size of a tunnel reply; error statuses map as measured, others fail closed."""
    if type(header) is not bytes or len(header) != 16:
        raise NativeError('Intestazione ISAPI non valida.')
    size, _opaque, status, _returned = struct.unpack('!4I', header)
    if status != 1:
        if status in STATUS_ERRORS and size == 16:
            raise TunnelError(STATUS_ERRORS[status])
        raise NativeError('Risposta ISAPI con stato non misurato.')
    if not 16 <= size <= 16 + 12 + MAX_TUNNEL_BYTES:
        raise NativeError('Risposta ISAPI oltre il limite.')
    return size


def tunnel_payload(frame, out_size=MAX_TUNNEL_BYTES):
    """Payload bytes of a tunnel reply (descriptor checked), as the SDK copies them."""
    if type(frame) is not bytes or len(frame) < 16:
        raise NativeError('Risposta ISAPI non valida.')
    size = tunnel_header(frame[:16])
    if len(frame) != size:
        raise NativeError('Lunghezza della risposta ISAPI non coerente.')
    body = frame[16:]
    if not body:
        return b''  # measured: TRUE, nothing returned
    if len(body) < 12:
        raise NativeError('Descrittore della risposta ISAPI non verificato.')
    length, reserved, format_code = struct.unpack('<3I', body[:12])
    if length != len(body) or reserved != 0 or format_code != 1:
        raise NativeError('Descrittore della risposta ISAPI non verificato.')
    payload = body[12:]
    if type(out_size) is not int or out_size < 0:
        raise ValueError('Dimensione del buffer non valida.')
    if len(payload) > out_size:
        raise TunnelError(BUFFER_TOO_SMALL, len(payload))
    return payload


def isapi_request(device, method, path, body=b'', *, _allow_write=False, timeout_seconds=5, out_size=MAX_TUNNEL_BYTES):
    """One ISAPI request over the authenticated native session; no retry, no fallback.

    Validation (write permission first) happens before any socket is opened.
    """
    tail = isapi_tail(method, path, body, _allow_write=_allow_write)
    if type(timeout_seconds) not in (int, float) or not math.isfinite(timeout_seconds) or not .1 <= timeout_seconds <= 10:
        raise NativeError('Limite temporale ISAPI non valido.')
    deadline = time.monotonic() + timeout_seconds
    wire = Wire(device.host, min(device.deadline, deadline), device.stop, idle=timeout_seconds)
    try:
        wire.send(device.command(METHOD_COMMANDS[method], tail))
        header = wire.read(16)
        size = tunnel_header(header)
        frame = header + wire.read(size - 16)
        payload = tunnel_payload(frame, out_size)
        wire.check()
        return payload
    finally:
        wire.close()


isapi_request_conv = isapi_request  # NET_DVR_STDXMLConfig_Conv: identical wire form on the bench


def parse_xml(payload):
    """Bounded XML tree: UTF-8 only, no DTD/entities/PI beyond the declaration, depth/node limits."""
    try:
        if type(payload) is not bytes or not payload or len(payload) > MAX_TUNNEL_BYTES:
            raise ValueError()
        text = payload.decode('utf-8')
        if any(mark in text for mark in ('<!', '&#', '\x00', '﻿')) or re.search(r'&(?!(?:amp|lt|gt|quot|apos);)', text):
            raise ValueError()
        if '<?' in text:
            declaration = re.match(r'''^<\?xml version=(["'])1\.0\1(?: encoding=(["'])UTF-8\2)?\?>''', text)
            if declaration is None or '<?' in text[declaration.end():]:
                raise ValueError()
        root = ET.fromstring(text)
        count = 0
        stack = [(root, 1)]
        while stack:
            node, depth = stack.pop(); count += 1
            if depth > MAX_DEPTH or count > MAX_NODES:
                raise ValueError()
            stack.extend((child, depth + 1) for child in node)
        return root
    except (ET.ParseError, UnicodeError, ValueError, RecursionError):
        raise NativeError('Risposta XML ISAPI non riconosciuta.') from None


def parse_json(payload):
    """Bounded JSON: duplicate keys and non-finite numbers rejected, depth limit."""
    try:
        if type(payload) is not bytes or not payload or len(payload) > MAX_TUNNEL_BYTES:
            raise ValueError()
        document = json.loads(payload.decode('utf-8'), object_pairs_hook=_pairs, parse_constant=_constant)
        stack = [(document, 1)]
        while stack:
            value, depth = stack.pop()
            if depth > MAX_DEPTH:
                raise ValueError()
            if isinstance(value, dict):
                stack.extend((item, depth + 1) for item in value.values())
            elif isinstance(value, list):
                stack.extend((item, depth + 1) for item in value)
        return document
    except (UnicodeError, ValueError, TypeError, RecursionError, OverflowError):
        raise NativeError('Risposta JSON ISAPI non riconosciuta.') from None


def response_status(payload):
    """statusCode/subStatusCode of an ISAPI ResponseStatus (XML or JSON), or None.

    The SDK returns TRUE for such documents; callers must check them explicitly.
    """
    if not payload:
        return None
    if payload.lstrip()[:1] == b'{':
        document = parse_json(payload)
        if type(document) is dict and 'statusCode' in document:
            return {'statusCode': document.get('statusCode'), 'subStatusCode': document.get('subStatusCode')}
        return None
    root = parse_xml(payload)
    if root.tag.rsplit('}', 1)[-1] != 'ResponseStatus':
        return None
    values = {child.tag.rsplit('}', 1)[-1]: (child.text or '').strip() for child in root}
    code = values.get('statusCode', '')
    return {'statusCode': int(code) if code.isdigit() else code, 'subStatusCode': values.get('subStatusCode')}
