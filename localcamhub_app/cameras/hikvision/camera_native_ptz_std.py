# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""PTZ identifiers the SDK serves through NET_DVR_GetSTDConfig: ISAPI over port 8000.

Never selected by production. Measured black-box on the loopback bench
(tools/ptz_sdk_capture_extended.py, ``std`` rows of test_ptz_sdk_extended_fixtures.json):
GetSTDConfig with a 4-byte channel condition sends ONE ISAPI GET through the 0x117000
tunnel (the same tail form as camera_native_stdxml.isapi_tail: 8 zero bytes and a
block with the request line), with family 0x63000002 and the channel at header bytes
30:32, except PTZ_NOTIFICATION (family 0x63000000, channel only in the path).

``read_xml`` sends exactly that request and returns the ISAPI payload after the
measured tunnel descriptor (camera_native_stdxml.tunnel_payload). It does NOT convert
the XML into the SDK structure: that conversion was not measured, so the result is the
device document, not the SDK output buffer. Writes (SET_POSITION, SET_PTZABSOLUTEEX,
SET_PTZ_NOTIFICATION) are not offered: the SDK builds their XML from the structure and
that serialization is not reproduced here.
"""
import math
import struct
import time
from localcamhub_app.cameras.hikvision import camera_native as native
from localcamhub_app.cameras.hikvision import camera_native_ptz as ptz
from localcamhub_app.cameras.hikvision import camera_native_ptz_config as config
from localcamhub_app.cameras.hikvision import camera_native_stdxml as stdxml
from localcamhub_app.cameras.sd_recordings import RecordingError

GET = 0x117000
# name -> (ISAPI path with {channel}, channel at header bytes 30:32)
REQUESTS = {
    'NET_DVR_GET_PTZ_CAPABILITIES': ('/ISAPI/PTZCtrl/channels/{channel}/capabilities', True),
    'NET_DVR_GET_POSITION': ('/ISAPI/Compass/channels/{channel}/workMode', True),
    'NET_DVR_GET_PTZTRACKSTATUS': ('/ISAPI/PTZCtrl/channels/{channel}/trackStatus', True),
    'NET_DVR_GET_PTZABSOLUTEEX_CAPABILITIES': ('/ISAPI/PTZCtrl/channels/{channel}/absoluteEx/capabilities', True),
    'NET_DVR_GET_PTZABSOLUTEEX': ('/ISAPI/PTZCtrl/channels/{channel}/absoluteEx', True),
    'NET_DVR_GET_CRUISE_CAPABILITIES': ('/ISAPI/PTZCtrl/channels/{channel}/cruise/capabilities', True),
    'NET_DVR_GET_CRUISE_INFO': ('/ISAPI/PTZCtrl/channels/{channel}/cruise', True),
    'NET_DVR_GET_PTZ_NOTIFICATION': ('/ISAPI/Event/triggers/facedetection-{channel}/notifications', False),
}


def _block(data):
    return struct.pack('!2I', 12 + len(data), len(data)) + b'\1\0\0\0' + data


def tail(name, channel):
    if type(name) is not str or name not in REQUESTS:
        raise config.WireNotMeasured('Richiesta STD non misurata: nessun invio.')
    path = REQUESTS[name][0].format(channel=ptz.channel_number(channel))
    return b'\0' * 8 + _block(('GET %s\r\n' % path).encode('ascii'))


def packet(device, name, channel=1):
    found = tail(name, channel)
    return config.request(device, GET, found, channel if REQUESTS[name][1] else None)


def read_xml(device, name, channel=1, *, timeout_seconds=5, out_size=stdxml.MAX_TUNNEL_BYTES):
    """One GET; returns the ISAPI payload bytes (not the SDK structure). No retry."""
    request = packet(device, name, channel)
    if type(timeout_seconds) not in (int, float) or not math.isfinite(timeout_seconds) or not .1 <= timeout_seconds <= 10:
        raise ValueError('Limite temporale non valido.')
    wire = native.Wire(device.host, min(device.deadline, time.monotonic() + timeout_seconds), device.stop, idle=timeout_seconds)
    try:
        wire.send(request)
        header = wire.read(16)
        size = stdxml.tunnel_header(header)
        payload = stdxml.tunnel_payload(header + wire.read(size - 16), out_size)
        wire.check()
    except stdxml.TunnelError:
        raise
    except native.NativeError:
        raise RecordingError('Risposta ISAPI non riconosciuta: nessun valore letto.') from None
    finally:
        wire.close()
    return {'name': name, 'channel': channel, 'payload': payload, 'sdk_structure': None}
