# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Streaming / recording configuration calls measured against the original SDK (no SDK).

NOT used by the application. Callers own authorization and the authenticated
camera_native.Session. Every rule below was measured on 2026-12-01 with HCNetSDK V6.1.9.4
against loopback fake devices with synthetic replies (tools/rest_functions_sdk_capture.py
sections 'stream_attach_info' and 'start_video_audio', test_rest_functions_sdk_fixtures.json); no camera
answered.

NET_DVR_GET_STREAM_ATTACHINFO_CFG (5042) through NET_DVR_GetDVRConfig(user, 5042, channel,
NET_DVR_STREAM_ATTACHINFO_CFG*, 132, &returned):
* request 0x115096, family 0x63000002, the channel as BE16 in header bytes 30:32 and as the
  BE32 tail;
* reply: a status-1 frame whose body starts with a BE16 size word of at least 132 (the
  structure size; smaller or an empty body -> SDK error 6; any length beyond it accepted);
  a one-byte body is accepted when that byte is not zero (the BE16 is then >= 256); header-only
  status 13 -> 23;
* the structure written: dwSize 132 (LE32), byStreamWithVca = body byte 4 (0 when the body
  is shorter), every other byte zero; returned size 132. Nothing else of the body is used.
"""
from __future__ import annotations
import struct

from localcamhub_app.cameras.hikvision import camera_native_bulk_config as bulk

STREAM_ATTACHINFO = 5042
STREAM_ATTACHINFO_COMMAND = 0x115096
STREAM_ATTACHINFO_FAMILY = 0x63000002
STREAM_ATTACHINFO_SIZE = 132
SDK_ERROR_REPLY = 6
MAX_BODY = 1 << 20


class StreamConfigError(bulk.BulkConfigError):
    pass


def _channel(channel):
    if type(channel) is not int or not 0 <= channel <= 0xFFFFFFFF:
        raise StreamConfigError('Canale non valido.')
    return channel


def stream_attach_info_request(device, channel):
    """The 0x115096 packet the SDK sent for this channel."""
    channel = _channel(channel)
    packet = bytearray(device.command(STREAM_ATTACHINFO_COMMAND, struct.pack('!I', channel)))
    struct.pack_into('!I', packet, 4, STREAM_ATTACHINFO_FAMILY)
    struct.pack_into('!H', packet, 30, channel & 0xFFFF)
    return bytes(packet)


def stream_attach_info_view(status, body):
    """(reply status, body) -> the 132-byte NET_DVR_STREAM_ATTACHINFO_CFG the SDK wrote."""
    body = bytes(body)
    if status != 1:
        error = bulk.STATUS_ERRORS.get(status) if not body else None
        raise StreamConfigError('Lettura rifiutata (stato %d).' % status, outcome='acknowledged', sdk_error=error)
    if len(body) == 1 and body[0] == 0:
        raise bulk.NotMeasured('Corpo di un byte nullo: parola di dimensione non leggibile.')
    if not body or len(body) > MAX_BODY or (len(body) >= 2 and struct.unpack_from('!H', body)[0] < STREAM_ATTACHINFO_SIZE):
        raise StreamConfigError('Risposta non accettata dall\'SDK (errore 6).', outcome='acknowledged', sdk_error=SDK_ERROR_REPLY)
    out = bytearray(STREAM_ATTACHINFO_SIZE)
    struct.pack_into('<I', out, 0, STREAM_ATTACHINFO_SIZE)
    out[4] = body[4] if len(body) > 4 else 0
    return bytes(out)


def get_stream_attach_info(device, channel=1):
    """GET_STREAM_ATTACHINFO_CFG: one request, never retried; the 132-byte structure."""
    packet = stream_attach_info_request(device, channel)
    _family, status, _returned, body = bulk._send_once(device, packet)
    return stream_attach_info_view(status, body)


# -- NET_DVR_SET_START_VIDEOAUDIO (4411) through NET_DVR_SetDVRConfig ---------------------
# Measured (section 'start_video_audio', 2026-12-01): SetDVRConfig(user, 4411, channel,
# structure, size) sends command 0x400002, family 0x63000000, nothing in header bytes 30:32
# (the channel is not used), with a tail of size - 44 bytes: the structure DWORDs at 4, 8 and
# 12 as BE32 (cut to that length), then zeros. The structure's own dwSize is ignored; sizes
# 44..65536 measured. Below 44 the SDK crashed (16..40, stack check 0xC0000409) or answered
# 8 (4, 8) / 17 (0): refused here. Reply status 1 (with or without a body) -> TRUE; 0 -> 9,
# 2 -> 2, 13 -> 23, 23 -> 49, a closed connection -> 9, no reply -> 10. A write: _allow_write.
START_VIDEOAUDIO = 4411
START_VIDEOAUDIO_COMMAND = 0x400002
START_VIDEOAUDIO_FAMILY = 0x63000000
START_VIDEOAUDIO_MIN, START_VIDEOAUDIO_MAX = 44, 65536
START_VIDEOAUDIO_ERRORS = {0: 9, 2: 2, 13: 23, 23: 49}


def start_video_audio_tail(structure):
    """The 0x400002 tail the SDK sent for this input structure (its length is the size argument)."""
    if type(structure) not in (bytes, bytearray) or not START_VIDEOAUDIO_MIN <= len(structure) <= START_VIDEOAUDIO_MAX:
        raise bulk.NotMeasured('Dimensione non misurata (sotto 44 l\'SDK andava in crash o rifiutava).')
    words = b''.join(struct.pack('!I', struct.unpack_from('<I', structure, offset)[0]) for offset in (4, 8, 12))
    length = len(structure) - START_VIDEOAUDIO_MIN
    return (words + bytes(max(0, length - len(words))))[:length]


def start_video_audio_request(device, structure):
    packet = bytearray(device.command(START_VIDEOAUDIO_COMMAND, start_video_audio_tail(structure)))
    struct.pack_into('!I', packet, 4, START_VIDEOAUDIO_FAMILY)
    packet[30:32] = b'\0\0'
    return bytes(packet)


def start_video_audio_result(status, body):
    """True for the accepted answer, else the SDK error (StreamConfigError)."""
    if status == 1:
        return True
    if not body and status in START_VIDEOAUDIO_ERRORS:
        raise StreamConfigError('Avvio rifiutato (stato %d).' % status, outcome='acknowledged', sdk_error=START_VIDEOAUDIO_ERRORS[status])
    raise bulk.CommandUncertain('Risposta non misurata: rileggere prima di riprovare.')


def set_start_video_audio(device, structure, *, _allow_write=False):
    """SET_START_VIDEOAUDIO: one request, never retried (write-class)."""
    bulk._require(_allow_write, '_allow_write')
    packet = start_video_audio_request(device, structure)
    _family, status, _returned, body = bulk._send_once(device, packet)
    return start_video_audio_result(status, body)
