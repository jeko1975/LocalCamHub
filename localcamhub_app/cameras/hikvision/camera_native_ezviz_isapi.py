# Copyright (C) 2026 LocalCamHub contributors
# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Private EZVIZ-oriented ISAPI GET candidates over the existing STDXML tunnel (0x117000).

Not enabled in production, not reachable from HTTP routes or workers. Extends
``camera_native_stdxml`` without modifying it: the request tail, reply header,
descriptor checks and bounded XML/JSON parsers are the ones of that module.

Why a separate allowlist. On the owner's C6N, H8c and C90 every standard XML ISAPI
path tried through the tunnel was refused with wire status 13 (SDK error 23), while
``/ISAPI/EZVIZ/IPC/System/servicesSwitch?format=json`` answered on all three
(``docs/native-physical-read-audit-2026-11-27.json``). The endpoints below are the
LAN-reachable alternatives catalogued in ``docs/integration/beyond-sdk.md``; each
carries its evidence class:

* ``verified``   - answered on the owner's cameras (servicesSwitch only);
* ``public_code`` - used by public code (pyEzvizApi rev 57be4a4f / 06d77835, Apache-2.0,
  ``hcnetsdk`` STDXML constants), read as text only, no code copied;
* ``public_capture`` - reported in a public packet capture of the EZVIZ PC client;
* ``hypothesis`` - derived from the evidence above or from the Hikvision ISAPI
  documentation (JSON variant of a refused XML path, GET of a resource the public
  code only PUTs, Hikvision channel/track conventions). Never answered on a camera yet.

Only ``probe()`` is meant for the owner's read-only check: it returns outcome classes
and element/key NAMES, never values, URLs or raw bytes. ``fetch()`` returns the raw
payload for private Python callers. Writes: only the public servicesSwitch PUT,
behind ``_allow_write=True`` checked before any other argument; switching ``hiksdk``
off is refused because it would close the very channel this module uses. No retry,
no HTTP fallback, no cloud. With a ``camera_native_session_v2.SessionV2`` the request
goes through the session's re-login-aware connection: a reply with status 151/30/34
(session refused, request not executed) makes it log in again and resend that one
request, as the SDK does; nothing else is ever resent.
"""
from contextlib import contextmanager
from dataclasses import dataclass
import json
import math
import re
import time
from localcamhub_app.cameras.hikvision import camera_native_stdxml as stdxml
from localcamhub_app.cameras.hikvision.camera_native import NativeError, NativeNetworkError, Wire

COMMAND = stdxml.METHOD_COMMANDS['GET']
VERIFIED, PUBLIC_CODE, PUBLIC_CAPTURE, HYPOTHESIS = 'verified', 'public_code', 'public_capture', 'hypothesis'
EVIDENCE = (VERIFIED, PUBLIC_CODE, PUBLIC_CAPTURE, HYPOTHESIS)
GAPS = ('control', 'c90_recording', 'c90_lens2_image', 'ptz', 'wifi_ap', 'vca', 'motion_push', 'refused_commands')
MAX_NAMES = 64
_IDENT = re.compile(r'[A-Za-z_][A-Za-z0-9_.:-]{0,63}')
_STATUS_TEXT = re.compile(r'[A-Za-z][A-Za-z0-9 _-]{0,47}')


@dataclass(frozen=True)
class Endpoint:
    name: str
    path: str
    gap: str
    evidence: str
    source: str
    lens: int = 1          # lens the path addresses (2 = only meaningful on two-lens cameras)
    note: str = ''


_EZVIZ = '/ISAPI/EZVIZ/IPC/System'
_PYEZVIZ = 'pyEzvizApi hcnetsdk STDXML constants (rev 06d77835 / 57be4a4f, Apache-2.0)'
_HIK = 'Hikvision ISAPI documentation (open.hikvision.com), never answered on these cameras'
ENDPOINTS = tuple(Endpoint(*row) for row in (
    ('services_switch', _EZVIZ + '/servicesSwitch?format=json', 'control', VERIFIED,
     'owner cameras 2026-10-24 and 2026-11-27; ' + _PYEZVIZ, 1, 'control sample: must answer for the run to mean anything'),
    ('connect_mode', _EZVIZ + '/Network/connectMode?format=json', 'wifi_ap', HYPOTHESIS,
     'GET of a resource pyEzvizApi only PUTs (exit from AP mode)', 1, 'read of the station/AP mode'),
    ('smart_capabilities', '/ISAPI/Smart/capabilities', 'vca', PUBLIC_CAPTURE,
     'EZVIZ PC client capture on a CP7, Home Assistant community thread 790816 (2024-11-05)', 1, ''),
    ('smart_capabilities_json', '/ISAPI/Smart/capabilities?format=json', 'vca', HYPOTHESIS, _HIK, 1, 'JSON variant'),
    ('system_capabilities_json', '/ISAPI/System/capabilities?format=json', 'refused_commands', HYPOTHESIS, _HIK, 1,
     'JSON variant of an XML path refused with status 13 on all three models'),
    ('event_capabilities_json', '/ISAPI/Event/capabilities?format=json', 'motion_push', HYPOTHESIS, _HIK, 1,
     'JSON variant of an XML path refused with status 13'),
    ('motion_detection_1', '/ISAPI/System/Video/inputs/channels/1/motionDetection', 'vca', HYPOTHESIS, _HIK, 1, ''),
    ('record_track_101', '/ISAPI/ContentMgmt/record/tracks/101', 'c90_recording', HYPOTHESIS, _HIK, 1,
     'Track/TrackSchedule: recording schedule, lens 1 main stream'),
    ('record_track_201', '/ISAPI/ContentMgmt/record/tracks/201', 'c90_recording', HYPOTHESIS, _HIK, 2,
     'Hikvision track id = channel * 100 + stream; lens 2'),
    ('record_tracks_json', '/ISAPI/ContentMgmt/record/tracks?format=json', 'c90_recording', HYPOTHESIS, _HIK, 1, 'JSON variant'),
    ('image_channel_1_json', '/ISAPI/Image/channels/1?format=json', 'c90_lens2_image', HYPOTHESIS, _HIK, 1,
     'JSON variant of an XML path refused with status 13; control for lens 2'),
    ('image_channel_2', '/ISAPI/Image/channels/2', 'c90_lens2_image', HYPOTHESIS, _HIK, 2, 'explicit channel selector'),
    ('image_channel_2_json', '/ISAPI/Image/channels/2?format=json', 'c90_lens2_image', HYPOTHESIS, _HIK, 2, ''),
    ('ptz_status_1', '/ISAPI/PTZCtrl/channels/1/status', 'ptz', HYPOTHESIS, _HIK, 1, 'absolute position read'),
    ('ptz_presets_1', '/ISAPI/PTZCtrl/channels/1/presets', 'ptz', HYPOTHESIS, _HIK, 1, 'preset list'),
    ('wireless_ap_list_1', '/ISAPI/System/Network/interfaces/1/wireless/accessPointList', 'wifi_ap', HYPOTHESIS, _HIK, 1,
     'site survey; whether it carries a BSSID is unknown'),
    ('wireless_ap_list_2', '/ISAPI/System/Network/interfaces/2/wireless/accessPointList', 'wifi_ap', HYPOTHESIS, _HIK, 1,
     'same, interface 2 (the wireless interface id is not known)'),
))
BY_NAME = {endpoint.name: endpoint for endpoint in ENDPOINTS}
if len(BY_NAME) != len(ENDPOINTS) or any(e.gap not in GAPS or e.evidence not in EVIDENCE for e in ENDPOINTS):
    raise RuntimeError('Inconsistent EZVIZ ISAPI endpoint table.')

# Catalogued, deliberately NOT probed (see docs/integration/beyond-sdk.md):
NOT_PROBED = {
    '/ISAPI/Event/notification/alertStream': 'long-lived multipart stream, not a single tunnel reply',
    '/ISAPI/System/Network/interfaces/<id>/wireless': 'profile carries the Wi-Fi key',
    '/ISAPI/System/deviceInfo?format=json': 'carries serial number and MAC; the native device read already exists',
    'PUT ' + _EZVIZ + '/Network/connectMode?format=json': 'write; can take the camera off the network (AP mode)',
    'PUT ' + _EZVIZ + '/netConfigAndVoiceFileUpload?format=json': 'write; provisioning, carries SSID key and BSSID',
    'POST /ISAPI/ContentMgmt/search': 'read semantics but POST: outside the GET-only gate',
}

_PATH = re.compile(r'/ISAPI/[A-Za-z0-9_/]{1,200}(?:\?format=json)?')
for _endpoint in ENDPOINTS:
    if not _PATH.fullmatch(_endpoint.path) or '//' in _endpoint.path:
        raise RuntimeError('Endpoint path outside the safe form.')


def endpoint(name):
    """Closed lookup by name; arbitrary paths are never accepted."""
    if type(name) is not str or name not in BY_NAME:
        raise NativeError('Lettura ISAPI EZVIZ non consentita.')
    return BY_NAME[name]


def request_line(name):
    return ('GET %s\r\n' % endpoint(name).path).encode('ascii')


def request_tail(name):
    """Same wire form as camera_native_stdxml.isapi_tail (8 zero bytes + one block)."""
    return b'\0' * 8 + stdxml._block(request_line(name))


def known_tails():
    """Every request tail this module can emit (used by the owner tool's socket guard)."""
    return frozenset(request_tail(e.name) for e in ENDPOINTS)


def _deadline(timeout_seconds):
    if type(timeout_seconds) not in (int, float) or not math.isfinite(timeout_seconds) or not .1 <= timeout_seconds <= 10:
        raise NativeError('Limite temporale ISAPI non valido.')
    return time.monotonic() + timeout_seconds


@contextmanager
def _connection(device, deadline, idle):
    """The session's own re-login-aware connection when it has one
    (``camera_native_session_v2.SessionV2.bounded_wire``), else a plain bounded Wire."""
    opener = getattr(type(device), 'bounded_wire', None)
    if opener is not None:
        with device.bounded_wire(idle=idle, deadline=deadline) as wire:
            yield wire
        return
    wire = Wire(device.host, min(device.deadline, deadline), device.stop, idle=idle)
    try:
        yield wire
    finally:
        wire.close()


def _exchange(device, command, tail, timeout_seconds, out_size):
    deadline = _deadline(timeout_seconds)
    with _connection(device, deadline, timeout_seconds) as wire:
        wire.send(device.command(command, tail))
        header = wire.read(16)
        size = stdxml.tunnel_header(header)
        frame = header + wire.read(size - 16)
        payload = stdxml.tunnel_payload(frame, out_size)
        wire.check()
        return payload


def fetch(device, name, *, timeout_seconds=5, out_size=stdxml.MAX_TUNNEL_BYTES):
    """One GET of a named endpoint; raw payload for private callers. Raises TunnelError
    (code 23 = wire status 13) or NativeError. Name checked before any socket."""
    tail = request_tail(name)
    return _exchange(device, COMMAND, tail, timeout_seconds, out_size)


# ------------------------------------------------------------------ classification
def _names(values):
    out = []
    for value in values:
        if type(value) is str and _IDENT.fullmatch(value) and value not in out:
            out.append(value)
        if len(out) >= MAX_NAMES:
            break
    return out


def _local(tag):
    return tag.rsplit('}', 1)[-1] if isinstance(tag, str) else ''


def _status_text(value):
    return value if type(value) is str and _STATUS_TEXT.fullmatch(value) else None


def classify_payload(payload):
    """Outcome class of a successful tunnel reply. Only names and status codes escape."""
    if not payload:
        return {'outcome': 'empty', 'size': 0}
    size = len(payload)
    if payload.lstrip()[:1] in (b'{', b'['):
        try:
            document = stdxml.parse_json(payload)
        except NativeError:
            return {'outcome': 'unparsed', 'size': size}
        if type(document) is not dict:
            return {'outcome': 'answered_json', 'size': size, 'keys': []}
        if 'statusCode' in document:
            code = document.get('statusCode')
            code = code if type(code) is int and 0 <= code <= 1000 else None
            if code != 1 or set(document) <= {'statusCode', 'statusString', 'subStatusCode', 'errorCode', 'errorMsg', 'requestURL'}:
                return {'outcome': 'isapi_status', 'size': size, 'status_code': code,
                        'sub_status': _status_text(document.get('subStatusCode'))}
        return {'outcome': 'answered_json', 'size': size, 'keys': _names(document)}
    try:
        root = stdxml.parse_xml(payload)
    except NativeError:
        return {'outcome': 'unparsed', 'size': size}
    if _local(root.tag) == 'ResponseStatus':
        values = {_local(child.tag): (child.text or '').strip() for child in root}
        code = values.get('statusCode', '')
        return {'outcome': 'isapi_status', 'size': size,
                'status_code': int(code) if code.isdigit() and len(code) <= 4 else None,
                'sub_status': _status_text(values.get('subStatusCode'))}
    return {'outcome': 'answered_xml', 'size': size, 'root': _names([_local(root.tag)])[:1],
            'children': _names(_local(child.tag) for child in root)}


def classify_error(error):
    """Outcome class of a failed GET (camera-side refusal, network or unknown frame)."""
    if isinstance(error, stdxml.TunnelError):
        return {'outcome': 'wire_refused' if error.code == 23 else 'wire_error', 'sdk_error': error.code}
    if isinstance(error, NativeNetworkError):
        return {'outcome': 'no_reply'}
    return {'outcome': 'unrecognised_reply'}


def probe(device, name, *, timeout_seconds=5):
    """Owner read-only check: one GET, outcome class + names only. Never raises for a
    camera-side refusal; programming errors and invalid names still raise."""
    item = endpoint(name)
    _deadline(timeout_seconds)
    try:
        result = classify_payload(fetch(device, name, timeout_seconds=timeout_seconds))
    except NativeError as error:
        result = classify_error(error)
    result.update(name=item.name, gap=item.gap, evidence=item.evidence)
    return result


# ------------------------------------------------------------------ strict projections
def connect_mode(payload):
    """Strict projection of the hypothesised connectMode GET: {'mode': int} only."""
    try:
        document = stdxml.parse_json(payload)
        if type(document) is not dict or set(document) - {'ConnectMode', 'statusCode', 'statusString', 'subStatusCode'}:
            raise ValueError()
        if 'statusCode' in document and document['statusCode'] != 1:
            raise ValueError()
        inner = document['ConnectMode']
        if type(inner) is not dict or set(inner) != {'mode'} or type(inner['mode']) is not int or not 0 <= inner['mode'] <= 16:
            raise ValueError()
        return {'mode': inner['mode']}
    except (NativeError, ValueError, KeyError, TypeError):
        raise NativeError('Modalita\' di connessione EZVIZ non riconosciuta.') from None


# ------------------------------------------------------------------ guarded write
SERVICES_PATH = _EZVIZ + '/servicesSwitch?format=json'
SERVICE_KEYS = ('hiksdk', 'web', 'rtsp', 'upnp')


def services_switch_body(switches, *, _allow_write=False):
    """PUT body {"servicesSwitch": {...}} in the public form (0/1 integers)."""
    if _allow_write is not True:
        raise PermissionError('Scrittura ISAPI non consentita senza autorizzazione esplicita.')
    if type(switches) is not dict or not switches or set(switches) - set(SERVICE_KEYS):
        raise NativeError('Servizi EZVIZ non validi.')
    if any(type(value) is not bool for value in switches.values()):
        raise NativeError('Servizi EZVIZ non validi.')
    if switches.get('hiksdk') is False:
        raise NativeError('Disattivare hiksdk chiuderebbe il canale nativo: rifiutato.')
    values = {key: int(switches[key]) for key in SERVICE_KEYS if key in switches}
    return json.dumps({'servicesSwitch': values}, separators=(',', ':')).encode('ascii')


def put_services_switch(device, switches, *, _allow_write=False, timeout_seconds=5):
    """One PUT, no retry; success only with an explicit ISAPI statusCode 1. Never run on
    the owner's cameras by this work."""
    body = services_switch_body(switches, _allow_write=_allow_write)
    tail = stdxml.isapi_tail('PUT', SERVICES_PATH, body, _allow_write=_allow_write)
    payload = _exchange(device, stdxml.METHOD_COMMANDS['PUT'], tail, timeout_seconds, 4096)
    status = stdxml.response_status(payload) if payload else None
    if not status or status.get('statusCode') != 1:
        raise NativeError('Modifica dei servizi EZVIZ non confermata dalla telecamera.')
    return {'acknowledged': True, 'reread_required': True}
