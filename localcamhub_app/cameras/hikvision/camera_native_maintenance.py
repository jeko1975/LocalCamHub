# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Private native maintenance candidate (maintenance family of tools/sdk_families.py).

Never selected by production HTTP or the worker; it does not load the vendor SDK.
What is here, and on which evidence:

* Time GET (SDK 118, wire 0x20500): the 24-byte reply of six network-order words
  already read in production by camera_native.Session.clock. Decoded fail-closed.
* Time SET (SDK 119): wire 0x20501 with the 24-byte inverse of that GET; command,
  family, header bytes 30:32 and body were captured from the original SDK on the
  loopback bench (tools/maintenance_sdk_capture.py, 2026-11-27) and are compared by
  the tests. Clock writes are destructive-class for the owner: ``set_time`` refuses
  unless ``_allow_destructive=True``. Physical effect on a camera is unverified.
* NTP, work state, disks, device information and Wi-Fi reads are delegated to the
  existing candidates (camera_native_network/_diagnostics/_wifi). ``set_ntp`` puts
  the existing single-attempt NTP save behind ``_allow_destructive=True``.
  Generic GET/SET of the family: camera_native_maintenance_config.
* User list (SDK 1006, wire 0x110030): ``users()`` refuses BEFORE sending (the reply
  carries passwords). ``users_from_sdk_view`` decodes the SDK's NET_DVR_USER_V30
  structure (e.g. from camera_native_maintenance_config.read with the secret opt-in);
  passwords are never sliced, decoded or returned.
* Controls (reboot, shutdown, restore, save, format, DVR record start/stop): wire
  commands and tails captured from the original SDK on the loopback bench
  (``MEASURED_CONTROL_WIRE``), one guarded single-attempt sender. They were only
  ever sent to loopback fake peers; physical behaviour is unverified.
* ``LOCAL_CONTRACT``: the SDK's own local argument checks (invalid user id or
  handle) for every maintenance function, measured on 2026-11-27 without login or
  socket by tools/maintenance_sdk_capture.py local and compared by the tests.

No SET/control is ever retried. Only the exact positive ACK (status 1, no payload)
counts as accepted; every other completion is "uncertain: re-read before retrying".
No SDK error number is attached to a wire status: none has been measured.
"""
import hashlib
import struct
from datetime import datetime
from localcamhub_app.cameras.hikvision import camera_native as native
from localcamhub_app.cameras.hikvision import camera_native_diagnostics as diagnostics
from localcamhub_app.cameras.hikvision import camera_native_network as network
from localcamhub_app.cameras.sd_recordings import RecordingError

FAMILY = 0x63000000
SDK_COMPARED = True  # request serialization only (loopback capture), not physical behaviour

SDK_GET_TIMECFG = 118
SDK_SET_TIMECFG = 119
TIME_GET = 0x20500
TIME_SET = 0x20501  # measured: SDK SET 119 request on the loopback bench
TIME_SIZE = 24
TIME_YEARS = range(2000, 2038)  # local policy: 32-bit device clocks, not an SDK limit

SDK_GET_USERCFG_V30 = 1006
USER_GET = 0x110030
USER_COUNT = 32
USER_SDK_ENTRY = 792
USER_SDK_SIZE = 4 + USER_COUNT * USER_SDK_ENTRY
CHANNEL_RIGHTS = ('net_preview', 'local_playback', 'net_playback', 'local_record', 'net_record',
                  'local_ptz', 'net_ptz', 'local_backup')

# SDK local error numbers measured with no login and no socket (fixture below).
SDK_ORDER_ERROR = 12
SDK_PARAMETER_ERROR = 17
SDK_USER_NOT_EXIST = 47
SDK_BUFFER_SMALL = 43
WORK_STATE_V30_SIZE = 11704  # NET_DVR_WORKSTATE_V30 wire size (six client slots per channel)


class MaintenanceError(RecordingError):
    """``outcome`` says what reached the device: not_sent, uncertain, acknowledged."""
    def __init__(self, message, *, outcome='not_sent', sdk_error=None):
        super().__init__(message)
        self.outcome = outcome
        self.sdk_error = sdk_error


class NotMeasured(MaintenanceError):
    """The wire form needed is not measured: refused before any I/O."""


class CommandNotSent(MaintenanceError):
    """The connection failed before the request left: the device was not changed by us."""


class CommandUncertain(MaintenanceError):
    """The request may have been applied. Re-read before any further attempt."""
    def __init__(self, message):
        super().__init__(message, outcome='uncertain')


class OptInRequired(PermissionError):
    """The private opt-in keyword was not exactly True."""


def _require(flag, keyword):
    if flag is not True:
        raise OptInRequired('Operazione protetta: serve %s=True esplicito.' % keyword)


def revision(raw):
    return hashlib.sha256(bytes(raw)).hexdigest()


# ---------------------------------------------------------------- time (118/119)

def decode_time(raw):
    """Wire time reply -> naive device-local datetime. Fails closed."""
    if type(raw) not in (bytes, bytearray) or len(raw) != TIME_SIZE:
        raise MaintenanceError('Formato dell\'ora non verificato.')
    try:
        return datetime(*struct.unpack('!6I', raw))
    except (ValueError, OverflowError):
        raise MaintenanceError('Ora della telecamera non valida.') from None


def encode_time(value):
    """Naive device-local datetime -> 24 wire bytes (inverse of decode_time)."""
    if type(value) is not datetime or value.tzinfo is not None or value.microsecond:
        raise ValueError('Usare un datetime locale senza fuso e senza microsecondi.')
    if value.year not in TIME_YEARS:
        raise ValueError('Anno fuori dall\'intervallo ammesso.')
    return native.packed_time(value)


def time_sdk_view(raw):
    """The NET_DVR_TIME structure the SDK returns: same six words, little-endian."""
    decode_time(raw)
    return struct.pack('<6I', *struct.unpack('!6I', bytes(raw)))


def time_from_sdk_view(abi):
    if type(abi) is not bytes or len(abi) != TIME_SIZE:
        raise ValueError('Struttura NET_DVR_TIME di 24 byte richiesta.')
    return encode_time(datetime(*struct.unpack('<6I', abi)))


def time_set_request(device, value):
    """Full SET request for an authenticated session. Pure apart from device.command."""
    return device.command(TIME_SET, encode_time(value))


# ---------------------------------------------------------------- users (1006)

def _text(raw):
    value = bytes(raw).split(b'\0', 1)[0]
    if any(c < 32 or c > 126 for c in value):
        raise MaintenanceError('Nome utente non verificato.')
    return value.decode('ascii')


def users_from_sdk_view(abi, *, include_addresses=False):
    """Decode the SDK's NET_DVR_USER_V30 output (25,348 bytes, little-endian).

    Layout: official NET_DVR_USER_V30 / pyEzvizApi HCNETSDK_USER_CFG_V30_* sizes.
    Bytes 32..48 of each entry are the password: they are never read. Addresses and
    MAC are omitted unless explicitly requested by a private caller.
    """
    if type(include_addresses) is not bool:
        raise ValueError('Scelta degli indirizzi non valida.')
    if type(abi) is not bytes or len(abi) != USER_SDK_SIZE or struct.unpack_from('<I', abi)[0] != USER_SDK_SIZE:
        raise MaintenanceError('Formato utenti non verificato.')
    users = []
    for slot in range(USER_COUNT):
        base = 4 + slot * USER_SDK_ENTRY
        name = _text(abi[base:base + 32])
        if not name:
            continue
        rights = {'local': [i + 1 for i, v in enumerate(abi[base + 48:base + 80]) if v],
                  'remote': [i + 1 for i, v in enumerate(abi[base + 80:base + 112]) if v]}
        for index, key in enumerate(CHANNEL_RIGHTS):
            start = base + 112 + index * 64
            rights[key] = [i + 1 for i, v in enumerate(abi[start:start + 64]) if v]
        entry = {'slot': slot, 'username': name, 'priority_code': abi[base + 774], 'rights': rights}
        if include_addresses:
            ipv4 = abi[base + 624:base + 640].split(b'\0', 1)[0]
            entry['address'] = {'ipv4': ipv4.decode('ascii', 'replace'),
                                'ipv6': abi[base + 640:base + 768].split(b'\0', 1)[0].decode('ascii', 'replace')}
            entry['mac'] = ':'.join('%02x' % v for v in abi[base + 768:base + 774])
        users.append(entry)
    return {'users': users, 'redacted_sections': ['passwords'] + ([] if include_addresses else ['addresses', 'mac']),
            'unmapped_sections': ['reserved_bytes']}


# ---------------------------------------------------------------- controls

CONTROLS = {
    'reboot': {'sdk': 'NET_DVR_RebootDVR', 'opt_in': '_allow_destructive', 'arguments': ()},
    'shutdown': {'sdk': 'NET_DVR_ShutDownDVR', 'opt_in': '_allow_destructive', 'arguments': ()},
    'restore_config': {'sdk': 'NET_DVR_RestoreConfig', 'opt_in': '_allow_destructive', 'arguments': ()},
    'save_config': {'sdk': 'NET_DVR_SaveConfig', 'opt_in': '_allow_destructive', 'arguments': ()},
    'format_disk': {'sdk': 'NET_DVR_FormatDisk', 'opt_in': '_allow_destructive', 'arguments': ('disk',)},
    'dvr_record_start': {'sdk': 'NET_DVR_StartDVRRecord', 'opt_in': '_allow_write', 'arguments': ('channel', 'record_type')},
    'dvr_record_stop': {'sdk': 'NET_DVR_StopDVRRecord', 'opt_in': '_allow_write', 'arguments': ('channel',)},
}
# name -> (wire command, header family). Filled ONLY from a reviewed SDK capture
# (tools/maintenance_sdk_capture.py capture + compare), measured on 2026-11-27.
MEASURED_CONTROL_WIRE = {
    'restore_config': (0x30700, FAMILY), 'save_config': (0x30800, FAMILY), 'reboot': (0x30900, FAMILY),
    'shutdown': (0x30a00, FAMILY), 'format_disk': (0x30c00, FAMILY),
    'dvr_record_start': (0x30d00, FAMILY), 'dvr_record_stop': (0x30d01, FAMILY),
}
# What the capture script asks the SDK to do against the loopback fake peer.
CONTROL_CAPTURE_CALLS = {'reboot': ('NET_DVR_RebootDVR',), 'shutdown': ('NET_DVR_ShutDownDVR',),
                         'restore_config': ('NET_DVR_RestoreConfig',), 'save_config': ('NET_DVR_SaveConfig',),
                         'format_disk': ('NET_DVR_FormatDisk', 0), 'dvr_record_start': ('NET_DVR_StartDVRRecord', 1, 0),
                         'dvr_record_stop': ('NET_DVR_StopDVRRecord', 1)}


def control_tail(name, **arguments):
    """Request tail: BE32 words in the SDK argument order (equal to the SDK capture).

    Argumentless controls have an empty tail. Validation is a local policy.
    """
    spec = CONTROLS.get(name)
    if spec is None:
        raise ValueError('Comando di manutenzione sconosciuto.')
    if set(arguments) != set(spec['arguments']):
        raise ValueError('Argomenti del comando non validi.')
    words = []
    for key in spec['arguments']:
        value = arguments[key]
        limits = {'channel': (1, 64), 'record_type': (0, 255), 'disk': (0, 32)}[key]
        if type(value) is not int or not limits[0] <= value <= limits[1]:
            raise ValueError('Valore non valido per %s.' % key)
        words.append(value)
    return struct.pack('!%dI' % len(words), *words)


def control_request(device, name, **arguments):
    """Full request; raises NotMeasured while the wire command is unknown."""
    tail = control_tail(name, **arguments)
    measured = MEASURED_CONTROL_WIRE.get(name)
    if measured is None:
        raise NotMeasured('Comando %s non ancora misurato sull\'SDK: nessun invio.' % name)
    command, family = measured
    packet = device.command(command, tail)
    return packet[:4] + struct.pack('!I', family) + packet[8:]


def _send_once(device, packet):
    """Exactly one request on a fresh connection; never retried."""
    stage = 'connect'
    try:
        with device.wire() as wire:
            stage = 'send'
            wire.send(packet)
            stage = 'reply'
            return wire.frame()
    except native.NativeError:
        if stage == 'connect':
            raise CommandNotSent('Collegamento non riuscito: nessun comando inviato.') from None
        raise CommandUncertain('Esito del comando incerto: rileggere prima di riprovare.') from None


def _acknowledged(reply):
    _family, status, _command, body = reply
    if status != 1 or body:
        raise CommandUncertain('Conferma non misurata: rileggere prima di riprovare.')


def _control(device, name, arguments):
    packet = control_request(device, name, **arguments)
    _acknowledged(_send_once(device, packet))
    return {'command': name, 'acknowledged': True, 'device_state_verified': False}


def reboot(device, *, _allow_destructive=False):
    _require(_allow_destructive, '_allow_destructive')
    return _control(device, 'reboot', {})


def shutdown(device, *, _allow_destructive=False):
    _require(_allow_destructive, '_allow_destructive')
    return _control(device, 'shutdown', {})


def restore_config(device, *, _allow_destructive=False):
    _require(_allow_destructive, '_allow_destructive')
    return _control(device, 'restore_config', {})


def save_config(device, *, _allow_destructive=False):
    _require(_allow_destructive, '_allow_destructive')
    return _control(device, 'save_config', {})


def format_disk(device, disk, *, _allow_destructive=False):
    """Acknowledgement only: the SDK's format progress channel is not modelled."""
    _require(_allow_destructive, '_allow_destructive')
    return _control(device, 'format_disk', {'disk': disk})


def start_dvr_record(device, channel, record_type=0, *, _allow_write=False):
    _require(_allow_write, '_allow_write')
    return _control(device, 'dvr_record_start', {'channel': channel, 'record_type': record_type})


def stop_dvr_record(device, channel, *, _allow_write=False):
    _require(_allow_write, '_allow_write')
    return _control(device, 'dvr_record_stop', {'channel': channel})


# ---------------------------------------------------------------- SDK local checks

USER = 'user'        # first argument is a login user id
HANDLE = 'handle'    # first argument is a handle returned by a Start/Find call
SILENT = 'silent'    # handle; fails without changing NET_DVR_GetLastError
PARAMETER = 'param'  # SDK answered 17 for every value tried (-1, 0, 7)
# name -> (first-argument kind, return value on local failure, first output word on failure)
LOCAL_CONTRACT = {
    'NET_DVR_AdapterUpgrade': (USER, -1, 0), 'NET_DVR_CloseFormatHandle': (SILENT, 0, 0),
    'NET_DVR_CloseUpgradeHandle': (SILENT, 0, 0), 'NET_DVR_CloseUploadHandle': (SILENT, 0, 0),
    'NET_DVR_DownloadControl': (HANDLE, 0, 0), 'NET_DVR_DownloadLogo': (USER, 0, 0),
    'NET_DVR_FindDVRLog': (USER, -1, 0), 'NET_DVR_FindDVRLog_Matrix': (USER, -1, 0),
    'NET_DVR_FindDVRLog_V30': (USER, -1, 0), 'NET_DVR_FindDVRLog_V50': (USER, -1, 0),
    'NET_DVR_FindLogClose': (SILENT, 0, 0), 'NET_DVR_FindLogClose_V30': (SILENT, 0, 0),
    'NET_DVR_FindNextLog': (HANDLE, -1, 0), 'NET_DVR_FindNextLog_MATRIX': (HANDLE, -1, 0),
    'NET_DVR_FindNextLog_V30': (HANDLE, -1, 0), 'NET_DVR_FindNextLog_V50': (HANDLE, -1, 0),
    'NET_DVR_FormatDisk': (USER, -1, 0), 'NET_DVR_FormatDisk_V50': (USER, -1, 0),
    'NET_DVR_GetConfigFile': (USER, 0, 0), 'NET_DVR_GetConfigFile_EX': (USER, 0, 0),
    'NET_DVR_GetConfigFile_V30': (USER, 0, 0), 'NET_DVR_GetDVRWorkState': (USER, 0, 0),
    'NET_DVR_GetDVRWorkState_V30': (USER, 0, 0), 'NET_DVR_GetDownloadFileProgress': (HANDLE, -1, 0),
    'NET_DVR_GetDownloadFileState': (HANDLE, -1, 0), 'NET_DVR_GetDownloadState': (HANDLE, -1, 0),
    'NET_DVR_GetDownloadStateInfo': (HANDLE, 0, 0), 'NET_DVR_GetEmailTestProgress': (HANDLE, 0, 0),
    'NET_DVR_GetFormatProgress': (HANDLE, 0, 0), 'NET_DVR_GetSadpInfoList': (USER, 0, 0),
    'NET_DVR_GetUpgradeProgress': (HANDLE, -1, 0), 'NET_DVR_GetUpgradeState': (HANDLE, -1, 0),
    'NET_DVR_GetUpgradeStep': (HANDLE, -1, -1), 'NET_DVR_GetUploadFileProgress': (HANDLE, -1, 0),
    'NET_DVR_GetUploadFileState': (HANDLE, -1, 0), 'NET_DVR_GetUploadResult': (HANDLE, 0, 0),
    'NET_DVR_GetUploadState': (HANDLE, -1, 0), 'NET_DVR_LogoSwitch': (USER, 0, 0),
    'NET_DVR_OpticalUpgrade': (USER, -1, 0), 'NET_DVR_RebootDVR': (USER, 0, 0),
    'NET_DVR_RestoreConfig': (USER, 0, 0), 'NET_DVR_SaveConfig': (USER, 0, 0),
    'NET_DVR_SetConfigFile': (USER, 0, 0), 'NET_DVR_SetConfigFile_EX': (USER, 0, 0),
    'NET_DVR_ShutDownDVR': (USER, 0, 0), 'NET_DVR_StartDVRRecord': (USER, 0, 0),
    'NET_DVR_StartDownload': (USER, -1, 0), 'NET_DVR_StartDownloadFile': (USER, -1, 0),
    'NET_DVR_StartEmailTest': (USER, -1, 0), 'NET_DVR_StartGetDevState': (USER, -1, 0),
    'NET_DVR_StartManualRecord': (USER, 0, 0), 'NET_DVR_StartNetworkFlowTest': (USER, -1, 0),
    'NET_DVR_StartUpgrade': (USER, -1, 0), 'NET_DVR_StartUploadFile': (USER, -1, 0),
    'NET_DVR_StopDVRRecord': (USER, 0, 0), 'NET_DVR_StopDownload': (SILENT, 0, 0),
    'NET_DVR_StopDownloadFile': (SILENT, 0, 0), 'NET_DVR_StopEmailTest': (SILENT, 0, 0),
    'NET_DVR_StopGetDevState': (HANDLE, 0, 0), 'NET_DVR_StopManualRecord': (USER, 0, 0),
    'NET_DVR_StopNetworkFlowTest': (SILENT, 0, 0), 'NET_DVR_StopUpgrade': (PARAMETER, 0, 0),
    'NET_DVR_StopUploadFile': (SILENT, 0, 0), 'NET_DVR_UpdateSadpInfo': (USER, 0, 0),
    'NET_DVR_Upgrade': (USER, -1, 0), 'NET_DVR_Upgrade_V40': (USER, -1, 0),
    'NET_DVR_Upgrade_V50': (USER, -1, 0), 'NET_DVR_UploadClose': (SILENT, 0, 0),
    'NET_DVR_UploadFile': (USER, -1, 0), 'NET_DVR_UploadFile_V40': (USER, -1, 0),
    'NET_DVR_UploadLogo': (USER, 0, 0), 'NET_DVR_UploadLogo_NEW': (USER, 0, 0),
    'NET_DVR_UploadSend': (HANDLE, -1, 0),
}

# Not probed by the local capture: the first argument is not an integer id.
LOCAL_NOT_PROBED = {
    'NET_DVR_StartGetDevState': 'first argument is a structure pointer; an integer -1 crashed the SDK (access violation)',
}


class LocalRegistry:
    """Native counterpart of the SDK's local user-id/handle bookkeeping.

    ``sessions`` maps user ids to authenticated native sessions; ``handles`` maps
    handle numbers to (function family, state). Nothing here performs I/O.
    """
    def __init__(self):
        self.sessions = {}
        self.handles = {}

    def check(self, name, first):
        """Return None when the first argument is acceptable, else the SDK-shaped failure."""
        kind, failure, output = LOCAL_CONTRACT[name]
        if type(first) is not int:
            raise TypeError('Argomento intero richiesto.')
        if kind == USER:
            if first < 0:
                error = SDK_PARAMETER_ERROR
            elif first not in self.sessions:
                error = SDK_USER_NOT_EXIST
            else:
                return None
        elif kind in (HANDLE, SILENT):
            if first in self.handles:
                return None
            error = SDK_ORDER_ERROR if kind == HANDLE else 'unchanged'
        else:
            # Measured 17 for every value; no handle of this kind can exist natively.
            error = SDK_PARAMETER_ERROR
        return {'return': failure, 'error': error, 'first_output_word_le': output}


# ---------------------------------------------------------------- facade

class Maintenance:
    """Authenticated native session wrapper. Reads are GET-only; writes opt-in."""
    def __init__(self, device):
        self.device = device

    def _get(self, command, tail=b''):
        with self.device.wire() as wire:
            wire.send(self.device.command(command, tail))
            _family, status, _command, data = wire.frame()
        if status != 1:
            raise MaintenanceError('Lettura di manutenzione non confermata dalla telecamera.')
        return data

    def time(self):
        raw = self._get(TIME_GET)
        return {'local_time': decode_time(raw).isoformat(), 'revision': revision(raw)}

    def set_time(self, value, *, _allow_destructive=False):
        """One SET with the derived command; re-read and report the difference."""
        _require(_allow_destructive, '_allow_destructive')
        packet = time_set_request(self.device, value)
        _acknowledged(_send_once(self.device, packet))
        try:
            actual = decode_time(self._get(TIME_GET))
        except (native.NativeError, RecordingError):
            raise MaintenanceError('Ora inviata e confermata: rilettura non riuscita.', outcome='acknowledged') from None
        return {'requested': value.isoformat(), 'device_time': actual.isoformat(),
                'difference_seconds': (actual - value).total_seconds(), 'sdk_compared': SDK_COMPARED}

    def ntp(self):
        return network.Network(self.device).ntp()

    def set_ntp(self, expected_revision, changes, *, _allow_destructive=False):
        _require(_allow_destructive, '_allow_destructive')
        return network.Network(self.device).save_ntp(expected_revision, changes)

    def users(self, *, include_addresses=False):
        """User summary; passwords never leave this function. Needs a verified GET 1006 layout."""
        if type(include_addresses) is not bool:
            raise ValueError('Scelta degli indirizzi non valida.')
        from localcamhub_app.cameras.hikvision import camera_native_maintenance_config as config
        # Refuse before sending: the reply carries passwords and its layout is not verified.
        if SDK_GET_USERCFG_V30 not in config.GETS:
            raise NotMeasured("Formato utenti non verificato sull'SDK: nessuna lettura inviata.")
        abi = config.read(self.device, SDK_GET_USERCFG_V30, 0, _allow_secret_bytes=True)
        return users_from_sdk_view(abi, include_addresses=include_addresses)

    def work_state(self, *, include_client_addresses=False):
        """Full native read: both verified layouts (six or eight client slots per channel)."""
        return diagnostics.Diagnostics(self.device).work_state(include_client_addresses=include_client_addresses)

    def work_state_v30(self, *, include_client_addresses=False):
        """NET_DVR_GetDVRWorkState_V30 outcome. The SDK structure has six client slots per
        channel: on the eight-slot reply (14,776 bytes) the original SDK fails with error 43,
        measured on a real C6N and C90 on 2026-11-27 (a real H8c answered 11,704 bytes and
        both succeeded). The same reply fails here with ``sdk_error`` 43; ``work_state``
        keeps the full read."""
        if type(include_client_addresses) is not bool:
            raise ValueError('Scelta degli indirizzi diagnostici non valida.')
        raw = diagnostics.Diagnostics(self.device)._read(diagnostics.WORK_STATE_GET)
        if len(raw) != WORK_STATE_V30_SIZE:
            raise MaintenanceError('Stato camera oltre la struttura V30 (errore SDK 43).',
                                   outcome='acknowledged', sdk_error=SDK_BUFFER_SMALL)
        return diagnostics.work_state(raw, include_client_addresses=include_client_addresses)

    def disks(self):
        return diagnostics.Diagnostics(self.device).disks()

    def device_info(self):
        return diagnostics.Diagnostics(self.device).device_info()

    def wifi(self):
        return diagnostics.Diagnostics(self.device).wifi()
