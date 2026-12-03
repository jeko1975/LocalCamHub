# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Private native GetSTDConfig/SetSTDConfig/STDControl/GetSTDAbility (XML data type).

Never selected by production HTTP or the worker; it does not load the vendor SDK.
Measured black-box on the loopback bench of tools/sdk_oracle.py (2026-11-27,
tools/fn_maintenance_sdk_capture.py cases ``std``, ``std_scan`` and ``std_channels``, fixture
test_fn_maintenance_sdk_fixtures.json), synthetic data only:

* the four functions are an SDK-side table from dwCommand to an ISAPI request line sent
  through the STDXML tunnel of camera_native_stdxml: GetSTDConfig and GetSTDAbility use
  command 0x117000, SetSTDConfig and STDControl 0x117001, whatever the HTTP method of the line;
  the tail is 8 zero bytes + the request-line block (+ for Set/Control the XML block made of
  the first dwXmlSize bytes of lpXmlBuffer);
* the condition buffer (first LE32) is the channel: it is substituted into the path and, for
  most per-channel commands, also written to header bytes 30:32 with family 0x63000002;
  ``camera_native_fn_layouts.STD`` holds the 617 commands whose form was identical for
  conditions 1, 2 and 37 (dwCommand 0..15999 scanned; 3 values crashed the SDK);
* XML data type (byDataType 1): the tunnel reply payload is copied into lpXmlBuffer with a NUL
  (error 43 when it does not fit); header-only status 13 -> 23, closed connection -> 9;
* structure data type (0): the SDK converts XML <-> NET_DVR_* structures per command; that
  conversion is NOT reproduced here (requests refused with ``NotMeasured``).

Layouts: NET_DVR_STD_CONFIG (104 bytes on x64), NET_DVR_STD_CONTROL (104), NET_DVR_STD_ABILITY
(80), public documentation order. Writes need ``_allow_write=True`` (checked first).
"""
import struct

from localcamhub_app.cameras.hikvision import camera_native_stdxml as stdxml
from localcamhub_app.cameras.hikvision.camera_native_fn_layouts import STD
from localcamhub_app.cameras.hikvision.camera_native_fn_common import FunctionError as MaintenanceError, NotMeasured, OptInRequired

GET_COMMAND = 0x117000
SET_COMMAND = 0x117001
FAMILY = 0x63000000
FAMILY_CHANNEL = 0x63000002
API_COMMAND = {'get': GET_COMMAND, 'ability': GET_COMMAND, 'set': SET_COMMAND, 'control': SET_COMMAND}
STD_CONFIG_BYTES, STD_CONTROL_BYTES, STD_ABILITY_BYTES = 104, 104, 80
XML_DATA_TYPE = 1
SDK_PARAMETER_ERROR = 17
SDK_BUFFER_SMALL = 43
STATUS_ERRORS = {13: 23}


class StdError(MaintenanceError):
    pass


def entry(command):
    row = STD.get(command)
    if row is None:
        raise StdError('Comando STD non misurato.', sdk_error=SDK_PARAMETER_ERROR)
    method, template, header, family_one, family_other, apis = row
    return {'method': method, 'template': template, 'header_channel': header, 'family_channel_1': family_one,
            'family_other': family_other, 'apis': apis}


def request_line(command, channel=1):
    row = entry(command)
    if type(channel) is not int or not 0 <= channel <= 0xFFFFFFFF:
        raise StdError('Condizione non valida.', sdk_error=SDK_PARAMETER_ERROR)
    path = row['template'].format(channel=channel)
    return ('%s %s\r\n' % (row['method'], path)).encode('ascii')


def request(api, command, channel=1, xml=b'', *, data_type=XML_DATA_TYPE):
    """(command word, family word, header channel, tail) as the SDK sends them."""
    if api not in API_COMMAND:
        raise ValueError('Funzione STD sconosciuta.')
    if data_type != XML_DATA_TYPE and api != 'ability':
        raise NotMeasured('Conversione struttura <-> XML del tipo dati %r non riprodotta.' % data_type)
    row = entry(command)
    if api not in row['apis']:
        raise StdError('Comando STD non inviato da questa funzione sul banco.', sdk_error=SDK_PARAMETER_ERROR)
    line = request_line(command, channel)
    tail = b'\0' * 8 + stdxml._block(line)
    if api in ('set', 'control') and xml:
        if type(xml) not in (bytes, bytearray):
            raise ValueError('XML non valido.')
        tail += stdxml._block(bytes(xml))
    header = channel if row['header_channel'] else 0
    family = row['family_channel_1'] if channel == 1 else row['family_other']
    return API_COMMAND[api], family, header, tail


def packet(device, api, command, channel=1, xml=b''):
    word, family, header, tail = request(api, command, channel, xml)
    raw = bytearray(device.command(word, tail))
    struct.pack_into('!I', raw, 4, family)
    struct.pack_into('!H', raw, 30, header & 0xFFFF)
    return bytes(raw)


def xml_output(frame, capacity):
    """lpXmlBuffer content for a tunnel reply frame (payload + NUL)."""
    try:
        payload = stdxml.tunnel_payload(bytes(frame), max(capacity - 1, 0))
    except stdxml.TunnelError as error:
        code = error.code if error.code != stdxml.BUFFER_TOO_SMALL else SDK_BUFFER_SMALL
        raise StdError('Risposta STD rifiutata.', outcome='acknowledged', sdk_error=code) from None
    return payload + b'\0'


def check_dev_xml_len(dev_xml_len):
    """Measured (case ``runtime_settings``): after SetDevXmlLen(user, n) with n & 0xFFFF == 0 the
    four STD functions fail locally with 23 and send nothing. ``None`` = never set."""
    if dev_xml_len is not None and dev_xml_len & 0xFFFF == 0:
        raise StdError('Lunghezza XML del dispositivo nulla (SetDevXmlLen): funzione STD non disponibile.', sdk_error=23)


def get(device, command, channel=1, capacity=65536, *, dev_xml_len=None):
    """GetSTDConfig (XML data type): one request, no retry; returns the XML bytes."""
    check_dev_xml_len(dev_xml_len)
    frame = _send(device, packet(device, 'get', command, channel))
    return xml_output(frame, capacity)[:-1]


def ability(device, command, channel=1, capacity=65536, *, dev_xml_len=None):
    check_dev_xml_len(dev_xml_len)
    frame = _send(device, packet(device, 'ability', command, channel))
    return xml_output(frame, capacity)[:-1]


def set(device, command, xml, channel=1, *, _allow_write=False, dev_xml_len=None):  # noqa: A001 - SDK name
    """SetSTDConfig (XML data type). Returns the write result; every refusal raises."""
    if _allow_write is not True:
        raise OptInRequired('Operazione protetta: serve _allow_write=True esplicito.')
    check_dev_xml_len(dev_xml_len)
    return write_result(_send(device, packet(device, 'set', command, channel, xml)))


def control(device, command, xml=b'', channel=1, *, _allow_write=False, dev_xml_len=None):
    """STDControl (XML data type). Returns the write result; every refusal raises."""
    if _allow_write is not True:
        raise OptInRequired('Operazione protetta: serve _allow_write=True esplicito.')
    check_dev_xml_len(dev_xml_len)
    return write_result(_send(device, packet(device, 'control', command, channel, xml)))


# Header-only statuses of a SetSTDConfig/STDControl reply -> SDK error (both functions, bench
# case ``std_write_replies``); a closed connection -> 9, a bad tunnel descriptor -> 790.
WRITE_STATUS_ERRORS = {0: 9, 2: 2, 3: 1, 4: 2, 13: 23, 23: 49}
SDK_CLOSED, SDK_BAD_DESCRIPTOR = 9, 790


def write_result(frame):
    """Result of a SetSTDConfig/STDControl reply frame. Never reports success for a refusal.

    Measured: the positive ACK or an empty status-1 frame -> TRUE; header-only statuses as in
    WRITE_STATUS_ERRORS; a payload with a bad descriptor -> 790. The SDK also returns TRUE when
    the payload is an ISAPI ResponseStatus whose statusCode is not 1: the native client is
    stricter and raises (``sdk_error`` None, outcome acknowledged) so that a device refusal is
    never taken for success.
    """
    frame = bytes(frame)
    if len(frame) < 16:
        raise StdError('Risposta STD troncata: esito incerto, rileggere prima di riprovare.', outcome='uncertain', sdk_error=SDK_CLOSED)
    size, _opaque, status, returned = struct.unpack_from('!4I', frame)
    if size != len(frame):
        raise StdError('Lunghezza della risposta STD non coerente.', outcome='uncertain')
    if status != 1:
        if size == 16 and status in WRITE_STATUS_ERRORS:
            raise StdError('Scrittura STD rifiutata dal dispositivo.', outcome='acknowledged', sdk_error=WRITE_STATUS_ERRORS[status])
        raise StdError('Stato della risposta STD non misurato: rileggere prima di riprovare.', outcome='uncertain')
    if size == 16:
        return {'acknowledged': True, 'payload': b'', 'device_state_verified': False}
    body = frame[16:]
    if len(body) < 12:
        raise StdError('Descrittore della risposta STD non valido.', outcome='acknowledged', sdk_error=SDK_BAD_DESCRIPTOR)
    length, reserved, form = struct.unpack_from('<3I', body)
    if length != len(body) or reserved != 0 or form != 1:
        raise StdError('Descrittore della risposta STD non valido.', outcome='acknowledged', sdk_error=SDK_BAD_DESCRIPTOR)
    payload = bytes(body[12:])
    code = response_status_code(payload)
    if code is not None and code != 1:
        raise StdError('Il dispositivo ha rifiutato la scrittura STD (statusCode %d).' % code, outcome='acknowledged')
    return {'acknowledged': True, 'payload': payload, 'device_state_verified': False}


def response_status_code(payload):
    """statusCode of an ISAPI ResponseStatus payload, or None when it is not one."""
    import re
    if b'ResponseStatus' not in payload[:512]:
        return None
    match = re.search(rb'<statusCode>\s*(-?\d{1,6})\s*</statusCode>', payload)
    if match is None:
        raise StdError('ResponseStatus senza statusCode leggibile: esito incerto.', outcome='uncertain')
    return int(match.group(1))


def _send(device, raw):
    from localcamhub_app.cameras.hikvision import camera_native as native
    stage = 'connect'
    try:
        with device.wire() as wire:
            stage = 'send'
            wire.send(raw)
            stage = 'reply'
            header = wire.read(16)
            size = struct.unpack_from('!I', header)[0]
            if not 16 <= size <= 16 + 12 + stdxml.MAX_TUNNEL_BYTES:
                raise StdError('Risposta STD oltre il limite.', outcome='uncertain')
            return header + wire.read(size - 16)
    except native.NativeError:
        if stage == 'connect':
            raise StdError('Collegamento non riuscito: nessuna richiesta inviata.') from None
        raise StdError('Connessione chiusa prima della risposta: esito incerto, rileggere prima di riprovare.',
                       outcome='uncertain', sdk_error=SDK_CLOSED) from None
