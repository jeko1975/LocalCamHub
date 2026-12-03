# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Native Python counterpart of the HCNetSDK local runtime functions (no device, no DLL).

The original SDK keeps process-wide state behind NET_DVR_Init/Cleanup: connect and
receive timeouts, reconnect policy, a per-thread last error, local configuration
blocks, a log file and an exception callback. ``Runtime`` reproduces the measured
behaviour of HCNetSDK V6.1.9.4 (test_runtime_sdk_fixtures.json, captured with
tools/runtime_sdk_capture.py against the original DLL, no device involved):

* every runtime call before Init or after Cleanup fails with error 3, a second
  Cleanup fails too; GetSDKVersion returns 0 after Cleanup;
* the timeout and reconnect setters accept every DWORD (also 0 and 0xFFFFFFFF);
  the native sessions clamp the *effective* values to their own safe bounds;
* SetCapturePictureMode and SetNetworkEnvironment accept 0/1 only (error 17);
  SetNetworkEnvironment and GetSDKLocalConfig do not clear an earlier error;
* SetValidIP/SetValidIPv6 accept an index below the local address count only;
* GetSDKLocalCfg types 0..14 and 16..22 return blocks of the measured sizes and
  defaults, every other type fails with error 17 (type 15 included);
* GetSDKAbility writes 12 DWORDs, GetSDKState 21 DWORDs (first: open logins).

Error texts are this project's own words; vendor message texts are deliberately not
copied. The partition of codes the SDK knows / reports as "Unknown Error" is the
measured one (``SDK_UNKNOWN_RANGES``). Nothing here opens a socket.
"""
from __future__ import annotations
import ipaddress
import logging
import logging.handlers
import os
from pathlib import Path
import socket
import struct
import threading

VERSION = 0x00060001          # NET_DVR_GetSDKVersion of V6.1.9.4 (measured)
BUILD_VERSION = 0x06010904    # NET_DVR_GetSDKBuildVersion (measured)

# Error codes used by the native stack (NET_DVR_GetLastError numbering).
NOERROR, PASSWORD_ERROR, NOENOUGHPRI, NOINIT, CHANNEL_ERROR, OVER_MAXLINK = 0, 1, 2, 3, 4, 5
NETWORK_FAIL_CONNECT, NETWORK_SEND_ERROR, NETWORK_RECV_ERROR, NETWORK_RECV_TIMEOUT = 7, 8, 9, 10
NETWORK_ERRORDATA, ORDER_ERROR, OPERNOPERMIT, COMMANDTIMEOUT, PARAMETER_ERROR = 11, 12, 13, 14, 17
NOSUPPORT, BUSY, USERNOTEXIST, IPCHAN_NOTALIVE, NOT_SUPPORT_ABILITY = 23, 24, 47, 83, 1000
USER_LOCKED = 153
UNKNOWN_TEXT = 'Unknown Error'
_OWN_TEXTS = {
    NOERROR: 'No error', PASSWORD_ERROR: 'User name or password error.', NOENOUGHPRI: 'Not enough permission.',
    NOINIT: 'Runtime not initialised.', CHANNEL_ERROR: 'Invalid channel number.', OVER_MAXLINK: 'Too many connections to the device.',
    NETWORK_FAIL_CONNECT: 'Connection to the device failed.', NETWORK_SEND_ERROR: 'Sending to the device failed.',
    NETWORK_RECV_ERROR: 'Receiving from the device failed.', NETWORK_RECV_TIMEOUT: 'Receiving from the device timed out.',
    NETWORK_ERRORDATA: 'Malformed or unexpected data.', ORDER_ERROR: 'Call order error.', OPERNOPERMIT: 'Operation not permitted.',
    COMMANDTIMEOUT: 'Device command timed out.', PARAMETER_ERROR: 'Invalid parameter.', NOSUPPORT: 'Function not supported by the device.',
    BUSY: 'Device busy.', USERNOTEXIST: 'Unknown or closed user session.', IPCHAN_NOTALIVE: 'Channel offline.',
    USER_LOCKED: 'User locked by the device.', NOT_SUPPORT_ABILITY: 'Ability not supported.',
}
# Codes the original SDK answers "Unknown Error" for (measured inside the swept ranges).
SDK_UNKNOWN_RANGES = ((161, 163), (190, 199), (243, 249), (253, 299), (349, 399), (447, 499), (529, 579), (582, 599),
                      (614, 677), (681, 686), (691, 694), (701, 710), (742, 750), (773, 779), (781, 789), (799, 799),
                      (954, 954), (963, 970), (999, 999), (1008, 1050), (1135, 1199), (1505, 1599), (2000, 2099),
                      (3000, 3000), (3016, 3099), (3500, 3500), (3506, 3599), (4000, 4099), (5000, 5000), (5015, 5099),
                      (6000, 6000), (6005, 6099), (7000, 7000), (7009, 7017), (7019, 7099), (8005, 8099), (9000, 9099),
                      (10000, 10099), (11000, 11099), (12000, 12099), (13000, 13099), (14000, 14099), (15000, 15099),
                      (17000, 17099), (20000, 20099), (21000, 21099), (23000, 23099), (25000, 25099))
# Highest code swept by the capture; above it (outside the extra ranges) nothing is claimed.
SDK_SWEPT_RANGES = ((0, 1099),) + tuple((a, b - 1) for a, b in (
    (1100, 1200), (1500, 1600), (2000, 2100), (3000, 3100), (3500, 3600), (4000, 4100), (5000, 5100), (6000, 6100),
    (7000, 7100), (8000, 8100), (9000, 9100), (10000, 10100), (11000, 11100), (12000, 12100), (13000, 13100),
    (14000, 14100), (15000, 15100), (17000, 17100), (20000, 20100), (21000, 21100), (23000, 23100), (25000, 25100)))

# Local configuration blocks (NET_SDK_LOCAL_CFG_TYPE numbering): measured written size
# and default bytes. Names follow the public HCNetSDK enumeration; only sizes and
# defaults are measured. Type 20 holds the certificate folder (a local path).
LOCAL_CFG = {
    0: (4, b''), 1: (0, b''), 2: (12, struct.pack('<3I', 0, 60, 0)), 3: (16, struct.pack('<4I', 5000, 5000, 5000, 5000)),
    4: (1, b''), 5: (1, b''), 6: (128, b''), 7: (1, b''), 8: (5, b''), 9: (1, b''),
    10: (8, struct.pack('<2I', 120000, 1)), 11: (1, b''), 12: (128, b''), 13: (8, b''), 14: (6272, b''),
    16: (256, b''), 17: (256, bytes(11) + b'\x40'), 18: (1, b''), 19: (64, b''), 20: (336, b''), 21: (4, b''), 22: (4, b''),
}
LOCAL_CFG_NAMES = {0: 'TCP_PORT_BIND', 1: 'UDP_PORT_BIND', 2: 'MEM_POOL', 3: 'MODULE_RECV_TIMEOUT', 4: 'ABILITY_PARSE',
                   5: 'TALK_MODE', 6: 'PROTECT_KEY', 7: 'CFG_VERSION', 8: 'RTSP_PARAMS', 9: 'SIMXML_LOGIN', 10: 'CHECK_DEV',
                   11: 'SECURITY', 12: 'EZVIZLIB_PATH', 13: 'CHAR_ENCODE', 14: 'PROXYS', 16: 'STREAM_CALLBACK',
                   17: 'GENERAL', 18: 'PTZ', 19: 'MESSAGE_CALLBACK_V51', 20: 'CERTIFICATION', 21: 'PORT_MULTIPLEX', 22: 'ASYNC'}
LOCAL_CONFIG_SIZE = 512       # NET_DVR_GetSDKLocalConfig block (measured)
SDK_ABILITY = (2048, 4096, 4096, 2048, 512, 512, 512, 512, 512, 512, 0, 10)  # measured GetSDKAbility DWORDs
SDK_STATE_DWORDS = 21
MAX_LOCAL_IPS = 16
LOG_MAX_BYTES = 5 * 1024 ** 2
LOG_BACKUPS = 3
# Effective bounds the native sessions apply to the raw setter values.
CONNECT_BOUNDS_MS = (300, 75000)
RECV_BOUNDS_MS = (1000, 60000)
# Exception callback types (public HCNetSDK EXCEPTION_* numbering) raised by native code.
EXCEPTION_EXCHANGE, EXCEPTION_RECONNECT, EXCEPTION_ALARMRECONNECT = 0x8000, 0x8005, 0x8006
EXCEPTION_RELOGIN, RELOGIN_SUCCESS = 0x8040, 0x8041
_DWORD = 0xFFFFFFFF


def _is_dword(value):
    return type(value) is int and 0 <= value <= _DWORD


def sdk_knows(code):
    """True/False when the code lies in the swept ranges, None when nothing was measured."""
    if type(code) is not int or not any(a <= code <= b for a, b in SDK_SWEPT_RANGES):
        return None
    return not any(a <= code <= b for a, b in SDK_UNKNOWN_RANGES)


def error_message(code):
    """Own text for a NET_DVR error code ("Unknown Error" where the SDK has none)."""
    if code in _OWN_TEXTS:
        return _OWN_TEXTS[code]
    if sdk_knows(code):
        return 'Device or SDK error %d.' % code
    return UNKNOWN_TEXT


def _clamp(value, bounds):
    return min(max(value, bounds[0]), bounds[1])


class Runtime:
    """Process-wide runtime state with the SDK's call semantics (True/False + last error)."""

    def __init__(self):
        self._lock = threading.RLock(); self._local = threading.local(); self._initialised = False
        self._init_cfg = {}; self._reset()

    def _reset(self):
        self.connect_wait_ms, self.connect_tries = 3000, 3
        self.recv_timeout_ms = 5000
        self.reconnect_interval_ms, self.reconnect_enabled = 30000, True
        self.relogon_enabled = True
        self.capture_picture_mode, self.network_environment = 0, 0
        self.valid_ip, self.valid_ipv6 = None, None
        self.local_cfg = {kind: bytearray(data.ljust(size, b'\0')) for kind, (size, data) in LOCAL_CFG.items()}
        self.local_config = bytearray(LOCAL_CONFIG_SIZE)
        self.log_print = False; self._callback = None; self._callback_user = None
        self._logger = None; self._sessions = set()

    # -- last error --------------------------------------------------------
    def _ok(self, reset=True):
        if reset:
            self._local.error = NOERROR
        return True

    def _fail(self, code):
        self._local.error = code
        return False

    def get_last_error(self):
        return getattr(self._local, 'error', NOERROR)

    def get_error_msg(self):
        """NET_DVR_GetErrorMsg: (last error, text). The argument of the SDK is output-only."""
        code = self.get_last_error()
        return code, error_message(code)

    def _ready(self):
        return self._initialised

    # -- lifecycle ---------------------------------------------------------
    def set_init_cfg(self, kind, value):
        """NET_DVR_SetSDKInitCfg: stored before Init (paths are not used: no DLL is loaded)."""
        if type(kind) is not int or kind < 0:
            return self._fail(PARAMETER_ERROR)
        with self._lock:
            self._init_cfg[kind] = value
        return self._ok()

    def init(self):
        with self._lock:
            if not self._initialised:
                self._reset(); self._initialised = True
        return self._ok()

    def cleanup(self):
        with self._lock:
            if not self._initialised:
                return self._fail(NOINIT)
            self._close_log(); self._initialised = False; self._sessions.clear()
        return self._ok()

    def get_sdk_version(self):
        return VERSION if self._initialised else 0

    def get_sdk_build_version(self):
        return BUILD_VERSION if self._initialised else 0

    def _guard(self):
        if not self._initialised:
            self._fail(NOINIT)
            return False
        return True

    # -- timeouts and reconnect -------------------------------------------
    def set_connect_time(self, wait_ms, tries):
        if not self._guard():
            return False
        if not (_is_dword(wait_ms) and _is_dword(tries)):
            return self._fail(PARAMETER_ERROR)
        self.connect_wait_ms, self.connect_tries = wait_ms, tries
        return self._ok()

    def set_recv_timeout(self, timeout_ms):
        if not self._guard():
            return False
        if not _is_dword(timeout_ms):
            return self._fail(PARAMETER_ERROR)
        self.recv_timeout_ms = timeout_ms
        return self._ok()

    def set_reconnect(self, interval_ms, enable):
        if not self._guard():
            return False
        if not _is_dword(interval_ms) or type(enable) not in (bool, int):
            return self._fail(PARAMETER_ERROR)
        self.reconnect_interval_ms, self.reconnect_enabled = interval_ms, bool(enable)
        return self._ok()

    def enable_relogon(self, enable, reserved=0):
        if not self._guard():
            return False
        self.relogon_enabled = bool(enable)
        return self._ok()

    def connect_timeout_seconds(self):
        """Effective connect timeout for native sockets (raw SDK value clamped)."""
        return _clamp(self.connect_wait_ms, CONNECT_BOUNDS_MS) / 1000

    def recv_timeout_seconds(self):
        return _clamp(self.recv_timeout_ms, RECV_BOUNDS_MS) / 1000

    # -- small mode setters -------------------------------------------------
    def set_capture_picture_mode(self, mode):
        if not self._guard():
            return False
        if mode not in (0, 1) or type(mode) is not int:
            return self._fail(PARAMETER_ERROR)
        self.capture_picture_mode = mode
        return self._ok()

    def set_network_environment(self, level):
        if not self._guard():
            return False
        if level not in (0, 1) or type(level) is not int:
            return self._fail(PARAMETER_ERROR)
        self.network_environment = level
        return self._ok(reset=False)  # measured: an earlier error is kept

    # -- local configuration ----------------------------------------------
    def get_local_cfg(self, kind):
        """NET_DVR_GetSDKLocalCfg: bytes of the measured size, or None with error 17."""
        if not self._guard():
            return None
        if type(kind) is not int or kind not in self.local_cfg:
            self._fail(PARAMETER_ERROR); return None
        self._ok()
        return bytes(self.local_cfg[kind])

    def set_local_cfg(self, kind, data):
        if not self._guard():
            return False
        if type(kind) is not int or kind not in self.local_cfg or type(data) is not bytes:
            return self._fail(PARAMETER_ERROR)
        size = LOCAL_CFG[kind][0]
        if len(data) != size:
            return self._fail(PARAMETER_ERROR)
        self.local_cfg[kind][:] = data
        return self._ok()

    def module_recv_timeouts_ms(self):
        return struct.unpack('<4I', bytes(self.local_cfg[3]))

    def check_online(self):
        """(interval ms, failures before offline) from the CHECK_DEV block."""
        return struct.unpack('<2I', bytes(self.local_cfg[10]))

    def get_local_config(self):
        if not self._guard():
            return None
        self._ok(reset=False)  # measured: an earlier error is kept
        return bytes(self.local_config)

    def set_local_config(self, data):
        if not self._guard():
            return False
        if type(data) is not bytes or len(data) != LOCAL_CONFIG_SIZE:
            return self._fail(PARAMETER_ERROR)
        self.local_config[:] = data
        return self._ok()

    # -- counters -----------------------------------------------------------
    def register_session(self, user_id):
        with self._lock:
            self._sessions.add(user_id)

    def unregister_session(self, user_id):
        with self._lock:
            self._sessions.discard(user_id)

    def get_sdk_state(self):
        if not self._guard():
            return None
        self._ok()
        with self._lock:
            return (len(self._sessions),) + (0,) * (SDK_STATE_DWORDS - 1)

    def get_sdk_ability(self):
        if not self._guard():
            return None
        self._ok()
        return SDK_ABILITY

    # -- local addresses ----------------------------------------------------
    @staticmethod
    def _addresses(family):
        found = []
        try:
            infos = socket.getaddrinfo(socket.gethostname(), None, family, socket.SOCK_STREAM)
        except OSError:
            infos = []
        for info in infos:
            text = info[4][0].split('%', 1)[0]
            try:
                address = ipaddress.ip_address(text)
            except ValueError:
                continue
            if address.is_loopback or address.is_unspecified or str(address) in found:
                continue
            found.append(str(address))
        return found[:MAX_LOCAL_IPS]

    def get_local_ip(self, ipv6=False):
        """(addresses, bind enabled) like NET_DVR_GetLocalIP / GetLocalIPv6 (at most 16)."""
        if not self._guard():
            return None
        self._ok()
        chosen = self.valid_ipv6 if ipv6 else self.valid_ip
        return self._addresses(socket.AF_INET6 if ipv6 else socket.AF_INET), chosen is not None

    def set_valid_ip(self, index, enable, ipv6=False):
        if not self._guard():
            return False
        addresses = self._addresses(socket.AF_INET6 if ipv6 else socket.AF_INET)
        if type(index) is not int or not 0 <= index < max(1, len(addresses)):
            return self._fail(PARAMETER_ERROR)
        value = (addresses[index] if index < len(addresses) else None) if enable else None
        if ipv6:
            self.valid_ipv6 = value
        else:
            self.valid_ip = value
        return self._ok()

    def bind_address(self):
        """Source address native sockets should bind to, or None (SetValidIP disabled)."""
        return self.valid_ip

    # -- logging ------------------------------------------------------------
    def set_log_to_file(self, level, directory, auto_delete=False):
        """Bounded rotating log (5 MiB x 3). Level 0 or no directory disables the file."""
        if not self._guard():
            return False
        if type(level) is not int or level < 0:
            return self._fail(PARAMETER_ERROR)
        with self._lock:
            self._close_log()
            if level == 0 or directory is None:
                return self._ok()
            folder = Path(os.fsdecode(directory))
            try:
                folder.mkdir(parents=True, exist_ok=True)
                handler = logging.handlers.RotatingFileHandler(folder / 'LocalCamHubNative.log', maxBytes=LOG_MAX_BYTES,
                                                               backupCount=LOG_BACKUPS, encoding='utf-8')
            except OSError:
                return self._fail(PARAMETER_ERROR)
            handler.setFormatter(logging.Formatter('[%(asctime)s][%(levelname)s] %(message)s'))
            logger = logging.getLogger('localcamhub.native.runtime.%d' % id(self)); logger.propagate = False
            logger.setLevel({1: logging.ERROR, 2: logging.INFO}.get(level, logging.DEBUG)); logger.addHandler(handler)
            self._logger = logger
        return self._ok()

    def _close_log(self):
        if self._logger is not None:
            for handler in list(self._logger.handlers):
                self._logger.removeHandler(handler); handler.close()
            self._logger = None

    def log(self, level, message):
        logger = self._logger
        if logger is not None:
            logger.log(level, '%s', message)

    def set_log_print(self, enable):
        if not self._guard():
            return False
        self.log_print = bool(enable)
        return self._ok()

    # -- exception callback -------------------------------------------------
    def set_exception_callback(self, callback, user=None):
        """NET_DVR_SetExceptionCallBack_V30: callback(type, user_id, handle, user) or None."""
        if not self._guard():
            return False
        if callback is not None and not callable(callback):
            return self._fail(PARAMETER_ERROR)
        with self._lock:
            self._callback, self._callback_user = callback, user
        return self._ok()

    def raise_exception(self, kind, user_id, handle=-1):
        """Dispatch a native exception event; a failing callback never breaks the caller."""
        with self._lock:
            callback, user = self._callback, self._callback_user
        if callback is None:
            return False
        try:
            callback(kind, user_id, handle, user)
        except Exception as error:  # noqa: BLE001 - callbacks are user code
            self.log(logging.ERROR, 'exception callback failed: %s' % type(error).__name__)
        return True


_default = Runtime()


def default():
    """Process-wide runtime used by camera_native_session_api."""
    return _default
