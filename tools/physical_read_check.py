# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Owner-run physical READ-ONLY check: native read functions against the original HCNetSDK.

NOT part of the package, never imported by production code and never run by the test
suite (the "no camera in tests" rule stays). One camera per run, sequential, with a
pause between requests; credentials come from the owner's camera ini and are never
printed, logged or written.

    python tools/physical_read_check.py run --ini <ip_cameras.ini> --camera <name>
        --sdk-dir <SDK folder outside the repo> --captures <folder outside the repo>
        [--lens2] [--preview] [--pause 1.0] [--only family,family]
    python tools/physical_read_check.py summarize --captures <folder> --date 2026-11-27
        --audit docs/native-physical-read-audit-<date>.json --coverage docs/coverage/physical_reads.json

Safe by construction:

* every check is a READ taken from the static ``CHECKS`` table; nothing else can run;
* native traffic: ``socket.create_connection`` is replaced in this process only; every
  packet sent on port 8000 must start with a header whose command word is in
  ``NATIVE_ALLOWED``, otherwise the send is refused before any byte leaves;
* SDK traffic: the original SDK logs in to a relay on 127.0.0.1 that forwards to the
  camera only the command words in ``SDK_FORWARD``; every other packet is held and
  answered locally with a synthetic ACK (it never reaches the camera);
* both allowlists are checked at import against the known SET/control words of the
  repository tables (``DENIED``): an overlap aborts the tool;
* no retry: a failed or timed-out read is recorded as "unverified" and the tool moves
  on; a mismatch gets exactly one extra SDK read to tell volatile bytes apart.

Output (results JSON under --captures): only outcome classes, sizes, equality flags,
offset ranges and counts. Raw reply bytes are written only for mismatching, non-secret
checks and only under --captures.
"""
import argparse
import configparser
from contextlib import contextmanager
import ctypes as C
from dataclasses import dataclass, field
from datetime import datetime, timedelta
import hashlib
import json
import os
from pathlib import Path
import re
import socket
import struct
import sys
import threading
import time

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from localcamhub_app.cameras.hikvision import camera_native as native  # noqa: E402
from localcamhub_app.cameras.hikvision import camera_native_ability_types as ability  # noqa: E402
from localcamhub_app.cameras.hikvision import camera_native_alarm as alarm  # noqa: E402
from localcamhub_app.cameras.hikvision import camera_native_alarm_config as alarm_cfg  # noqa: E402
from localcamhub_app.cameras.hikvision import camera_native_audio_config as audio_cfg  # noqa: E402
from localcamhub_app.cameras.hikvision import camera_native_bulk_config as bulk  # noqa: E402
from localcamhub_app.cameras.hikvision import camera_native_config as cfg  # noqa: E402
from localcamhub_app.cameras.hikvision import camera_native_diagnostics as diagnostics  # noqa: E402
from localcamhub_app.cameras.hikvision import camera_native_fn_device as fn_device  # noqa: E402
from localcamhub_app.cameras.hikvision import camera_native_fn_getset as getset  # noqa: E402
from localcamhub_app.cameras.hikvision import camera_native_fn_logs as fn_logs  # noqa: E402
from localcamhub_app.cameras.hikvision import camera_native_fn_std as fn_std  # noqa: E402
from localcamhub_app.cameras.hikvision import camera_native_playback_config as playback_cfg  # noqa: E402
from localcamhub_app.cameras.hikvision import camera_native_ptz_measured as ptz_measured  # noqa: E402
from localcamhub_app.cameras.hikvision import camera_native_maintenance as maintenance  # noqa: E402
from localcamhub_app.cameras.hikvision import camera_native_maintenance_config as mcfg  # noqa: E402
from localcamhub_app.cameras.hikvision import camera_native_maintenance_layouts as mlayouts  # noqa: E402
from localcamhub_app.cameras.hikvision import camera_native_playback as pwire  # noqa: E402
from localcamhub_app.cameras.hikvision import camera_native_playback_session as playback  # noqa: E402
from localcamhub_app.cameras.hikvision import camera_native_preview as preview  # noqa: E402
from localcamhub_app.cameras.hikvision import camera_native_ptz as ptz  # noqa: E402
from localcamhub_app.cameras.hikvision import camera_native_ptz_api as ptz_api  # noqa: E402
from localcamhub_app.cameras.hikvision import camera_native_ptz_config as ptz_config  # noqa: E402
from localcamhub_app.cameras.hikvision import camera_native_ptz_struct as ptz_layouts  # noqa: E402
from localcamhub_app.cameras.hikvision import camera_native_runtime as runtime_module  # noqa: E402
from localcamhub_app.cameras.hikvision import camera_native_session_api as session_api  # noqa: E402
from localcamhub_app.cameras.hikvision import camera_native_stdxml as stdxml  # noqa: E402
from localcamhub_app.cameras.hikvision import camera_native_voicetalk as voicetalk  # noqa: E402
from localcamhub_app.cameras.hikvision import camera_native_wifi as wifi  # noqa: E402

I32, U32, U16, U8, P = C.c_int32, C.c_uint32, C.c_uint16, C.c_uint8, C.c_void_p
LOGIN, LOGOUT, ALIVE = 0x10000, 0x10100, 0x10200
ACK_SYNTHETIC = struct.pack('!4I', 16, 1, 1, 0)
_CREATE_CONNECTION = socket.create_connection  # the relay's upstream uses the original
# SDK output buffer. NET_DVR_PICCFG_V40 alone is 77,140 bytes and the SDK writes the whole
# structure regardless of the size argument: with 64 KB the process died inside the DLL
# (reproduced on the loopback bench 2026-11-27), so the buffer must exceed every structure.
BUFFER = 256 * 1024
REPLY_CAP = 4 * 1024 ** 2
NETWORK_SDK_ERRORS = {7, 8, 9, 10, 11, 14, 72, 73}

# Model family labels (the only device identity written to the repository).
FAMILIES = (('C6N', 'C6N'), ('H8C', 'H8c'), ('C90', 'C90'))


def family_of(model):
    model = (model or '').upper()
    return next((label for key, label in FAMILIES if key in model), 'other')


# ------------------------------------------------------------------ read tables (static)
# Config engine GETs (camera_native_config): SDK identifiers compared on the loopback bench,
# plus the per-group GETs it reuses. Only GET entries of the table are accepted.
# 1040 (GET_COMPRESSCFG_V30, wire 0x110040) and 3257 (GET_DEVSERVER_CFG, wire 0x113043) left the
# table on 2026-11-28: the same wire words are SET words of the bulk table
# (SET_MULTI_STREAM_COMPRESSIONCFG, SET_SECURITY_CFG), so the word allowlist cannot keep them
# apart. Their 2026-11-27 outcomes stay in docs/coverage/physical_reads.json.
CONFIG_GETS = (104, 130, 200, 238, 412, 1002, 1004, 1030, 1067, 1076, 1080, 1086, 1286, 1304, 1613,
               1740, 2070, 2119, 2198, 2200, 2206, 2712, 3015, 3110, 3114, 3136, 3201, 3203, 3237,
               3291, 3354, 3414, 4155, 5007, 5053, 6111, 6114, 6116, 6120, 6130, 6136, 6150, 6170, 6179,
               6316, 6331, 6345, 6357, 9053, 9061, 9088, 9212, 16024)
MAINTENANCE_GETS = tuple(sorted(mlayouts.GETS))
PTZ_CONFIG_GETS = ('NET_DVR_GET_PTZPOS', 'NET_DVR_GET_PTZSCOPE', 'NET_DVR_GET_CRUISE', 'NET_DVR_GET_PTZ_PARKACTION_CFG')
ABILITY_TYPES = ((0x001, None), (0x002, None), (0x003, None), (0x00F, None), (0x012, None), (0x013, None),
                 (0x008, 'AudioVideoCompressInfo'), (0x009, 'CAMERAPARA'), (0x00E, 'VideoPicAbility'))
STDXML_PATHS = ('/ISAPI/System/deviceInfo', '/ISAPI/System/capabilities', '/ISAPI/System/time',
                '/ISAPI/System/Video/inputs/channels', '/ISAPI/Streaming/channels/101', '/ISAPI/Image/channels/1',
                '/ISAPI/Event/capabilities', '/ISAPI/ContentMgmt/Storage', '/ISAPI/PTZCtrl/channels/1/capabilities',
                '/ISAPI/EZVIZ/IPC/System/servicesSwitch?format=json')
SECRET_STDXML = ('/ISAPI/System/deviceInfo',)

WORK_STATE, JPEG, SEARCH, COMPRESSION = diagnostics.WORK_STATE_GET, preview.JPEG_COMMAND, pwire.SEARCH, voicetalk.GET_COMPRESSION
PTZ_READS = (ptz_api.GET_PTZ_CRUISE, ptz_api.GET_PTZ_PROTOCOL, ptz_api.GET_PTZ_PROTOCOL_EX, ptz_api.GET_PTZ_POSITION)
PREVIEW_OPEN, PREVIEW_HEARTBEAT = 0x30000, 0x30006

# 2026-11-28: priority-1 reads compared with the SDK on the bench but not yet on a camera.
# Only GET entries of the module tables are accepted (checked at import). Left out on
# purpose: reads whose payload IS a secret (user/password tables, security questions,
# certificates, stream-encryption keys, device encryption info, EZVIZ verification code),
# the one GET whose request text is a PUT (SEARCH_LOG_CAPABILITIES), long-connection
# lists (camera_native_bulk_remote) and searches whose native result has no SDK-structure
# view yet (event, picture, label, legacy and V50 file searches, record time span).
# camera_native_bulk_config, GetDVRConfig ('dvr') and GetDeviceConfig ('device') paths.
# GET_PICTURE_INFO (1783) is not here: its wire word 0x111a12 is also SET_CAMERACHAN_SERIALCFG.
BULK_GETS = (106, 108, 114, 116, 126, 132, 187, 199, 204, 226, 228, 274, 1008, 1010, 1015, 1058, 1090, 1114, 1161,
             1163, 1183, 1185, 1195, 1224, 1226, 1280, 1282, 1290, 1652, 1758, 1785, 1799, 1800, 2074, 2707,
             2711, 3108, 3234, 3249, 3251, 3285, 3303, 3305, 3309, 3383, 3394, 3423, 4153, 5005, 5027, 5074, 5098,
             6009, 6026, 6105, 6118, 6127, 6162, 6164, 6177, 6196, 6240, 6301, 6303, 6319, 6501, 9086, 9099, 9214,
             11001, 11003, 11011, 12004, 12007, 16004, 16035, 16044, 20200, 20202)
# camera_native_bulk_config.read_xml: GetSTDConfig, byDataType 1 (XML), ISAPI GET only.
BULK_STD_GETS = (2219, 2220, 2230, 2234, 3146, 3148, 3295, 3297, 3501, 3577, 3587, 3641, 3643, 3644, 3654, 3664,
                 3669, 3674, 3712, 3727, 3728, 3741, 3743, 3751, 3782, 3783, 3800, 3914, 3917, 3918, 4183, 4185,
                 4186, 5220, 5225, 5241, 5243, 6396, 6398, 6399, 6424, 6425, 6427, 6429, 6430, 6432, 6435, 6503,
                 6505, 6507, 6508, 6510, 6511, 6513, 6601, 6603, 6604, 6607, 6701, 6720, 6721, 6730, 6743, 9160,
                 9168, 9304, 9309)
STD_ZERO_OUT = (5241, 5243)  # dwOutSize the bench measured as accepted (0); the others 64 KiB
AUDIO_CONFIG_GETS = (1322, 3385, 6326, 6351, 6353, 6355, 6359, 6369, 9118)
ALARM_CONFIG_GROUPS = ('alarm_in_v30', 'alarm_out_v30', 'exception_v30')
PTZ_MEASURED_GETS = ('NET_DVR_GET_AUDIO_LIMIT_ALARM_CFG', 'NET_DVR_GET_DECODERCFG', 'NET_DVR_GET_DECODERCFG_V30',
                     'NET_DVR_GET_DECODERCFG_V40', 'NET_DVR_GET_LIMITCFG', 'NET_DVR_GET_POWEROFFMEMCFG',
                     'NET_DVR_GET_PRESETCFG', 'NET_DVR_GET_PRESET_NUM', 'NET_DVR_GET_PTZCRUISECFG',
                     'NET_DVR_GET_PTZCRUISE_NUM', 'NET_DVR_GET_PTZLOCKCFG', 'NET_DVR_GET_PTZOSDCFG',
                     'NET_DVR_GET_PTZ_CTRL_INFO', 'NET_DVR_GET_PTZ_POINT', 'NET_DVR_GET_PTZ_STATUS')
GETSET_GETS = (3801, 9101)
PLAYBACK_CONFIG_GETS = (6312,)
STD_FUNCTION_GET, STD_FUNCTION_ABILITY = 3577, 3712  # fn_std rows: Network capabilities, Streaming channel capabilities
LOG_APIS = (('NET_DVR_FindDVRLog_V30', fn_logs.V30), ('NET_DVR_FindDVRLog', fn_logs.OLD), ('NET_DVR_FindDVRLog_V50', fn_logs.V50))
EXCLUDED_SECRET_GETS = frozenset(('NET_DVR_GET_USERCFG', 'NET_DVR_GET_USERCFG_EX', 'NET_DVR_GET_USERCFG_V30',
                                  'NET_DVR_GET_PASSWORD_MANAGE_CFG', 'NET_DVR_GET_SECURITY_QUESTION_CFG', 'NET_DVR_GET_CERT',
                                  'NET_DVR_GET_STREAMENCRYPTION', 'NET_DVR_GET_ENCRYPT_DEVICE_INFO', 'NET_DVR_GET_EZVIZ_ACCESS_CFG'))


def _table_names():
    """Names behind the static tables; every one must be a GET and none an excluded secret read."""
    names = [bulk.GETS[n]['name'] for n in BULK_GETS] + [bulk.STDS[n]['name'] for n in BULK_STD_GETS]
    names += [audio_cfg.AUDIO_NAME_SPEC['name'] if n == audio_cfg.AUDIO_NAME_GET else audio_cfg.GETS[n]['name'] for n in AUDIO_CONFIG_GETS]
    names += list(PTZ_MEASURED_GETS) + [getset.GETS[n]['name'] for n in GETSET_GETS] + [playback_cfg.GETS[n]['name'] for n in PLAYBACK_CONFIG_GETS]
    if any('_GET_' not in name for name in names) or EXCLUDED_SECRET_GETS & set(names):
        raise SystemExit('Read table holds a non-GET or an excluded secret read: refusing to run.')
    if any(bulk.STDS[n]['direction'] != 'GET' or not bulk.STDS[n]['template'].startswith('GET /ISAPI/') for n in BULK_STD_GETS):
        raise SystemExit('STD read table holds a request that is not an ISAPI GET: refusing to run.')
    if any(fn_std.STD[n][0] != 'GET' for n in (STD_FUNCTION_GET, STD_FUNCTION_ABILITY)):
        raise SystemExit('fn_std read row is not a GET: refusing to run.')
    return names


TABLE_NAMES = _table_names()


def _read_words():
    words = {cfg.lookup(n, 'GET').wire for n in CONFIG_GETS}
    words |= {mlayouts.GETS[n]['wire'] for n in MAINTENANCE_GETS}
    words |= {ptz_config.PROFILES[n].number for n in PTZ_CONFIG_GETS}
    words |= {diagnostics.DEVICE_GET, WORK_STATE, wifi.READS['status'][0], wifi.READS['profile'][0]}
    words |= set(PTZ_READS) | {ability.COMMAND, stdxml.METHOD_COMMANDS['GET'], JPEG, SEARCH, COMPRESSION,
                               cfg.lookup(1100, 'GET').wire, cfg.lookup(307, 'GET').wire, cfg.lookup(310, 'GET').wire}
    words |= {bulk.GETS[n]['wire'] for n in BULK_GETS} | {bulk.STDS[n]['wire'] for n in BULK_STD_GETS}
    words |= {audio_cfg.AUDIO_NAME_SPEC['wire'] if n == audio_cfg.AUDIO_NAME_GET else audio_cfg.GETS[n]['wire'] for n in AUDIO_CONFIG_GETS}
    words |= {alarm_cfg.GROUPS[g]['wire_get'] for g in ALARM_CONFIG_GROUPS}
    words |= {ptz_measured.GETS[n]['request']['command'] for n in PTZ_MEASURED_GETS}
    words |= {getset.GETS[n]['wire'] for n in GETSET_GETS} | {playback_cfg.GETS[n]['wire'] for n in PLAYBACK_CONFIG_GETS}
    words |= {fn_device.WORK_STATE_GET, fn_device.UPNP_NAT_GET, fn_device.RTSP_GET, fn_device.DEVICE_STATUS_GET,
              fn_device.VIDEO_EFFECT_GET, alarm.ALARM_OUT_GET, alarm.ALARM_OUT_GET_V30, fn_std.GET_COMMAND,
              fn_logs.SEARCH_OLD, fn_logs.SEARCH_V30}
    return words


def _denied_words():
    words = {entry.wire for (kind, _), entry in cfg.COMMANDS.items() if kind == 'SET'}
    words |= {spec['wire'] for spec in mlayouts.SETS.values()}
    words |= {found.number for name, found in ptz_config.PROFILES.items() if '_SET_' in name}
    words |= {0x30200, 0x30203, 0x30290, 0x30291, 0x30601, 0x30201, 0x113003, 0x113004, 0x100090,  # PTZ actuation
              0x30700, 0x30800, 0x30900, 0x30A00, 0x30C00, 0x30D00, 0x30D01,  # maintenance controls
              preview.KEYFRAME_MAIN, preview.KEYFRAME_SUB, 0x30001,  # key frame, UDP preview
              voicetalk.START_V30, voicetalk.START_LEGACY,  # talk
              0x30101, 0x30102, 0x30103, 0x30105, 0x30107, 0x30108, 0x30109, 0x30112, 0x30113, 0x30120, 0x30122,
              0x116108,  # playback/download/lock/index
              stdxml.METHOD_COMMANDS['PUT'], stdxml.METHOD_COMMANDS['POST'], stdxml.METHOD_COMMANDS['DELETE'],
              0x117100}  # activation
    # SET/control words of the tables added on 2026-11-28.
    words |= {spec['wire'] for spec in bulk.SETS.values()} | {spec['wire'] for spec in getset.SETS.values()}
    words |= {spec['wire'] for spec in audio_cfg.SETS.values()} | {audio_cfg.AUDIOCHAN_SPEC['wire']}
    words |= {spec['wire'] for spec in playback_cfg.SETS.values()}
    words |= {spec['request']['command'] for spec in ptz_measured.SETS.values()}
    words |= {cfg.lookup(g['set'], 'SET').wire for g in alarm_cfg.GROUPS.values() if (('SET', g['set']) in cfg.COMMANDS)}
    words |= {fn_device.RTSP_SET, fn_device.VIDEO_EFFECT_SET, fn_device.CUSTOM_CONFIG, fn_device.MANUAL_RECORD_START,
              fn_device.MANUAL_RECORD_STOP, fn_device.EMAIL_TEST, fn_device.FLOW_TEST,
              fn_device.SADP_UPDATE, fn_device.ACTIVATE, fn_device.FORMAT_DISK, alarm.ALARM_OUT_SET, alarm.ARM_COMMAND,
              fn_std.SET_COMMAND, fn_logs.SEARCH_SMART}
    return words


READ_WORDS = frozenset(_read_words())
DENIED = frozenset(_denied_words())
SDK_FORWARD = frozenset(READ_WORDS | {LOGIN, LOGOUT, ALIVE})
NATIVE_ALLOWED = frozenset(SDK_FORWARD | {PREVIEW_OPEN, PREVIEW_HEARTBEAT})
if (SDK_FORWARD | NATIVE_ALLOWED) & DENIED:
    raise SystemExit('Read allowlist overlaps a known write/control word: refusing to run.')


class GuardRefused(native.NativeError):
    """A packet outside the read allowlist was refused before sending."""


# ------------------------------------------------------------------ native socket guard
def _packets(data):
    """Split outgoing bytes into whole packets; None when the bytes are not whole packets."""
    out, offset = [], 0
    while offset < len(data):
        if len(data) - offset < 16:
            return None
        size = struct.unpack_from('!I', data, offset)[0]
        if size < 16 or offset + size > len(data):
            return None
        out.append(bytes(data[offset:offset + size])); offset += size
    return out


class _GuardedSocket:
    def __init__(self, real, log):
        self._real, self._log = real, log

    def sendall(self, data, *args):
        packets = _packets(bytes(data))
        if not packets:
            raise GuardRefused('Packet shape refused by the read-only guard.')
        for packet in packets:
            command = struct.unpack_from('!I', packet, 12)[0]
            if command not in NATIVE_ALLOWED:
                self._log['refused'].append(command)
                raise GuardRefused('Command 0x%x refused by the read-only guard.' % command)
            if command == stdxml.METHOD_COMMANDS['GET'] and b'GET /ISAPI/' not in packet[32:]:
                raise GuardRefused('ISAPI request refused by the read-only guard.')
        for packet in packets:
            self._log['requests'].append((struct.unpack_from('!I', packet, 12)[0], packet, len(self._log['reply'])))
        return self._real.sendall(data, *args)

    def send(self, data, *args):
        self.sendall(data)
        return len(data)

    def recv(self, count, *args):
        chunk = self._real.recv(count, *args)
        if len(self._log['reply']) < REPLY_CAP:
            self._log['reply'] += chunk[:REPLY_CAP - len(self._log['reply'])]
        return chunk

    def __getattr__(self, name):
        return getattr(self._real, name)


class NativeGuard:
    def __init__(self):
        self.connections = []; self.lock = threading.Lock()

    def __enter__(self):
        def connect(address, *args, **kwargs):
            if address[1] != 8000:
                raise GuardRefused('Only port 8000 is allowed by the read-only guard.')
            real = _CREATE_CONNECTION(address, *args, **kwargs)
            log = {'requests': [], 'reply': bytearray(), 'refused': []}
            with self.lock:
                self.connections.append(log)
            return _GuardedSocket(real, log)
        socket.create_connection = connect
        return self

    def __exit__(self, *exc):
        socket.create_connection = _CREATE_CONNECTION

    def mark(self):
        with self.lock:
            return len(self.connections)

    def since(self, mark):
        with self.lock:
            return self.connections[mark:]


# ------------------------------------------------------------------ SDK relay
class SdkRelay:
    """127.0.0.1 relay for the original SDK: only SDK_FORWARD words reach the camera."""

    def __init__(self, host):
        self.host = host; self.lock = threading.Lock(); self.connections = []
        self.listener = socket.socket(); self.listener.bind(('127.0.0.1', 0)); self.listener.listen(16)
        self.port = self.listener.getsockname()[1]
        threading.Thread(target=self._accept, daemon=True).start()

    def close(self):
        try:
            self.listener.close()
        except OSError:
            pass

    def mark(self):
        with self.lock:
            return len(self.connections)

    def since(self, mark):
        with self.lock:
            return self.connections[mark:]

    def _accept(self):
        while True:
            try:
                client, address = self.listener.accept()
            except OSError:
                return
            if address[0] != '127.0.0.1':
                client.close(); continue
            log = {'requests': [], 'reply': bytearray(), 'held': []}
            with self.lock:
                self.connections.append(log)
            threading.Thread(target=self._serve, args=(client, log), daemon=True).start()

    @staticmethod
    def _exact(sock, count):
        data = bytearray()
        while len(data) < count:
            chunk = sock.recv(count - len(data))
            if not chunk:
                return None
            data.extend(chunk)
        return bytes(data)

    def _serve(self, client, log):
        upstream = None

        def pump():
            try:
                while True:
                    chunk = upstream.recv(65536)
                    if not chunk:
                        break
                    if len(log['reply']) < REPLY_CAP:
                        log['reply'] += chunk[:REPLY_CAP - len(log['reply'])]
                    client.sendall(chunk)
            except OSError:
                pass
            try:
                client.shutdown(socket.SHUT_WR)
            except OSError:
                pass

        try:
            while True:
                head = self._exact(client, 16)
                if head is None:
                    break
                size, _, _, command = struct.unpack('!4I', head)
                if not 16 <= size <= 4 * 1024 ** 2:
                    break
                packet = head + (self._exact(client, size - 16) or b'')
                if command in SDK_FORWARD and not (command == stdxml.METHOD_COMMANDS['GET'] and b'GET /ISAPI/' not in packet[32:]):
                    if upstream is None:
                        upstream = _CREATE_CONNECTION((self.host, 8000), timeout=10)
                        upstream.settimeout(None)
                        threading.Thread(target=pump, daemon=True).start()
                    log['requests'].append((command, packet, len(log['reply'])))
                    upstream.sendall(packet)
                else:
                    log['held'].append(command)
                    client.sendall(ACK_SYNTHETIC)
        except OSError:
            pass
        finally:
            for sock in (upstream, client):
                if sock is not None:
                    try:
                        sock.close()
                    except OSError:
                        pass


def exchange_of(logs, command):
    """(request packet, reply bytes) of the first request with ``command`` in the logs."""
    for log in logs:
        requests = log['requests']
        for index, (word, packet, start) in enumerate(requests):
            if word == command:
                end = requests[index + 1][2] if index + 1 < len(requests) else len(log['reply'])
                return packet, bytes(log['reply'][start:end])
    return None, None


def first_frame(reply):
    """(status, size word, body) of the first reply frame, or None."""
    if reply is None or len(reply) < 16:
        return None
    size, _, status, returned = struct.unpack_from('!4I', reply)
    if size in (0, 16):
        return {'status': status, 'size_word': size, 'fourth': returned, 'body': b''}
    if size < 16 or size > len(reply):
        return {'status': status, 'size_word': size, 'fourth': returned, 'body': None}
    return {'status': status, 'size_word': size, 'fourth': returned, 'body': reply[16:size]}


def request_equal(sdk_packet, native_packet):
    """Size, family, command, bytes 30:32 and tail (auth word and bytes 16:30 excluded)."""
    if sdk_packet is None or native_packet is None:
        return None
    return {'size': len(sdk_packet) == len(native_packet), 'family': sdk_packet[4:8] == native_packet[4:8],
            'command': sdk_packet[12:16] == native_packet[12:16], 'channel_30_32': sdk_packet[30:32] == native_packet[30:32],
            'tail': sdk_packet[32:] == native_packet[32:]}


def ranges(offsets, limit=24):
    out = []
    for offset in offsets:
        if out and out[-1][1] == offset - 1:
            out[-1][1] = offset
        else:
            out.append([offset, offset])
    text = ['%d' % a if a == b else '%d-%d' % (a, b) for a, b in out]
    return text[:limit] + (['...+%d' % (len(text) - limit)] if len(text) > limit else [])


def compare_bytes(native_bytes, first, second=None):
    """Equality of two byte views; ``second`` (another SDK read) marks volatile offsets."""
    if native_bytes is None or first is None:
        return {'equal': None}
    if len(native_bytes) != len(first):
        return {'equal': False, 'length_native': len(native_bytes), 'length_sdk': len(first)}
    volatile = set()
    if second is not None and len(second) == len(first):
        volatile = {i for i in range(len(first)) if first[i] != second[i]}
    diff = [i for i in range(len(first)) if native_bytes[i] != first[i] and i not in volatile]
    result = {'equal': not diff, 'size': len(first), 'volatile_offsets': len(volatile)}
    if diff:
        result['diff_offsets'] = ranges(diff); result['diff_count'] = len(diff)
    return result


# ------------------------------------------------------------------ SDK side
def sdk_library(sdk_dir):
    os.environ['LOCALCAMHUB_SDK_DIR'] = str(Path(sdk_dir).resolve())
    if ROOT in Path(sdk_dir).resolve().parents or Path(sdk_dir).resolve() == ROOT:
        raise SystemExit('SDK inside the repository: refused.')
    from localcamhub_app.cameras import sd_recordings_sdk as reference
    reference.SDK_DIRECTORY = Path(sdk_dir).resolve()
    lib = reference.library()
    signatures = {
        'NET_DVR_Login_V30': ([C.c_char_p, U16, C.c_char_p, C.c_char_p, P], I32),
        'NET_DVR_Login': ([C.c_char_p, U16, C.c_char_p, C.c_char_p, P], I32),
        'NET_DVR_TestDVRAlive': ([I32], I32),
        'NET_DVR_GetDeviceAbility': ([I32, U32, C.c_char_p, U32, P, U32], I32),
        'NET_DVR_STDXMLConfig': ([I32, P, P], I32), 'NET_DVR_STDXMLConfig_Conv': ([I32, P, P], I32),
        'NET_DVR_GetPTZCruise': ([I32, I32, I32, P], I32), 'NET_DVR_GetPTZProtocol': ([I32, P], I32),
        'NET_DVR_GetPTZProtocol_Ex': ([I32, I32, P], I32), 'NET_DVR_GetPtzPosition': ([I32, I32, I32, P], I32),
        'NET_DVR_GetDVRWorkState_V30': ([I32, P], I32),
        'NET_DVR_CaptureJPEGPicture_NEW': ([I32, I32, P, P, U32, C.POINTER(U32)], I32),
        'NET_DVR_FindFile_V40': ([I32, P], I32), 'NET_DVR_FindNextFile_V40': ([I32, P], I32),
        'NET_DVR_GetCurrentAudioCompress': ([I32, P], I32), 'NET_DVR_GetCurrentAudioCompress_V50': ([I32, P, P], I32),
        'NET_DVR_GetDeviceConfig': ([I32, U32, U32, P, U32, P, P, U32], I32),
        'NET_DVR_GetSTDConfig': ([I32, U32, P], I32), 'NET_DVR_GetSTDAbility': ([I32, U32, P], I32),
        'NET_DVR_GetDVRWorkState': ([I32, P], I32), 'NET_DVR_GetUpnpNatState': ([I32, P], I32),
        'NET_DVR_GetRtspConfig': ([I32, U32, P, U32], I32),
        'NET_DVR_GetDeviceStatus': ([I32, U32, U32, P, U32, P, P, U32], I32),
        'NET_DVR_GetVideoEffect': ([I32, I32] + [C.POINTER(U32)] * 4, I32),
        'NET_DVR_GetAlarmOut': ([I32, P], I32), 'NET_DVR_GetAlarmOut_V30': ([I32, P], I32),
        'NET_DVR_FindDVRLog_V30': ([I32, I32, U32, U32, P, P, I32], I32), 'NET_DVR_FindDVRLog': ([I32, I32, U32, U32, P, P], I32),
        'NET_DVR_FindDVRLog_V50': ([I32, P], I32), 'NET_DVR_FindNextLog_V30': ([I32, P], I32),
        'NET_DVR_FindNextLog': ([I32, P], I32), 'NET_DVR_FindNextLog_V50': ([I32, P], I32),
        'NET_DVR_FindLogClose_V30': ([I32], I32), 'NET_DVR_FindLogClose': ([I32], I32),
        'NET_DVR_Logout_V30': ([I32], I32),
    }
    for name, (args, result) in signatures.items():
        function = getattr(lib, name); function.argtypes = args; function.restype = result
    return lib, reference


class XmlInput(C.Structure):
    _fields_ = [('size', U32), ('url', P), ('url_len', U32), ('body', P), ('body_len', U32), ('timeout', U32),
                ('encrypt', C.c_ubyte), ('reserved', C.c_ubyte * 31)]


class XmlOutput(C.Structure):
    _fields_ = [('size', U32), ('out', P), ('out_size', U32), ('returned', U32), ('status', P), ('status_size', U32),
                ('reserved', C.c_ubyte * 32)]


class Time(C.Structure):
    _fields_ = [(n, U32) for n in ('year', 'month', 'day', 'hour', 'minute', 'second')]


class FileCondV40(C.Structure):
    _fields_ = [('channel', I32), ('type', U32), ('locked', U32), ('use_card', U32), ('card', U8 * 32), ('start', Time),
                ('end', Time), ('draw', U8), ('find_type', U8), ('quick', U8), ('special', U8), ('volume', U32),
                ('guid', U8 * 16), ('union', U8 * 8), ('stream', U8), ('audio', U8), ('res', U8 * 256)]


class FindDataV40(C.Structure):
    _fields_ = [('name', C.c_char * 100), ('start', Time), ('end', Time), ('size', U32), ('card', U8 * 32),
                ('locked', U8), ('type', U8), ('quick', U8), ('res', U8), ('index', U32), ('stream', U8), ('res1', U8 * 255)]


class JpegPara(C.Structure):
    _fields_ = [('size', U16), ('quality', U16)]


STD_XML = 256 * 1024  # lpXmlBuffer / ability output: larger than bulk.MAX_XML


class StdConfig(C.Structure):
    """NET_DVR_STD_CONFIG, public layout."""
    _fields_ = [('cond', P), ('cond_size', U32), ('in_', P), ('in_size', U32), ('out', P), ('out_size', U32),
                ('status', P), ('status_size', U32), ('xml', P), ('xml_size', U32), ('data_type', U8), ('reserved', U8 * 23)]


class StdAbility(C.Structure):
    """NET_DVR_STD_ABILITY, public layout."""
    _fields_ = [('cond', P), ('cond_size', U32), ('out', P), ('out_size', U32), ('status', P), ('status_size', U32),
                ('ret_size', U32), ('reserved', U8 * 32)]


def _t(value):
    return Time(value.year, value.month, value.day, value.hour, value.minute, value.second)


def _time_of(t):
    return (t.year, t.month, t.day, t.hour, t.minute, t.second)


class SdkSide:
    def __init__(self, lib, reference, relay, row):
        self.lib, self.reference, self.relay, self.row = lib, reference, relay, row
        self.uid = -1; self.info = None; self.first = 1; self.count = 1

    def error(self):
        return int(self.lib.NET_DVR_GetLastError())

    def login(self):
        login = self.reference.Login(); login.address = b'127.0.0.1'; login.port = self.relay.port
        login.username = self.row['username'].encode('utf-8'); login.password = self.row['password'].encode('utf-8')
        info = C.create_string_buffer(1024)
        self.uid = self.lib.NET_DVR_Login_V40(C.byref(login), info)
        if self.uid < 0:
            return {'ok': False, 'error': self.error()}
        self.info = info.raw; self.first = info.raw[53] or 1; self.count = max(1, info.raw[52])
        return {'ok': True}

    def logout(self):
        if self.uid >= 0:
            ok = bool(self.lib.NET_DVR_Logout(self.uid)); self.uid = -1
            return ok
        return None

    def login_variant(self, name, size):
        out = C.create_string_buffer(size)
        function = getattr(self.lib, name)
        uid = function(b'127.0.0.1', self.relay.port, self.row['username'].encode('utf-8'), self.row['password'].encode('utf-8'), out)
        if uid < 0:
            return {'ok': False, 'error': self.error()}
        self.lib.NET_DVR_Logout(uid)
        return {'ok': True, 'abi': out.raw}

    def get_config(self, sdk_command, channel, size=BUFFER, abi_size=None):
        """GetDVRConfig. ``abi_size``: structure size measured on the bench, used when the
        SDK does not write lpBytesReturned (some V40/V50 forms, measured)."""
        out = C.create_string_buffer(max(size, BUFFER)); returned = U32()
        ok = bool(self.lib.NET_DVR_GetDVRConfig(self.uid, sdk_command, channel, out, size, C.byref(returned)))
        if not ok:
            return {'ok': False, 'error': self.error()}
        if 0 < returned.value <= size:
            return {'ok': True, 'abi': out.raw[:returned.value], 'returned': returned.value}
        return {'ok': True, 'abi': out.raw[:abi_size] if abi_size else out.raw[:size], 'returned': returned.value,
                'returned_unset': True}

    def device_config(self, sdk_command, cond, out_size):
        """GetDeviceConfig with dwCount 1; ``cond`` None = no condition, b'' = empty condition."""
        cbuf = None if cond is None else C.create_string_buffer(cond + bytes(64), len(cond) + 64)
        status = C.create_string_buffer(b'\xee' * 64, 64); out = C.create_string_buffer(max(out_size, BUFFER))
        ok = bool(self.lib.NET_DVR_GetDeviceConfig(self.uid, sdk_command, 1, cbuf, len(cond or b''), status, out, out_size))
        if not ok:
            return {'ok': False, 'error': self.error()}
        return {'ok': True, 'abi': out.raw[:out_size], 'item_status': struct.unpack_from('<I', status.raw)[0]}

    def std_config(self, sdk_command, cond, out_size):
        """GetSTDConfig with byDataType 1 (XML): the XML text up to its terminator."""
        cbuf = C.create_string_buffer(cond, max(len(cond), 4)) if cond else None
        data = C.create_string_buffer(65536); status = C.create_string_buffer(4096); xml = C.create_string_buffer(STD_XML)
        param = StdConfig(); param.cond = C.cast(cbuf, P) if cbuf else None; param.cond_size = len(cond) if cond else 0
        param.out = C.cast(data, P); param.out_size = out_size; param.status = C.cast(status, P); param.status_size = 4096
        param.xml = C.cast(xml, P); param.xml_size = STD_XML; param.data_type = 1
        ok = bool(self.lib.NET_DVR_GetSTDConfig(self.uid, sdk_command, C.byref(param)))
        if not ok:
            return {'ok': False, 'error': self.error()}
        return {'ok': True, 'abi': xml.raw.split(b'\0', 1)[0]}

    def std_ability(self, sdk_command, channel):
        cond = struct.pack('<I', channel); cbuf = C.create_string_buffer(cond, 4)
        out = C.create_string_buffer(STD_XML); status = C.create_string_buffer(4096)
        param = StdAbility(C.cast(cbuf, P), 4, C.cast(out, P), STD_XML, C.cast(status, P), 4096, 0)
        ok = bool(self.lib.NET_DVR_GetSTDAbility(self.uid, sdk_command, C.byref(param)))
        if not ok:
            return {'ok': False, 'error': self.error()}
        return {'ok': True, 'abi': out.raw.split(b'\0', 1)[0], 'ret_size': param.ret_size}


# ------------------------------------------------------------------ checks
@dataclass
class Check:
    family: str
    name: str
    kind: str
    module: str
    wire: int
    native: object
    sdk: object
    channel_dependent: bool = False
    secret: bool = False
    compare: str = 'abi'   # abi | wire | jpeg | search | ok
    label: str = ''


def _native_class(error):
    if isinstance(error, GuardRefused):
        return 'guard_refused'
    if isinstance(error, (native.NativeNetworkError, socket.timeout, TimeoutError, ConnectionError)):
        return 'network'
    if isinstance(error, cfg.Unsupported):
        return 'unsupported'
    if isinstance(error, (cfg.ReplyNotMeasured, mcfg.NotMeasured, ptz_config.WireNotMeasured, bulk.NotMeasured,
                          audio_cfg.NotMeasured, bulk.OptInRequired, fn_logs.LocalRefusal)):
        return 'refused_locally'
    sdk_error = getattr(error, 'sdk_error', None)
    if sdk_error is not None:
        return 'sdk_error:%d' % sdk_error
    code = getattr(error, 'code', None)
    if code == 23:
        return 'unsupported'
    if isinstance(error, preview.PreviewRefused):
        return 'refused_status'
    return 'error:' + type(error).__name__


def native_call(guard, function):
    mark = guard.mark()
    try:
        value = function(); outcome = {'ok': True, 'value': value}
    except Exception as error:  # every failure is classified, never retried
        outcome = {'ok': False, 'class': _native_class(error)}
    outcome['logs'] = guard.since(mark)
    return outcome


def sdk_call(relay, function):
    mark = relay.mark()
    try:
        outcome = function()
    except Exception as error:
        outcome = {'ok': False, 'error': None, 'exception': type(error).__name__}
    time.sleep(.3)
    outcome['logs'] = relay.since(mark)
    return outcome


def wire_view(outcome, command):
    packet, reply = exchange_of(outcome['logs'], command)
    return packet, first_frame(reply)


def as_bytes(value):
    if isinstance(value, (bytes, bytearray)):
        return bytes(value)
    if isinstance(value, dict):
        for key in ('abi', 'payload'):
            if isinstance(value.get(key), (bytes, bytearray)):
                return bytes(value[key])
    payload = getattr(value, 'payload', None)
    return bytes(payload) if isinstance(payload, (bytes, bytearray)) else None


def jpeg_size(data):
    """(width, height) from the first SOF marker, or None."""
    if not data or not data.startswith(b'\xff\xd8'):
        return None
    offset = 2
    while offset + 9 < len(data):
        if data[offset] != 0xFF:
            return None
        marker = data[offset + 1]; length = struct.unpack_from('!H', data, offset + 2)[0]
        if marker in (0xC0, 0xC1, 0xC2):
            height, width = struct.unpack_from('!HH', data, offset + 5)
            return width, height
        offset += 2 + length
    return None


def evaluate(check, native_out, sdk_out, sdk_again=None):
    """Outcome classes, sizes, request/wire/structure equality and a verdict."""
    result = {'family': check.family, 'name': check.name, 'kind': check.kind, 'module': check.module,
              'label': check.label or check.name}
    result['native'] = {'ok': native_out['ok']} if native_out['ok'] else {'ok': False, 'class': native_out['class']}
    result['sdk'] = {'ok': bool(sdk_out.get('ok'))}
    if not sdk_out.get('ok'):
        result['sdk']['error'] = sdk_out.get('error'); result['sdk']['exception'] = sdk_out.get('exception')
    held = sorted({hex(c) for log in sdk_out['logs'] for c in log['held'] if c not in (ALIVE,)})
    if held:
        result['sdk']['held_words'] = held
    refused = sorted({hex(c) for log in native_out['logs'] for c in log['refused']})
    if refused:
        result['native']['guard_refused_words'] = refused
    n_packet, n_frame = wire_view(native_out, check.wire)
    s_packet, s_frame = wire_view(sdk_out, check.wire)
    result['request_equal'] = request_equal(s_packet, n_packet)
    result['sdk']['sent_to_camera'] = s_packet is not None
    result['native']['sent'] = n_packet is not None
    for side, frame in (('native', n_frame), ('sdk', s_frame)):
        if frame is not None:
            result[side]['wire_status'] = frame['status']
            result[side]['wire_body_bytes'] = None if frame['body'] is None else len(frame['body'])
    n_body = n_frame['body'] if n_frame else None
    s_body = s_frame['body'] if s_frame else None
    s_body2 = None
    if sdk_again is not None:
        _, again_frame = wire_view(sdk_again, check.wire)
        s_body2 = again_frame['body'] if again_frame else None
    if n_body is not None and s_body is not None and (n_body or s_body):
        result['wire_reply'] = compare_bytes(n_body, s_body, s_body2)
    # structure view
    if check.compare == 'abi' and native_out['ok'] and sdk_out.get('ok'):
        n_abi = as_bytes(native_out['value']); s_abi = sdk_out.get('abi')
        s_abi2 = sdk_again.get('abi') if sdk_again and sdk_again.get('ok') else None
        result['sdk_view'] = compare_bytes(n_abi, s_abi, s_abi2)
    if check.compare == 'jpeg' and native_out['ok'] and sdk_out.get('ok'):
        n_size, s_size = jpeg_size(native_out['value']), jpeg_size(sdk_out.get('abi'))
        result['jpeg'] = {'native_bytes': len(native_out['value']), 'sdk_bytes': len(sdk_out.get('abi') or b''),
                          'native_dimensions_known': n_size is not None, 'dimensions_equal': n_size is not None and n_size == s_size}
    if check.compare == 'search' and native_out['ok'] and sdk_out.get('ok'):
        n_list, s_list = native_out['value'], sdk_out.get('entries')
        s_list2 = sdk_again.get('entries') if sdk_again and sdk_again.get('ok') else None
        equal = n_list == s_list or (s_list2 is not None and n_list == s_list2)
        result['search'] = {'native_count': len(n_list), 'sdk_count': len(s_list), 'entries_equal': equal,
                            'fields_compared': ['name', 'start', 'end', 'size', 'locked', 'card_sha256'] + (['stream_type'] if check.name.endswith('_V40') else [])}
        if not equal:
            result['search']['first_different_index'] = next((i for i, (a, b) in enumerate(zip(n_list, s_list)) if a != b), min(len(n_list), len(s_list)))
    if check.compare == 'decoded' and native_out['ok'] and sdk_out.get('ok'):
        result['decoded_equal'] = native_out['value'] == sdk_out.get('decoded')
    if check.compare == 'list' and native_out['ok'] and sdk_out.get('ok'):
        n_list, n_final = native_out['value']['entries'], native_out['value']['final']
        s_list, s_final = sdk_out['entries'], sdk_out['final']
        s_list2 = sdk_again.get('entries') if sdk_again and sdk_again.get('ok') else None
        equal = n_list == s_list or (s_list2 is not None and n_list == s_list2)
        result['list'] = {'native_count': len(n_list), 'sdk_count': len(s_list), 'entries_equal': equal,
                          'final_native': n_final, 'final_sdk': s_final, 'final_equal': n_final == s_final}
        if not equal:
            index = next((i for i, (a, b) in enumerate(zip(n_list, s_list)) if a != b), min(len(n_list), len(s_list)))
            result['list']['first_different_index'] = index
            if index < min(len(n_list), len(s_list)):
                result['list']['first_different_entry'] = compare_bytes(n_list[index], s_list[index])
    result['verdict'] = verdict(check, result, native_out, sdk_out)
    return result


def verdict(check, result, native_out, sdk_out):
    if (not native_out['ok'] and not sdk_out.get('ok') and sdk_out.get('error') is not None
            and native_out['class'] == 'sdk_error:%d' % sdk_out['error']):
        # Same SDK error on the same camera behaviour. No data was compared.
        if sdk_out['error'] in (9, 10):
            return 'both_no_reply'
        if sdk_out['error'] in (23, 1000):
            return 'both_unsupported'
        return 'both_same_sdk_error'
    if (not native_out['ok'] and native_out['class'] == 'network' and result['native'].get('sent')
            and result['native'].get('wire_status') is None and not sdk_out.get('ok')
            and sdk_out.get('error') in NETWORK_SDK_ERRORS and not sdk_out.get('exception')
            and result['sdk'].get('sent_to_camera') and result['sdk'].get('wire_status') is None):
        return 'both_no_reply'  # the camera answered neither request: same outcome on both paths
    if not native_out['ok'] and native_out['class'] in ('network', 'guard_refused'):
        return 'unverified'
    if not sdk_out.get('ok') and (sdk_out.get('error') in NETWORK_SDK_ERRORS or sdk_out.get('exception')):
        return 'unverified'
    if not result['sdk'].get('sent_to_camera') and (not sdk_out.get('ok') or result['sdk'].get('held_words')):
        # The SDK sent nothing the camera saw: refused locally (e.g. error 17) or its request
        # word is outside the allowlist and the relay held it. Nothing was compared.
        return 'unverified_sdk_held' if result['sdk'].get('held_words') else 'unverified_sdk_local'
    if native_out['ok'] and sdk_out.get('ok'):
        flags = []
        if check.compare == 'abi':
            flags.append(result.get('sdk_view', {}).get('equal'))
        elif check.compare == 'jpeg':
            flags.append(result['jpeg']['dimensions_equal'])
        elif check.compare == 'search':
            flags.append(result['search']['entries_equal'])
        elif check.compare == 'decoded':
            flags.append(result.get('decoded_equal'))
        elif check.compare == 'list':
            flags += [result['list']['entries_equal'], result['list']['final_equal']]
        if 'wire_reply' in result and check.compare in ('abi', 'wire', 'decoded'):
            flags.append(result['wire_reply'].get('equal'))
        if check.compare == 'wire' and 'wire_reply' not in result:
            flags.append(None)
        if all(flag is True for flag in flags) and flags:
            return 'equal'
        if any(flag is False for flag in flags):
            return 'mismatch'
        return 'unverified'
    if not native_out['ok'] and not sdk_out.get('ok'):
        n_status, s_status = result['native'].get('wire_status'), result['sdk'].get('wire_status')
        if native_out['class'] == 'refused_locally':
            return 'native_refused_locally'
        if sdk_out.get('error') is not None and native_out['class'] == 'sdk_error:%d' % sdk_out['error']:
            # Same SDK error on the same camera reply. Error 23 means the camera does not
            # support the command: identical outcome, but no data was compared.
            if sdk_out['error'] in (23, 1000):
                return 'both_unsupported'
            return 'both_same_sdk_error'
        if n_status is not None and n_status == s_status:
            return 'both_unsupported' if n_status == 13 else 'both_refused_same_status'
        if native_out['class'] == 'unsupported' and sdk_out.get('error') == 23:
            return 'both_unsupported'
        return 'mismatch_failure'
    return 'mismatch_class'


# ------------------------------------------------------------------ check builders
def config_checks(lens_channels):
    checks = []
    for number in CONFIG_GETS:
        entry = cfg.lookup(number, 'GET')
        depends = entry.tail == cfg.TAIL_CHANNEL or entry.header_channel
        for channel in (lens_channels if depends else lens_channels[:1]):
            def native_fn(session, number=number, channel=channel, entry=entry):
                return cfg.get_config(session, number, channel if (entry.tail == cfg.TAIL_CHANNEL or entry.header_channel) else None,
                                      _allow_sensitive=True)

            def sdk_fn(sdk, number=number, channel=channel):
                return sdk.get_config(number, channel)
            checks.append(Check('config', entry.name, 'command', 'camera_native_config.get_config', entry.wire, native_fn, sdk_fn,
                                depends, entry.sensitive, 'wire', '%s ch%d' % (entry.name, channel)))
    return checks


def maintenance_checks(lens_channels):
    checks = []
    for number in MAINTENANCE_GETS:
        spec = mlayouts.GETS[number]; depends = spec['channel'] != 'none'
        for channel in (lens_channels if depends else lens_channels[:1]):
            def native_fn(session, number=number, channel=channel):
                return mcfg.read(session, number, channel, _allow_secret_bytes=True)

            def sdk_fn(sdk, number=number, channel=channel, size=spec['abi_size']):
                return sdk.get_config(number, channel, size)
            checks.append(Check('maintenance', spec['name'], 'command', 'camera_native_maintenance_config.read', spec['wire'],
                                native_fn, sdk_fn, depends, mcfg.secret_bearing(spec['name']), 'abi', '%s ch%d' % (spec['name'], channel)))

    def work_native(session):
        maintenance.Maintenance(session).work_state_v30()
        return True

    def work_sdk(sdk):
        out = C.create_string_buffer(BUFFER)
        ok = bool(sdk.lib.NET_DVR_GetDVRWorkState_V30(sdk.uid, out))
        return {'ok': ok, 'error': None if ok else sdk.error()}
    checks.append(Check('maintenance', 'NET_DVR_GetDVRWorkState_V30', 'function', 'camera_native_maintenance.Maintenance.work_state_v30',
                        WORK_STATE, work_native, work_sdk, False, True, 'wire'))

    def device_native(session):
        diagnostics.Diagnostics(session).device_info()
        return True
    checks.append(Check('maintenance', 'NET_DVR_GET_DEVICECFG_V40', 'command', 'camera_native_diagnostics.Diagnostics.device_info',
                        diagnostics.DEVICE_GET, device_native, lambda sdk: sdk.get_config(1100, 1), False, True, 'wire'))
    for kind, number, name in (('status', 310, 'NET_DVR_GET_WIFI_STATUS'), ('profile', 307, 'NET_DVR_GET_WIFI_CFG')):
        def wifi_native(session, kind=kind):
            getattr(wifi.Wifi(session), kind)()
            return True
        checks.append(Check('maintenance', name, 'command', 'camera_native_wifi.Wifi.' + kind, wifi.READS[kind][0], wifi_native,
                            lambda sdk, number=number: sdk.get_config(number, 1), False, True, 'wire'))
    return checks


def ptz_checks(lens_channels):
    checks = []
    for name in PTZ_CONFIG_GETS:
        spec = ptz_config.command(name); found = ptz_config.PROFILES[name]
        channels = lens_channels if found.tail == 'channel' else lens_channels[:1]
        for channel in channels:
            def native_fn(session, name=name, channel=channel):
                return ptz_config.read(session, name, channel)

            def sdk_fn(sdk, number=spec.sdk_id, channel=channel, size=spec.layout.size):
                return sdk.get_config(number, channel, size)
            checks.append(Check('ptz', name, 'command', 'camera_native_ptz_config.read', found.number, native_fn, sdk_fn,
                                len(channels) > 1, False, 'abi', '%s ch%d' % (name, channel)))
    for channel in lens_channels:
        def position_native(session, channel=channel):
            state = ptz.PTZ(session).position(channel)
            return {'pan': state['pan_tenths'], 'tilt': state['tilt_tenths'], 'zoom': state['zoom_tenths']}

        def position_sdk(sdk, channel=channel):
            got = sdk.get_config(293, channel, ptz_layouts.PTZPOS.size)
            if got['ok']:
                values = ptz_layouts.PTZPOS.decode(got['abi'])
                view = ptz_layouts.position_view(values)
                got['decoded'] = {'pan': view.get('wPanPos'), 'tilt': view.get('wTiltPos'), 'zoom': view.get('wZoomPos')}
            return got
        checks.append(Check('ptz', 'NET_DVR_GET_PTZPOS', 'command', 'camera_native_ptz.PTZ.position', ptz.POSITION_GET,
                            position_native, position_sdk, True, False, 'decoded', 'PTZ.position ch%d' % channel))

        def cruise_native(session, channel=channel):
            return ptz_api.PtzApi(session).get_ptz_cruise(channel, 1)

        def cruise_sdk(sdk, channel=channel):
            out = C.create_string_buffer(ptz_layouts.CRUISE_RET.size)
            ok = bool(sdk.lib.NET_DVR_GetPTZCruise(sdk.uid, channel, 1, out))
            return {'ok': ok, 'error': None if ok else sdk.error(), 'abi': out.raw}
        checks.append(Check('ptz', 'NET_DVR_GetPTZCruise', 'function', 'camera_native_ptz_api.PtzApi.get_ptz_cruise',
                            ptz_api.GET_PTZ_CRUISE, cruise_native, cruise_sdk, True, False, 'abi', 'GetPTZCruise ch%d route1' % channel))

        def protocol_ex_native(session, channel=channel):
            return ptz_api.PtzApi(session).get_ptz_protocol_ex(channel)

        def protocol_ex_sdk(sdk, channel=channel):
            out = C.create_string_buffer(ptz_layouts.PTZCFG.size)
            ok = bool(sdk.lib.NET_DVR_GetPTZProtocol_Ex(sdk.uid, channel, out))
            return {'ok': ok, 'error': None if ok else sdk.error(), 'abi': out.raw}
        checks.append(Check('ptz', 'NET_DVR_GetPTZProtocol_Ex', 'function', 'camera_native_ptz_api.PtzApi.get_ptz_protocol_ex',
                            ptz_api.GET_PTZ_PROTOCOL_EX, protocol_ex_native, protocol_ex_sdk, True, False, 'abi', 'GetPTZProtocol_Ex ch%d' % channel))

        def position_id_native(session, channel=channel):
            return ptz_api.PtzApi(session).get_ptz_position(channel, 1)

        def position_id_sdk(sdk, channel=channel):
            out = C.create_string_buffer(ptz_layouts.PTZ_POSITION.size)
            ok = bool(sdk.lib.NET_DVR_GetPtzPosition(sdk.uid, channel, 1, out))
            return {'ok': ok, 'error': None if ok else sdk.error(), 'abi': out.raw}
        checks.append(Check('ptz', 'NET_DVR_GetPtzPosition', 'function', 'camera_native_ptz_api.PtzApi.get_ptz_position',
                            ptz_api.GET_PTZ_POSITION, position_id_native, position_id_sdk, True, False, 'abi', 'GetPtzPosition ch%d id1' % channel))

    def protocol_native(session):
        return ptz_api.PtzApi(session).get_ptz_protocol()

    def protocol_sdk(sdk):
        out = C.create_string_buffer(ptz_layouts.PTZCFG.size)
        ok = bool(sdk.lib.NET_DVR_GetPTZProtocol(sdk.uid, out))
        abi = bytearray(out.raw)
        return {'ok': ok, 'error': None if ok else sdk.error(), 'abi': bytes(abi)}
    checks.append(Check('ptz', 'NET_DVR_GetPTZProtocol', 'function', 'camera_native_ptz_api.PtzApi.get_ptz_protocol',
                        ptz_api.GET_PTZ_PROTOCOL, protocol_native, protocol_sdk, False, False, 'abi'))
    return checks


def ability_input(root, channel):
    if root is None:
        return None
    if root == 'AudioVideoCompressInfo':
        content = '<AudioChannelNumber>%d</AudioChannelNumber><VoiceTalkChannelNumber>%d</VoiceTalkChannelNumber><VideoChannelNumber>%d</VideoChannelNumber>' % (channel, channel, channel)
    else:
        tag = 'ChannelNumber' if root == 'CAMERAPARA' else 'channelNO'
        content = '<%s>%d</%s>' % (tag, channel, tag)
    return ('<%s version="2.0">%s</%s>' % (root, content, root)).encode()


def ability_checks(lens_channels):
    checks = []
    for code, root in ABILITY_TYPES:
        for channel in (lens_channels if root else lens_channels[:1]):
            data = ability_input(root, channel)

            def native_fn(session, code=code, data=data):
                return ability.get_device_ability(session, code, data, BUFFER)

            def sdk_fn(sdk, code=code, data=data):
                out = C.create_string_buffer(BUFFER)
                ok = bool(sdk.lib.NET_DVR_GetDeviceAbility(sdk.uid, code, data, len(data or b''), out, BUFFER))
                return {'ok': ok, 'error': None if ok else sdk.error(), 'abi': out.raw}
            checks.append(Check('ability', 'NET_DVR_GetDeviceAbility', 'function', 'camera_native_ability_types.get_device_ability',
                                ability.COMMAND, native_fn, sdk_fn, root is not None, False, 'abi',
                                'GetDeviceAbility 0x%03x%s' % (code, ' ch%d' % channel if root else '')))
    return checks


def stdxml_checks():
    checks = []
    for index, path in enumerate(STDXML_PATHS):
        base = path.split('?', 1)[0]
        if not any(rule.fullmatch(base) for rule in stdxml.READ_ALLOWLIST):
            raise SystemExit('STDXML path outside the read allowlist.')
        name = 'NET_DVR_STDXMLConfig_Conv' if index == 1 else 'NET_DVR_STDXMLConfig'

        def native_fn(session, path=path):
            return stdxml.isapi_request(session, 'GET', path, timeout_seconds=8)

        def sdk_fn(sdk, path=path, name=name):
            url = ('GET ' + path).encode('ascii')
            url_buffer = C.create_string_buffer(url); out = C.create_string_buffer(stdxml.MAX_TUNNEL_BYTES); status = C.create_string_buffer(1024)
            request = XmlInput(C.sizeof(XmlInput), C.cast(url_buffer, P), len(url), None, 0, 8000, 0)
            reply = XmlOutput(C.sizeof(XmlOutput), C.cast(out, P), stdxml.MAX_TUNNEL_BYTES, 0, C.cast(status, P), 1024)
            ok = bool(getattr(sdk.lib, name)(sdk.uid, C.byref(request), C.byref(reply)))
            return {'ok': ok, 'error': None if ok else sdk.error(), 'abi': out.raw[:reply.returned] if ok else None}
        checks.append(Check('stdxml', name, 'function', 'camera_native_stdxml.isapi_request', stdxml.METHOD_COMMANDS['GET'],
                            native_fn, sdk_fn, False, path in SECRET_STDXML, 'abi', '%s %s' % (name, base)))
    return checks


def search_checks(lens_channels, window):
    checks = []
    start, end = window
    for channel in lens_channels:
        for version in ('V30', 'V40'):
            def native_fn(session, channel=channel, version=version):
                entries = playback.search(session, channel, start, end)
                return [entry_key(e['name'], e['start'].timetuple()[:6], e['end'].timetuple()[:6], e['size'], e['locked'], e['card'],
                                  e['stream_type'] if version == 'V40' else None) for e in entries]

            def sdk_fn(sdk, channel=channel, version=version):
                return sdk_search(sdk, channel, start, end, version)
            checks.append(Check('playback', 'NET_DVR_FindFile_' + version, 'function', 'camera_native_playback_session.FileFinder',
                                SEARCH, native_fn, sdk_fn, True, False, 'search', 'FindFile_%s ch%d' % (version, channel)))
    return checks


def entry_key(name, begin, finish, size, locked, card, stream):
    if isinstance(name, bytes):
        name = name.split(b'\0', 1)[0].decode('latin-1')
    return (name, tuple(begin), tuple(finish), size, locked, hashlib.sha256(bytes(card)[:32]).hexdigest()[:16], stream)


def sdk_search(sdk, channel, start, end, version):
    if version == 'V30':
        cond = sdk.reference.FindCondition(); found_type = sdk.reference.Found
        cond.channel = channel; cond.type = 255; cond.locked = 255
        cond.start = sdk.reference.Time.from_date(start); cond.end = sdk.reference.Time.from_date(end)
        find, nxt = sdk.lib.NET_DVR_FindFile_V30, sdk.lib.NET_DVR_FindNextFile_V30
    else:
        cond = FileCondV40(); found_type = FindDataV40
        cond.channel = channel; cond.type = 255; cond.locked = 255; cond.start = _t(start); cond.end = _t(end)
        find, nxt = sdk.lib.NET_DVR_FindFile_V40, sdk.lib.NET_DVR_FindNextFile_V40
    handle = find(sdk.uid, C.byref(cond))
    if handle < 0:
        return {'ok': False, 'error': sdk.error()}
    entries = []; state = None; deadline = time.monotonic() + 30
    try:
        while time.monotonic() < deadline:  # local SDK state polling, no camera request
            data = found_type(); state = nxt(handle, C.byref(data))
            if state == pwire.FIND_IS_FINDING:
                time.sleep(.1); continue
            if state != pwire.FIND_SUCCESS:
                break
            entries.append(entry_key(data.name, _time_of(data.start), _time_of(data.end), data.size, data.locked, bytes(data.card),
                                     data.stream if version == 'V40' else None))
    finally:
        closed = bool(sdk.lib.NET_DVR_FindClose_V30(handle))
    if state not in (pwire.FIND_NO_FILE, pwire.FIND_NO_MORE):
        return {'ok': False, 'error': sdk.error(), 'state': state}
    return {'ok': True, 'entries': entries, 'final_state': state, 'closed': closed}


def jpeg_checks(lens_channels):
    checks = []
    for channel in lens_channels:
        def native_fn(session, channel=channel):
            return preview.capture_jpeg(session, channel)

        def sdk_fn(sdk, channel=channel):
            para = JpegPara(0xFF, 0); out = C.create_string_buffer(preview.MAX_JPEG_BYTES); returned = U32()
            ok = bool(sdk.lib.NET_DVR_CaptureJPEGPicture_NEW(sdk.uid, channel, C.byref(para), out, preview.MAX_JPEG_BYTES, C.byref(returned)))
            return {'ok': ok, 'error': None if ok else sdk.error(), 'abi': out.raw[:returned.value] if ok else None}
        checks.append(Check('preview', 'NET_DVR_CaptureJPEGPicture_NEW', 'function', 'camera_native_preview.capture_jpeg', JPEG,
                            native_fn, sdk_fn, True, False, 'jpeg', 'CaptureJPEGPicture_NEW ch%d' % channel))
    return checks


def audio_checks():
    def raw(session):
        with session.wire() as transport:
            transport.send(session.command(COMPRESSION, voicetalk.compression_request(1)))
            _, status, returned, data = transport.frame()
        if status != 1 or returned != 0:
            raise voicetalk.VoiceTalkError('not confirmed')
        voicetalk.parse_compression(data)
        return data

    def v1_sdk(sdk):
        out = (C.c_ubyte * 8)()
        ok = bool(sdk.lib.NET_DVR_GetCurrentAudioCompress(sdk.uid, out))
        return {'ok': ok, 'error': None if ok else sdk.error(), 'abi': bytes(out)}

    def v50_native(session):
        view = voicetalk.compression_v50_view(raw(session))
        return [view['byAudioEncType'], view['byAudioSamplingRate'], view['byAudioBitRate'], view['bySupport']]

    def v50_sdk(sdk):
        channel = (C.c_ubyte * 64)(); struct.pack_into('<I', channel, 0, 1)
        out = (C.c_ubyte * 64)(*([0xAA] * 64))
        ok = bool(sdk.lib.NET_DVR_GetCurrentAudioCompress_V50(sdk.uid, channel, out))
        data = bytes(out)
        return {'ok': ok, 'error': None if ok else sdk.error(), 'decoded': [data[0], data[1], data[2], data[7]],
                'untouched_3_6': data[3:7] == b'\xaa' * 4}
    return [Check('audio', 'NET_DVR_GetCurrentAudioCompress', 'function', 'camera_native_voicetalk.compression_request/parse_compression',
                  COMPRESSION, raw, v1_sdk, False, False, 'abi'),
            Check('audio', 'NET_DVR_GetCurrentAudioCompress_V50', 'function', 'camera_native_voicetalk.compression_v50_view',
                  COMPRESSION, v50_native, v50_sdk, False, False, 'decoded')]


# ------------------------------------------------------------------ checks added 2026-11-28
def _lens_list(lens_channels, depends):
    return lens_channels if depends else lens_channels[:1]


def bulk_checks(lens_channels):
    """camera_native_bulk_config.read: GetDVRConfig ('dvr') and GetDeviceConfig ('device')."""
    checks = []
    for number in BULK_GETS:
        spec = bulk.GETS[number]
        depends = spec['channel'] != 'none' if spec['path'] == 'dvr' else spec['cond_size'] >= 4
        for channel in _lens_list(lens_channels, depends):
            def native_fn(session, number=number, channel=channel):
                return bulk.read(session, number, channel, _allow_secret_bytes=True)

            if spec['path'] == 'dvr':
                def sdk_fn(sdk, number=number, channel=channel, size=spec['abi_size']):
                    return sdk.get_config(number, channel, size, abi_size=size)
                api = 'NET_DVR_GetDVRConfig'
            else:
                def sdk_fn(sdk, number=number, channel=channel, spec=spec):
                    cond = b'' if spec.get('tail_const') is not None else bulk.default_condition(spec['cond_size'], channel)
                    return sdk.device_config(number, cond, spec['abi_size'])
                api = 'NET_DVR_GetDeviceConfig'
            checks.append(Check('config', spec['name'], 'command', 'camera_native_bulk_config.read (%s)' % api, spec['wire'],
                                native_fn, sdk_fn, depends, bulk.secret_bearing(spec['name']), 'abi',
                                '%s ch%d' % (spec['name'], channel)))
    return checks


def bulk_std_checks(lens_channels):
    """camera_native_bulk_config.read_xml: GetSTDConfig, XML data type."""
    checks = []
    for number in BULK_STD_GETS:
        spec = bulk.STDS[number]
        depends = '{channel}' in spec['template'] or spec['header_channel'] == 'cond'
        for channel in _lens_list(lens_channels, depends):
            def native_fn(session, number=number, channel=channel):
                return bulk.read_xml(session, number, channel, _allow_secret_bytes=True)

            def sdk_fn(sdk, number=number, channel=channel, spec=spec):
                cond = bulk.default_condition(spec['cond_size'], channel) if spec['cond_size'] else None
                return sdk.std_config(number, cond, 0 if number in STD_ZERO_OUT else 65536)
            checks.append(Check('config', spec['name'], 'command', 'camera_native_bulk_config.read_xml (NET_DVR_GetSTDConfig)',
                                spec['wire'], native_fn, sdk_fn, depends, bulk.secret_bearing(spec['name']), 'abi',
                                '%s ch%d' % (spec['name'], channel)))
    return checks


def module_get_checks(lens_channels):
    """Per-module GET codecs: audio, alarm, PTZ (measured), fn_getset, playback configuration."""
    checks = []
    for number in AUDIO_CONFIG_GETS:
        spec = audio_cfg.AUDIO_NAME_SPEC if number == audio_cfg.AUDIO_NAME_GET else audio_cfg.GETS[number]
        size = 0 if number == audio_cfg.AUDIO_NAME_GET else spec['abi_size']
        for channel in lens_channels:
            def native_fn(session, number=number, channel=channel):
                return audio_cfg.read(session, number, channel)

            def sdk_fn(sdk, number=number, channel=channel, size=size):
                got = sdk.get_config(number, channel, size or BUFFER, abi_size=size or None)
                if got.get('ok') and not size:
                    got['abi'] = b''  # GET_AUDIO_NAME: the SDK structure view is empty (measured)
                return got
            checks.append(Check('audio', spec['name'], 'command', 'camera_native_audio_config.read', spec['wire'], native_fn, sdk_fn,
                                True, False, 'abi' if size else 'wire', '%s ch%d' % (spec['name'], channel)))
    for group in ALARM_CONFIG_GROUPS:
        g = alarm_cfg.GROUPS[group]; name = cfg.lookup(g['get'], 'GET').name
        for channel in (lens_channels[:1] if not g['channel'] else (1,)):  # alarm in/out index 1, not a lens
            def native_fn(session, group=group, channel=channel):
                return alarm_cfg.read(session, group, channel)[1]

            def sdk_fn(sdk, number=g['get'], channel=channel, size=g['abi']):
                return sdk.get_config(number, channel, size, abi_size=size)
            checks.append(Check('alarm', name, 'command', 'camera_native_alarm_config.read', g['wire_get'], native_fn, sdk_fn,
                                False, False, 'abi', '%s %s1' % (name, 'index' if g['channel'] else 'ch')))
    for name in PTZ_MEASURED_GETS:
        spec = ptz_measured.GETS[name]
        depends = spec['call'] != 'dvr' or spec['tail'] == 'channel' or spec['request']['ch30']
        for channel in _lens_list(lens_channels, depends):
            def native_fn(session, name=name, channel=channel):
                return ptz_measured.read(session, name, channel)

            if spec['call'] == 'dvr':
                def sdk_fn(sdk, spec=spec, channel=channel):
                    return sdk.get_config(spec['sdk'], channel, spec['abi_size'], abi_size=spec['abi_size'])
            else:
                def sdk_fn(sdk, spec=spec, channel=channel):
                    return sdk.device_config(spec['sdk'], ptz_measured.condition(spec['call'][1], channel), spec['abi_size'])
            checks.append(Check('ptz', name, 'command', 'camera_native_ptz_measured.read', spec['request']['command'], native_fn, sdk_fn,
                                depends, False, 'abi', '%s ch%d' % (name, channel)))
    for number in GETSET_GETS:
        spec = getset.GETS[number]
        depends = spec['path'] == 'device' and spec['cond_size'] >= 4
        for channel in _lens_list(lens_channels, depends):
            def native_fn(session, number=number, channel=channel):
                return getset.read(session, number, channel, _allow_secret_bytes=True)

            if spec['path'] == 'dvr':
                def sdk_fn(sdk, number=number, channel=channel, size=spec['abi_size']):
                    return sdk.get_config(number, channel, size, abi_size=size)
            else:
                def sdk_fn(sdk, number=number, channel=channel, spec=spec):
                    return sdk.device_config(number, bulk.default_condition(spec['cond_size'], channel), spec['abi_size'])
            checks.append(Check('maintenance', spec['name'], 'command', 'camera_native_fn_getset.read', spec['wire'], native_fn, sdk_fn,
                                depends, bulk.secret_bearing(spec['name']), 'abi', '%s ch%d' % (spec['name'], channel)))
    for number in PLAYBACK_CONFIG_GETS:
        spec = playback_cfg.GETS[number]
        depends = spec['channel'] != 'none'
        for channel in _lens_list(lens_channels, depends):
            def native_fn(session, number=number, channel=channel):
                return playback_cfg.read(session, number, channel, _allow_secret_bytes=True)

            def sdk_fn(sdk, number=number, channel=channel, size=spec['abi_size']):
                return sdk.get_config(number, channel, size, abi_size=size)
            checks.append(Check('playback', spec['name'], 'command', 'camera_native_playback_config.read', spec['wire'], native_fn, sdk_fn,
                                depends, playback_cfg.secret_bearing(spec['name']), 'abi', '%s ch%d' % (spec['name'], channel)))
    return checks


def device_function_checks(lens_channels):
    """Read functions of camera_native_fn_device, camera_native_alarm and camera_native_fn_std."""
    checks = []

    def sdk_simple(function, size):
        def call(sdk):
            out = C.create_string_buffer(BUFFER)
            ok = bool(getattr(sdk.lib, function)(sdk.uid, out))
            return {'ok': ok, 'error': None if ok else sdk.error(), 'abi': out.raw[:size] if ok else None}
        return call

    views = fn_device.VIEWS
    checks.append(Check('maintenance', 'NET_DVR_GetDVRWorkState', 'function', 'camera_native_fn_device.work_state_legacy',
                        fn_device.WORK_STATE_GET, fn_device.work_state_legacy, sdk_simple('NET_DVR_GetDVRWorkState', views['work_state']['out']),
                        False, False, 'abi'))
    checks.append(Check('config', 'NET_DVR_GetUpnpNatState', 'function', 'camera_native_fn_device.upnp_nat_state',
                        fn_device.UPNP_NAT_GET, fn_device.upnp_nat_state, sdk_simple('NET_DVR_GetUpnpNatState', views['upnp_nat']['out']),
                        False, True, 'abi'))

    def rtsp_sdk(sdk):
        out = C.create_string_buffer(BUFFER)
        ok = bool(sdk.lib.NET_DVR_GetRtspConfig(sdk.uid, 0, out, 65536))
        return {'ok': ok, 'error': None if ok else sdk.error(), 'abi': out.raw[:views['rtsp']['out']] if ok else None}
    checks.append(Check('config', 'NET_DVR_GetRtspConfig', 'function', 'camera_native_fn_device.rtsp_config', fn_device.RTSP_GET,
                        fn_device.rtsp_config, rtsp_sdk, False, False, 'abi'))

    def status_sdk(sdk):
        out = C.create_string_buffer(BUFFER); states = C.create_string_buffer(256)
        ok = bool(sdk.lib.NET_DVR_GetDeviceStatus(sdk.uid, 1618, 1, None, 0, states, out, 65536))
        return {'ok': ok, 'error': None if ok else sdk.error(), 'abi': out.raw[:views['device_status_1618']['out']] if ok else None}
    checks.append(Check('config', 'NET_DVR_GetDeviceStatus', 'function', 'camera_native_fn_device.device_status',
                        fn_device.DEVICE_STATUS_GET, fn_device.device_status, status_sdk, False, False, 'abi', 'GetDeviceStatus 1618'))
    for channel in lens_channels:
        def effect_sdk(sdk, channel=channel):
            words = [U32(0) for _ in range(4)]
            ok = bool(sdk.lib.NET_DVR_GetVideoEffect(sdk.uid, channel, *[C.byref(w) for w in words]))
            return {'ok': ok, 'error': None if ok else sdk.error(), 'decoded': tuple(w.value for w in words)}
        checks.append(Check('config', 'NET_DVR_GetVideoEffect', 'function', 'camera_native_fn_device.video_effect',
                            fn_device.VIDEO_EFFECT_GET, lambda session, channel=channel: fn_device.video_effect(session, channel),
                            effect_sdk, True, False, 'decoded', 'GetVideoEffect ch%d' % channel))
    checks.append(Check('alarm', 'NET_DVR_GetAlarmOut_V30', 'function', 'camera_native_alarm.get_alarm_out_v30', alarm.ALARM_OUT_GET_V30,
                        alarm.get_alarm_out_v30, sdk_simple('NET_DVR_GetAlarmOut_V30', alarm.MAX_ALARMOUT_V30), False, False, 'abi'))
    checks.append(Check('alarm', 'NET_DVR_GetAlarmOut', 'function', 'camera_native_alarm.get_alarm_out', alarm.ALARM_OUT_GET,
                        alarm.get_alarm_out, sdk_simple('NET_DVR_GetAlarmOut', 4), False, False, 'abi'))
    checks.append(Check('config', 'NET_DVR_GetSTDConfig', 'function', 'camera_native_fn_std.get', fn_std.GET_COMMAND,
                        lambda session: fn_std.get(session, STD_FUNCTION_GET, 1),
                        lambda sdk: sdk.std_config(STD_FUNCTION_GET, struct.pack('<I', 1), 4096), False, False, 'abi',
                        'GetSTDConfig %d' % STD_FUNCTION_GET))
    checks.append(Check('ability', 'NET_DVR_GetSTDAbility', 'function', 'camera_native_fn_std.ability', fn_std.GET_COMMAND,
                        lambda session: fn_std.ability(session, STD_FUNCTION_ABILITY, 1),
                        lambda sdk: sdk.std_ability(STD_FUNCTION_ABILITY, 1), False, False, 'abi', 'GetSTDAbility %d ch1' % STD_FUNCTION_ABILITY))
    return checks


def _v50_time(value):
    return struct.pack('<H5B', *value) + bytes(5)


def log_checks(window):
    """FindDVRLog/_V30/_V50 + FindNextLog* + FindLogClose*: by time (mode 2), a window that
    ends before the run (the run's own logins are not in it)."""
    start, end = (tuple(t.timetuple()[:6]) for t in window)
    checks = []
    for name, api in LOG_APIS:
        def native_fn(session, api=api):
            found = fn_logs.search(session, api, 2, 0, 0, start, end)
            entries = []
            while True:
                code, data = found.next()
                if code != fn_logs.SUCCESS:
                    found.close()
                    return {'entries': entries, 'final': code}
                entries.append(data)

        def sdk_fn(sdk, api=api, name=name):
            lib = sdk.lib
            if api == fn_logs.V50:
                cond = C.create_string_buffer(struct.pack('<iII', 2, 0, 0) + _v50_time(start) + _v50_time(end)
                                              + bytes(fn_logs.FIND_LOG_COND_BYTES - 36), fn_logs.FIND_LOG_COND_BYTES)
                handle = lib.NET_DVR_FindDVRLog_V50(sdk.uid, cond)
                nxt, close = lib.NET_DVR_FindNextLog_V50, lib.NET_DVR_FindLogClose_V30
            else:
                begin, finish = Time(*start), Time(*end)
                if api == fn_logs.V30:
                    handle = lib.NET_DVR_FindDVRLog_V30(sdk.uid, 2, 0, 0, C.byref(begin), C.byref(finish), 0)
                    nxt, close = lib.NET_DVR_FindNextLog_V30, lib.NET_DVR_FindLogClose_V30
                else:
                    handle = lib.NET_DVR_FindDVRLog(sdk.uid, 2, 0, 0, C.byref(begin), C.byref(finish))
                    nxt, close = lib.NET_DVR_FindNextLog, lib.NET_DVR_FindLogClose
            if handle < 0:
                return {'ok': False, 'error': sdk.error()}
            size = fn_logs.SDK_ENTRY_BYTES[api]; entries = []; code = None; deadline = time.monotonic() + 60
            try:
                while time.monotonic() < deadline:  # local SDK state polling, no camera request
                    out = C.create_string_buffer(size + 64)
                    code = nxt(handle, out)
                    if code == fn_logs.SEARCHING:
                        time.sleep(.1); continue
                    if code != fn_logs.SUCCESS:
                        break
                    entries.append(out.raw[:size])
            finally:
                closed = bool(close(handle))
            if code not in (fn_logs.NOT_FOUND, fn_logs.NO_MORE):
                return {'ok': False, 'error': sdk.error(), 'state': code}
            return {'ok': True, 'entries': entries, 'final': code, 'closed': closed}
        wire_word = fn_logs.SEARCH_OLD if api == fn_logs.OLD else fn_logs.SEARCH_V30
        checks.append(Check('maintenance', name, 'function', 'camera_native_fn_logs.search', wire_word, native_fn, sdk_fn,
                            False, True, 'list', '%s by time' % name))
    return checks


# ------------------------------------------------------------------ procedure
def load_row(ini, name):
    parser = configparser.ConfigParser(interpolation=None)
    with Path(ini).open(encoding='utf-8-sig') as source:
        parser.read_file(source)
    section = name if name.startswith('camera:') else 'camera:' + name
    if section not in parser:
        raise SystemExit('Camera not found in the ini.')
    data = parser[section]
    row = {key: str(data.get(key, '')).strip() for key in ('host', 'username', 'model')}
    row['password'] = str(data.get('password', ''))
    if not row['host'] or not row['username'] or not row['password']:
        raise SystemExit('Camera without address or credentials in the ini.')
    return section[7:], row


class Runner:
    def __init__(self, args, name, row, lib, reference):
        self.args, self.name, self.row = args, name, row
        self.lib, self.reference = lib, reference
        self.family_label = family_of(row.get('model'))
        self.captures = Path(args.captures) / ('physical_reads_' + datetime.now().strftime('%Y%m%d'))
        self.captures.mkdir(parents=True, exist_ok=True)
        self.results = []

    def pause(self):
        time.sleep(self.args.pause)

    def save_raw(self, check, label, native_out, sdk_out):
        if check.secret:
            return
        stem = '%s_%s_%s' % (self.name, check.family, ''.join(c if c.isalnum() else '_' for c in (check.label or check.name)))
        for side, outcome in (('native', native_out), ('sdk', sdk_out)):
            _, reply = exchange_of(outcome['logs'], check.wire)
            if reply:
                (self.captures / ('%s_%s.bin' % (stem, side))).write_bytes(reply)

    @contextmanager
    def fresh(self, api):
        """Short native session. On a C6N a native-handshake session answered status 151 to
        every request from about 5 s after its login (keepalives did not help), so every
        batch of native reads gets its own login and logout."""
        uid = api.login_v40(self.row['host'], self.row['username'], self.row['password'])
        self.native_logins += 1
        if uid < 0:
            raise native.NativeNetworkError('native login refused (%d)' % api.runtime.get_last_error())
        try:
            yield api.session(uid), uid
        finally:
            api.logout(uid)

    def log_progress(self, record):
        with self.progress.open('a', encoding='utf-8') as output:
            output.write(json.dumps(record, default=str) + '\n')

    def load_progress(self):
        """Results of an interrupted run (--resume); a check that was in progress when the
        process exited is recorded once as unverified and never sent again."""
        done, pending = {}, []
        if self.args.resume and self.progress.exists():
            for line in self.progress.read_text(encoding='utf-8').splitlines():
                record = json.loads(line)
                if 'pending' in record:
                    pending.append(record['pending'])
                else:
                    done[record['label']] = record
        unfinished = [label for label in pending if label not in done]
        if unfinished:
            done[unfinished[-1]] = None  # the SDK call during which the process ended
        return done

    def run_batch(self, checks, api, sdk):
        todo = []
        for check in checks:
            label = check.label or check.name
            if label in self.done:
                previous = self.done[label]
                if previous is None:
                    previous = {'family': check.family, 'name': check.name, 'kind': check.kind, 'module': check.module,
                                'label': label, 'native': {'ok': False, 'class': 'not_run'},
                                'sdk': {'ok': False, 'exception': 'process_exit_during_previous_run'}, 'verdict': 'unverified'}
                    self.log_progress(previous)
                self.results.append(previous)
            else:
                todo.append(check)
        checks = todo
        if not checks:
            return
        sdk_outs = []
        for check in checks:
            self.log_progress({'pending': check.label or check.name})
            sdk_outs.append(sdk_call(self.relay, lambda check=check: check.sdk(sdk))); self.pause()
        native_outs = []
        try:
            with self.fresh(api) as (session, _):
                for index, check in enumerate(checks):
                    if index:
                        self.pause()
                    native_outs.append(native_call(self.guard, lambda check=check: check.native(session)))
        except native.NativeError:
            pass
        native_outs += [{'ok': False, 'class': 'network', 'logs': []}] * (len(checks) - len(native_outs))
        self.pause()
        for check, sdk_out, native_out in zip(checks, sdk_outs, native_outs):
            result = evaluate(check, native_out, sdk_out)
            if result['verdict'] == 'mismatch' and check.compare != 'jpeg':
                again = sdk_call(self.relay, lambda check=check: check.sdk(sdk)); self.pause()
                result = evaluate(check, native_out, sdk_out, again)
                result['volatility_reread'] = True
                if result['verdict'] == 'mismatch':
                    self.save_raw(check, check.label, native_out, sdk_out)
            print(json.dumps({'label': result['label'], 'verdict': result['verdict'],
                              'native': {k: v for k, v in result['native'].items() if k in ('ok', 'class', 'wire_status', 'wire_body_bytes')},
                              'sdk': {k: v for k, v in result['sdk'].items() if k in ('ok', 'error', 'wire_status', 'wire_body_bytes', 'held_words')}}), flush=True)
            self.results.append(result); self.log_progress(result)

    def run(self):
        report = {'camera_family': self.family_label, 'started': datetime.now().isoformat(timespec='seconds'),
                  'allowlist_words': len(NATIVE_ALLOWED), 'denied_overlap': False}
        self.relay = SdkRelay(self.row['host']); self.native_logins = 0
        self.progress = self.captures / ('progress_%s.jsonl' % self.name)
        if not self.args.resume and self.progress.exists():
            self.progress.unlink()
        self.done = self.load_progress()
        sdk = SdkSide(self.lib, self.reference, self.relay, self.row)
        runtime = runtime_module.Runtime(); runtime.init()
        api = session_api.SessionApi(runtime)
        with NativeGuard() as self.guard:
            try:
                login_sdk = sdk_call(self.relay, sdk.login); self.pause()
                report['sdk_login'] = {'ok': login_sdk['ok'], 'error': login_sdk.get('error'),
                                       'held_words': sorted({hex(c) for log in login_sdk['logs'] for c in log['held']})}
                self.variants = {}
                for variant, size in (('NET_DVR_Login_V30', session_api.DEVICEINFO_V30_SIZE), ('NET_DVR_Login', session_api.DEVICEINFO_SIZE)):
                    self.variants[variant] = sdk_call(self.relay, lambda variant=variant, size=size: sdk.login_variant(variant, size)) if login_sdk['ok'] else {}
                    self.pause()
                login_native = native_call(self.guard, lambda: api.login_v40(self.row['host'], self.row['username'], self.row['password']))
                uid = login_native.get('value', -1) if login_native['ok'] else -1
                self.native_logins += 1
                report['native_login'] = {'ok': uid >= 0, 'class': login_native.get('class'), 'error': api.runtime.get_last_error() if uid < 0 else 0}
                if not login_sdk['ok'] or uid < 0:
                    report['result'] = 'login_unavailable'
                    return report
                session = api.session(uid)
                first, count = session.first, session.count
                self.session_checks(api, uid, sdk)
                logout_ok = api.logout(uid); self.pause()
                report['lens_count_equal'] = count == sdk.count
                lenses = [first + i for i in range(min(count, 2 if self.args.lens2 else 1))]
                report['lenses_checked'] = len(lenses)
                families = set(self.args.only.split(',')) if self.args.only else None
                window = self.search_window(api)
                plan = []
                if not families or 'maintenance' in families:
                    plan += maintenance_checks(lenses)
                if not families or 'config' in families:
                    plan += config_checks(lenses)
                if not families or 'ptz' in families:
                    plan += ptz_checks(lenses)
                if not families or 'ability' in families:
                    plan += ability_checks(lenses)
                if not families or 'stdxml' in families:
                    plan += stdxml_checks()
                if (not families or 'playback' in families) and window:
                    plan += search_checks(lenses, window)
                if not families or 'preview' in families:
                    plan += jpeg_checks(lenses)
                if not families or 'audio' in families:
                    plan += audio_checks()
                if not families or 'bulk' in families:
                    plan += bulk_checks(lenses)
                if not families or 'std' in families:
                    plan += bulk_std_checks(lenses)
                if not families or 'modules' in families:
                    plan += module_get_checks(lenses)
                if not families or 'functions' in families:
                    plan += device_function_checks(lenses)
                if (not families or 'logs' in families) and window:
                    end = window[1]
                    plan += log_checks((end - timedelta(hours=6), end))
                report['planned_checks'] = len(plan)
                for index in range(0, len(plan), 2):
                    self.run_batch(plan[index:index + 2], api, sdk)
                if self.args.preview:
                    report['preview_open'] = self.preview_once(api, lenses[0])
                self.results.append(self.alive(api, sdk))
                logout_sdk = sdk_call(self.relay, lambda: {'ok': bool(sdk.logout())})
                self.results.append({'family': 'session', 'name': 'NET_DVR_Logout', 'kind': 'function',
                                     'module': 'camera_native_session_api.SessionApi.logout', 'label': 'NET_DVR_Logout',
                                     'native': {'ok': bool(logout_ok)}, 'sdk': {'ok': logout_sdk.get('ok')},
                                     'verdict': 'equal' if logout_ok and logout_sdk.get('ok') else 'unverified'})
                self.pause()
                self.results.append(self.logout_v30(api, sdk))
            finally:
                sdk.logout()
                self.relay.close()
        report['native_logins'] = self.native_logins
        report['finished'] = datetime.now().isoformat(timespec='seconds')
        report['results'] = self.results
        report['result'] = 'done'
        return report
    def session_checks(self, api, uid, sdk):
        native_v40 = api.device_info_v40(uid)
        base = {'family': 'session', 'kind': 'function', 'module': 'camera_native_session_api.SessionApi'}
        self.results.append({**base, 'name': 'NET_DVR_Login_V40', 'label': 'Login_V40 device info',
                             'native': {'ok': True}, 'sdk': {'ok': True},
                             'sdk_view': compare_bytes(native_v40, sdk.info[:session_api.DEVICEINFO_V40_SIZE]),
                             'verdict': 'equal' if native_v40 == sdk.info[:session_api.DEVICEINFO_V40_SIZE] else 'mismatch'})
        handle = api._handle(uid)
        for name, size, view in (('NET_DVR_Login_V30', session_api.DEVICEINFO_V30_SIZE, handle.info_v30),
                                 ('NET_DVR_Login', session_api.DEVICEINFO_SIZE, handle.info_v1)):
            got = self.variants[name]
            result = {**base, 'name': name, 'label': name + ' device info (same native login reply)',
                      'native': {'ok': True}, 'sdk': {'ok': got.get('ok'), 'error': got.get('error')}}
            if got.get('ok'):
                result['sdk_view'] = compare_bytes(view, got['abi'][:size])
                result['verdict'] = 'equal' if result['sdk_view']['equal'] else 'mismatch'
            else:
                result['verdict'] = 'unverified'
            self.results.append(result)

    def alive(self, api, sdk):
        sdk_out = sdk_call(self.relay, lambda: {'ok': bool(sdk.lib.NET_DVR_TestDVRAlive(sdk.uid))}); self.pause()
        try:
            with self.fresh(api) as (_, uid):
                native_out = native_call(self.guard, lambda: api.test_alive(uid))
        except native.NativeError:
            native_out = {'ok': False, 'class': 'network', 'logs': []}
        self.pause()
        native_ok = native_out['ok'] and native_out['value'] is True
        check = Check('session', 'NET_DVR_TestDVRAlive', 'function', 'camera_native_session_api.SessionApi.test_alive', ALIVE,
                      None, None, False, False, 'ok')
        result = evaluate(check, native_out, sdk_out)
        result['native']['returned_true'] = native_ok
        result['verdict'] = 'equal' if native_ok and sdk_out.get('ok') else ('unverified' if not sdk_out.get('ok') else 'mismatch')
        return result

    def logout_v30(self, api, sdk):
        """NET_DVR_Logout_V30 after its own login on both paths (one login each, no retry)."""
        def sdk_side():
            if sdk.login().get('ok') is not True:
                return {'ok': False}
            ok = bool(sdk.lib.NET_DVR_Logout_V30(sdk.uid)); sdk.uid = -1
            return {'ok': ok}
        sdk_out = sdk_call(self.relay, sdk_side); self.pause()
        uid = api.login_v40(self.row['host'], self.row['username'], self.row['password']); self.native_logins += 1
        native_ok = uid >= 0 and bool(api.logout_v30(uid))
        self.pause()
        sent = any(c == LOGOUT for log in sdk_out['logs'] for c, _p, _s in log['requests'])
        return {'family': 'session', 'name': 'NET_DVR_Logout_V30', 'kind': 'function',
                'module': 'camera_native_session_api.SessionApi.logout_v30', 'label': 'NET_DVR_Logout_V30',
                'native': {'ok': native_ok}, 'sdk': {'ok': sdk_out.get('ok'), 'logout_sent_to_camera': sent},
                'verdict': 'equal' if native_ok and sdk_out.get('ok') else 'unverified'}

    def search_window(self, api):
        """Recent short interval in camera wall-clock time (native time read)."""
        try:
            with self.fresh(api) as (session, _):
                got = native_call(self.guard, lambda: mcfg.read(session, 118, 1))
        except native.NativeError:
            return None
        self.pause()
        if not got['ok']:
            return None
        now = datetime(*struct.unpack('<6I', got['value']))
        return now - timedelta(minutes=40), now - timedelta(minutes=10)

    def preview_once(self, api, channel):
        counted = {'bytes': 0, 'chunks': 0}

        def callback(handle, kind, data, user):
            counted['bytes'] += len(data); counted['chunks'] += 1
        outcome = {'native_only': True, 'stream': 'sub', 'seconds': 3}
        mark = self.guard.mark()
        try:
            with self.fresh(api) as (session, _):
                handle = preview.real_play(session, channel, 'sub', callback=callback, max_seconds=5, idle_seconds=4, retain_bytes=0)
                try:
                    time.sleep(3)
                finally:
                    handle.stop()
                outcome.update(opened=True, received_bytes=counted['bytes'], chunks=counted['chunks'],
                               imkh_header=handle.header is not None, state=handle.state, heartbeats=handle.heartbeats)
        except Exception as error:
            outcome.update(opened=False, error_class=_native_class(error))
        outcome['guard_refused'] = sorted({hex(c) for log in self.guard.since(mark) for c in log['refused']})
        self.pause()
        return outcome


# ------------------------------------------------------------------ summary for the repository
LABELS = {'equal': 'verified', 'both_unsupported': 'not_supported_same_sdk_error', 'both_no_reply': 'no_reply_both',
          'both_same_sdk_error': 'same_sdk_error', 'both_refused_same_status': 'refused_same_status',
          'native_refused_locally': 'native_refused_locally', 'unverified': 'unverified',
          'unverified_sdk_held': 'sdk_request_held', 'unverified_sdk_local': 'sdk_refused_locally'}
LABEL_ORDER = ('not_supported_same_sdk_error', 'same_sdk_error', 'refused_same_status', 'no_reply_both',
               'native_refused_locally', 'sdk_request_held', 'sdk_refused_locally', 'unverified')
MODEL_ORDER = ('C6N', 'H8c', 'C90', 'other')
NOT_COMPARED = ('unverified', 'sdk_request_held', 'sdk_refused_locally')
# Functions exercised through other checks (same SDK call behind them).
DERIVED = {'NET_DVR_FindNextFile_V30': ('camera_native_playback_session.FileFinder.next', ('NET_DVR_FindFile_V30',)),
           'NET_DVR_FindNextFile_V40': ('camera_native_playback_session.FileFinder.next', ('NET_DVR_FindFile_V40',)),
           'NET_DVR_FindClose_V30': ('camera_native_playback_session.FileFinder.close', ('NET_DVR_FindFile_V30', 'NET_DVR_FindFile_V40')),
           'NET_DVR_FindNextLog_V30': ('camera_native_fn_logs.LogSearch.next', ('NET_DVR_FindDVRLog_V30',)),
           'NET_DVR_FindNextLog': ('camera_native_fn_logs.LogSearch.next', ('NET_DVR_FindDVRLog',)),
           'NET_DVR_FindNextLog_V50': ('camera_native_fn_logs.LogSearch.next', ('NET_DVR_FindDVRLog_V50',)),
           'NET_DVR_FindLogClose_V30': ('camera_native_fn_logs.LogSearch.close', ('NET_DVR_FindDVRLog_V30', 'NET_DVR_FindDVRLog_V50')),
           'NET_DVR_FindLogClose': ('camera_native_fn_logs.LogSearch.close', ('NET_DVR_FindDVRLog',))}
DVR_CONFIG = 'NET_DVR_GetDVRConfig'


def normalized(result):
    """Verdict with the SDK-side cases that compared nothing split out (reports written
    before that rule existed carry mismatch_failure / mismatch_class for them)."""
    verdict = result['verdict']; sdk = result.get('sdk', {})
    if verdict.startswith('mismatch') and sdk.get('sent_to_camera') is False and (not sdk.get('ok') or sdk.get('held_words')):
        return 'unverified_sdk_held' if sdk.get('held_words') else 'unverified_sdk_local'
    return verdict


def label_of(verdict):
    return 'mismatch' if verdict.startswith('mismatch') else LABELS.get(verdict, verdict)


def combine(labels):
    """One outcome per model from the outcomes of its checks (lenses, variants)."""
    labels = set(labels)
    if 'mismatch' in labels:
        return 'mismatch'
    if 'verified' in labels:
        return 'verified'
    return next((label for label in LABEL_ORDER if label in labels), sorted(labels)[0] if labels else 'unverified')


def detail_of(result):
    """Shape-only description of a difference: sizes, offsets, statuses, counts."""
    out = {'verdict': result['verdict']}
    for key in ('sdk_view', 'wire_reply'):
        view = result.get(key) or {}
        if view.get('equal') is False:
            out[key] = {k: view[k] for k in ('length_native', 'length_sdk', 'size', 'diff_offsets', 'diff_count') if k in view}
    for key in ('list', 'search', 'jpeg'):
        if key in result:
            out[key] = result[key]
    if 'decoded_equal' in result:
        out['decoded_equal'] = result['decoded_equal']
    for side in ('native', 'sdk'):
        out[side] = {k: v for k, v in result.get(side, {}).items()
                     if k in ('ok', 'class', 'error', 'wire_status', 'wire_body_bytes', 'item_status')}
    return out


def describe(detail):
    view = detail.get('sdk_view') or detail.get('wire_reply') or {}
    if 'length_native' in view:
        return 'length native %s / SDK %s' % (view['length_native'], view['length_sdk'])
    if view.get('diff_offsets'):
        return 'offsets %s of %s bytes' % (','.join(view['diff_offsets']), view.get('size'))
    if 'list' in detail:
        item = detail['list']
        return 'entries native %d / SDK %d, final %s / %s' % (item['native_count'], item['sdk_count'], item['final_native'], item['final_sdk'])
    if detail['verdict'] == 'mismatch_class':
        return 'native %s / SDK %s' % (detail['native'].get('class') or 'ok',
                                       'ok' if detail['sdk'].get('ok') else 'error %s' % detail['sdk'].get('error'))
    return detail['verdict']


def latest_reports(folder):
    """One report per camera: its finished runs under the folder, merged check by check in
    run order (a later --only rerun replaces the same labels; camera-level fields come from
    the run with the most checks)."""
    runs = {}
    for path in sorted(Path(folder).rglob('physical_read_report_*.json')):
        report = json.loads(path.read_text(encoding='utf-8'))
        if report.get('result') == 'done':
            runs.setdefault(report.get('camera') or path.name, []).append(report)
    merged = []
    for key in sorted(runs):
        ordered = sorted(runs[key], key=lambda r: r.get('finished', ''))
        base = dict(max(ordered, key=lambda r: len(r.get('results', []))))
        results = {}
        for report in ordered:
            for result in report.get('results', []):
                results[result['label']] = result
        base['results'] = list(results.values()); base['runs'] = len(ordered)
        merged.append(base)
    return merged


def _dates(text):
    return set(re.findall(r'20\d\d-\d\d-\d\d', text or ''))


def coverage_entry(name, kind, module, support, dates, mismatches):
    models = [m for m in MODEL_ORDER if m in support] + sorted(m for m in support if m not in MODEL_ORDER)
    support = {m: support[m] for m in models}
    when = ', '.join(sorted(dates))
    entry = {'name': name, 'kind': kind, 'module': module, 'camera_support': support}
    verified = [m for m in models if support[m] == 'verified']
    outcomes = ', '.join('%s %s' % (m, support[m]) for m in models)
    if verified and 'mismatch' not in support.values():
        entry['status'] = 'physically_verified'
        entry['evidence'] = ('Native read equal to the original SDK read on real %s (read-only check %s, tools/physical_read_check.py).'
                             % (', '.join(verified), when))
        return entry
    entry['status'] = 'not_done'
    entry['evidence'] = 'Physical reads %s: %s.' % (when, outcomes)
    if mismatches:
        entry['blocker'] = 'Native read differs from the SDK read: ' + '; '.join(mismatches[:4]) + '.'
    elif any(v in ('unverified', 'native_refused_locally', 'sdk_request_held', 'sdk_refused_locally') for v in support.values()):
        entry['blocker'] = 'Not compared on every camera; outcomes: %s.' % outcomes
    else:
        entry['blocker'] = 'No camera of the owner returns data for this read; outcomes: %s.' % outcomes
    return entry


def summarize(args):
    reports = latest_reports(args.captures)
    inventory = json.loads((ROOT / 'docs' / 'sdk-api-inventory.json').read_text(encoding='utf-8'))
    known = {item['name'] for item in inventory['functions']} | {item['name'] for item in inventory['configuration_commands']}
    audit = {'date': args.date, 'tool': 'tools/physical_read_check.py',
             'scope': 'read-only physical comparison native vs original SDK, owner go-ahead; no writes, no control commands',
             'raw_data': 'kept outside the repository', 'models': {},
             'notes': ['Outcomes: verified = native equal to the SDK; not_supported_same_sdk_error = wire status 13 and SDK error 23 '
                       'on both paths, no data compared; no_reply_both = neither request answered; same_sdk_error = same SDK error on '
                       'the same camera reply; mismatch* = native and SDK differ (detail: sizes, offsets, statuses only).',
                       'Not recorded: camera names, addresses, credentials, serials, MACs, configuration values, raw bytes.',
                       'Secret-bearing reads are compared in memory only; their raw replies are never saved.']}
    per_name = {}
    for report in reports:
        label = report['camera_family']
        target = audit['models'].setdefault(label, {'cameras': 0, 'lenses_checked': 0, 'checks': []})
        target['cameras'] += 1; target['lenses_checked'] = max(target['lenses_checked'], report.get('lenses_checked') or 0)
        target['planned_checks'] = report.get('planned_checks')
        target['login'] = {'sdk': report.get('sdk_login', {}).get('ok'), 'native': report.get('native_login', {}).get('ok'),
                           'lens_count_equal': report.get('lens_count_equal')}
        if 'preview_open' in report:
            target['preview_open'] = bool(report['preview_open'].get('opened'))
        for result in report.get('results', []):
            result = dict(result, verdict=normalized(result))
            item = {'check': result['label'], 'name': result['name'], 'verdict': result['verdict'],
                    'diff_offsets': (result.get('sdk_view') or result.get('wire_reply') or {}).get('diff_offsets')}
            if result['verdict'].startswith('mismatch'):
                item['detail'] = detail_of(result)
            target['checks'].append(item)
            entry = per_name.setdefault(result['name'], {'kind': result['kind'], 'module': result['module'], 'labels': {}, 'mismatches': []})
            entry['labels'].setdefault(label, []).append(label_of(result['verdict']))
            if result['verdict'].startswith('mismatch'):
                entry['mismatches'].append('%s %s: %s' % (label, result['label'], describe(item['detail'])))
    for label, target in audit['models'].items():
        verdicts = [c['verdict'] for c in target['checks']]
        target['verdict_counts'] = {v: verdicts.count(v) for v in sorted(set(verdicts))}
    # Derived functions: the per-model outcome of the checks that exercise them.
    sources = dict(DERIVED)
    sources[DVR_CONFIG] = ('camera_native_config.get_config / camera_native_maintenance_config.read / '
                           'camera_native_ptz_config.read / camera_native_bulk_config.read',
                           tuple(n for n, e in per_name.items() if e['kind'] == 'command'
                                 and 'GetDeviceConfig' not in e['module'] and 'GetSTDConfig' not in e['module']))
    for name, (module, names) in sources.items():
        items = [per_name[n] for n in names if n in per_name]
        if not items:
            continue
        labels = {}
        for item in items:
            for model, values in item['labels'].items():
                labels.setdefault(model, []).extend(values)
        # A derived call is verified on a model when one of its exercising reads is equal there.
        labels = {m: ['verified'] if 'verified' in v else v for m, v in labels.items()}
        mismatches = [] if any('verified' in v for v in labels.values()) else [m for i in items for m in i['mismatches']]
        per_name[name] = {'kind': 'function', 'module': module, 'labels': labels, 'mismatches': mismatches}
    previous = {}
    if Path(args.coverage).exists():
        previous = {item['name']: item for item in json.loads(Path(args.coverage).read_text(encoding='utf-8'))}
    coverage = {}
    for name in sorted(set(per_name) | set(previous)):
        old = previous.get(name)
        if name not in per_name:
            coverage[name] = old  # not measured in this run: the earlier outcome stays
            continue
        if name not in known:
            continue
        item = per_name[name]
        support = {model: combine(values) for model, values in item['labels'].items()}
        dates = {args.date}
        if old:
            for model, value in (old.get('camera_support') or {}).items():
                # An earlier outcome is kept only where this run compared nothing on that model.
                if support.get(model, 'unverified') in NOT_COMPARED and value not in NOT_COMPARED:
                    support[model] = value; dates |= _dates(old.get('evidence'))
        coverage[name] = coverage_entry(name, item['kind'], item['module'], support, dates, item['mismatches'])
    ordered = sorted(coverage.values(), key=lambda e: (e['kind'] != 'command', e['name']))
    counts = {label: target['verdict_counts'] for label, target in audit['models'].items()}
    audit['coverage_counts'] = {s: sum(1 for e in ordered if e['status'] == s) for s in sorted({e['status'] for e in ordered})}
    Path(args.audit).write_text(json.dumps(audit, indent=1, ensure_ascii=False) + '\n', encoding='utf-8', newline='\n')
    Path(args.coverage).write_text(json.dumps(ordered, indent=1, ensure_ascii=False) + '\n', encoding='utf-8', newline='\n')
    print(json.dumps(counts)); print(json.dumps(audit['coverage_counts']))
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split('\n')[0])
    parser.add_argument('action', choices=('run', 'summarize'))
    parser.add_argument('--ini'); parser.add_argument('--camera'); parser.add_argument('--sdk-dir')
    parser.add_argument('--captures', required=True)
    parser.add_argument('--lens2', action='store_true'); parser.add_argument('--preview', action='store_true')
    parser.add_argument('--pause', type=float, default=1.0); parser.add_argument('--only')
    parser.add_argument('--resume', action='store_true', help='continue an interrupted run of the same day')
    parser.add_argument('--date'); parser.add_argument('--audit'); parser.add_argument('--coverage')
    args = parser.parse_args(argv)
    if Path(args.captures).resolve() == ROOT or ROOT in Path(args.captures).resolve().parents:
        parser.error('captures inside the repository: use an external folder')
    if args.action == 'summarize':
        if not (args.date and args.audit and args.coverage):
            parser.error('summarize needs --date, --audit and --coverage')
        return summarize(args)
    if not (args.ini and args.camera and args.sdk_dir):
        parser.error('run needs --ini, --camera and --sdk-dir')
    if args.pause < 1.0:
        parser.error('pause below 1 s refused')
    name, row = load_row(args.ini, args.camera)
    lib, reference = sdk_library(args.sdk_dir)
    runner = Runner(args, name, row, lib, reference)
    report = runner.run()
    report['camera'] = name  # outside the repository only
    path = runner.captures / ('physical_read_report_%s_%s.json' % (name, datetime.now().strftime('%H%M%S')))
    path.write_text(json.dumps(report, indent=1, sort_keys=True, default=str), encoding='utf-8')
    print('report:', path.name, 'result:', report.get('result'))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
