# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Read-only NET_DVR_GetDeviceAbility for every XML/plain ability type (command 0x11000).

Measured on HCNetSDK V6.1.9.4 against a loopback fake device
(tools/ability_sdk_capture.py -> test_ability_sdk_fixtures.json):

* every swept type (0x000-0x01F, 0x100-0x10F, 0x200-0x20F, 0x300-0x305, 0x403-0x805 blocks,
  0x1000-0x1003) is sent as command 0x11000 with tail = type (BE32) + the input
  buffer verbatim (no NUL added); a NULL input sends the type alone;
* types 0x400, 0x401, 0x402 are NOT sent as 0x11000: the SDK reinterprets the input
  as a binary structure and sends commands 0x1110D0 / 0x111164 / 0x1110D1. They are
  refused here (``BINARY_TYPES``) because their structures are not established;
* the reply body is copied verbatim (binary prefix and NULs included) and the rest
  of the output buffer is zero-filled; a body longer than the output buffer fails
  with error 43 (buffer zeroed); an empty body succeeds; the fourth header word is
  ignored;
* device status words map to SDK errors 2->2, 13->23, 23->49, 1000->1000 (the same
  values the login status sweep shows). Other statuses were not measured for this
  command and fail closed with ``UnmeasuredReply``.

Family word: the SDK sent 0x63000000 on the bench (with its own ...0101 login);
earlier real-camera traces used 0x63000002 for 0x11000 and the native modules send
that. ``FAMILY`` keeps the physically used value.
"""
from __future__ import annotations
import struct
from xml.etree import ElementTree as ET
from localcamhub_app.cameras.hikvision import camera_native as native
from localcamhub_app.cameras.hikvision import camera_native_ability as ability_v1
from localcamhub_app.cameras.hikvision import camera_native_header_reply as header_reply

COMMAND = 0x11000
FAMILY = ability_v1.SETTINGS_FAMILY
MAX_INPUT = 64 * 1024
MAX_REPLY = 1024 ** 2
BUFFER_TOO_SMALL = 43
# Full status table measured on the bench for 0x11000 (test_pyezvizapi_ptz_ack_fixtures.json,
# status sweep): the same as PTZ and GET1040.
STATUS_ERRORS = dict(header_reply.SDK_ERRORS)
BINARY_TYPES = frozenset({0x400, 0x401, 0x402})
# Public HCNetSDK names of the documented types (wire form measured for all of them).
ABILITY_TYPES = {
    0x001: 'DEVICE_SOFTHARDWARE_ABILITY', 0x002: 'DEVICE_NETWORK_ABILITY', 0x003: 'DEVICE_ENCODE_ALL_ABILITY',
    0x004: 'DEVICE_ENCODE_CURRENT', 0x005: 'IPC_FRONT_PARAMETER', 0x006: 'IPC_UPGRADE_DESCRIPTION',
    0x007: 'DEVICE_RAID_ABILITY', 0x008: 'DEVICE_ENCODE_ALL_ABILITY_V20', 0x009: 'IPC_FRONT_PARAMETER_V20',
    0x00A: 'DEVICE_ALARM_ABILITY', 0x00B: 'DEVICE_DYNCHAN_ABILITY', 0x00C: 'DEVICE_USER_ABILITY',
    0x00D: 'DEVICE_NETAPP_ABILITY', 0x00E: 'DEVICE_VIDEOPIC_ABILITY', 0x00F: 'DEVICE_JPEG_CAP_ABILITY',
    0x010: 'DEVICE_SERIAL_ABILITY', 0x011: 'DEVICE_ABILITY_INFO', 0x012: 'STREAM_ABILITY',
    0x013: 'SYSTEM_MANAGMENT_ABILITY', 0x014: 'IP_VIEW_DEV_ABILITY', 0x100: 'VCA_DEV_ABILITY',
    0x110: 'VCA_CHAN_ABILITY', 0x200: 'MATRIXDECODER_ABILITY', 0x201: 'DECODER_ABILITY',
}
MEASURED_TYPES = frozenset(list(range(0, 0x20)) + list(range(0x100, 0x110)) + list(range(0x200, 0x210)) + [
    base + i for base in (0x300, 0x500, 0x600, 0x700, 0x800) for i in range(6)] + [0x403, 0x404, 0x405] + list(range(0x1000, 0x1004)))


class AbilityError(native.NativeError):
    """SDK-style failure: ``code`` is the NET_DVR_GetLastError value the SDK reports."""
    def __init__(self, code, device_status=None):
        super().__init__('Capacità non disponibile (codice %d).' % code); self.code = code; self.sdk_error = code
        # Raw header-only device status (pyEzvizApi ``capabilities_error`` analogue), if any.
        self.device_status = device_status


class UnmeasuredReply(native.NativeError):
    """Reply status or type whose SDK behaviour was not measured: fail closed."""


def _check_type(code):
    if type(code) is not int or not 0 <= code <= 0xFFFFFFFF:
        raise ValueError('Tipo di capacità non valido.')
    if code in BINARY_TYPES:
        raise UnmeasuredReply('Tipo di capacità con struttura binaria non stabilita.')
    if code not in MEASURED_TYPES:
        raise UnmeasuredReply('Tipo di capacità non misurato.')


def _check_input(data):
    if data is None:
        return b''
    if type(data) is not bytes or len(data) > MAX_INPUT:
        raise ValueError('Ingresso della capacità non valido.')
    if data:
        text = data.split(b'\0', 1)[0]
        if b'<!' in text or b'<?xml-stylesheet' in text:
            raise ValueError('DTD o entità non ammesse.')
        try:
            ET.fromstring(text)
        except ET.ParseError:
            raise ValueError('Ingresso XML non ben formato.') from None
    return data


def request_tail(code, data=None):
    """Tail of command 0x11000 exactly as the SDK sends it (type BE32 + input verbatim)."""
    _check_type(code)
    return struct.pack('!I', code) + _check_input(data)


def output(status, returned, body, out_size):
    """SDK output buffer for a reply: bytes of length ``out_size`` or AbilityError."""
    if type(out_size) is not int or not 0 <= out_size <= MAX_REPLY:
        raise ValueError('Dimensione del buffer non valida.')
    if status != 1:
        if status in STATUS_ERRORS:
            raise AbilityError(STATUS_ERRORS[status], status)
        raise UnmeasuredReply('Stato di risposta non misurato.')
    if type(body) is not bytes or len(body) > MAX_REPLY:
        raise UnmeasuredReply('Risposta oltre il limite.')
    if len(body) > out_size:
        raise AbilityError(BUFFER_TOO_SMALL)
    return body + bytes(out_size - len(body))


def xml(buffer):
    """Bounded XML tree of an ability reply (text up to the first NUL, no DTD), or None."""
    if type(buffer) is not bytes:
        return None
    start = buffer.find(b'<')
    if start < 0:
        return None
    text = buffer[start:].split(b'\0', 1)[0]
    if b'<!' in text or len(text) > MAX_REPLY:
        return None
    try:
        return ET.fromstring(text)
    except ET.ParseError:
        return None


def get_device_ability(device, code, data=None, out_size=64 * 1024):
    """One read-only 0x11000 exchange on a fresh connection; no retry after the send.

    ``device`` is an authenticated camera_native.Session. Input is validated before
    any socket is opened.
    """
    tail = request_tail(code, data)
    if type(out_size) is not int or not 0 <= out_size <= MAX_REPLY:
        raise ValueError('Dimensione del buffer non valida.')
    with device.wire() as wire:
        packet = device.command(COMMAND, tail)
        packet = packet[:4] + struct.pack('!I', FAMILY) + packet[8:]
        wire.send(packet)
        answer = header_reply.read_reply(wire, MAX_REPLY)
    if answer.size < header_reply.HEADER:
        # Measured: a size word below 16 is error 43 (151/30/34 first: their own error).
        raise AbilityError(header_reply.short_size_error(answer.status), answer.status)
    return output(answer.status, answer.returned, answer.body, out_size)
