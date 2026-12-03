# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Native equivalents of the remaining local runtime functions (no device, no socket).

Measured on 2026-11-27 with ``tools/fn_maintenance_sdk_capture.py`` (case ``local``): a
freshly initialised original HCNetSDK V6.1.9.4, no login; the last error was primed with 12
before each call so that "unchanged" can be told from a real value. Results are in
test_fn_maintenance_sdk_fixtures.json. Black-box only.

| SDK function | SDK result (bench) | native |
| --- | --- | --- |
| GetLastErrorModelCode(&module, &error) | FALSE, 0/0, last error unchanged; NULL pointers crash the SDK | same values (no module error source exists natively) |
| SetLogPrintAction(level, to_device, enable, r1, r2) | TRUE for every value tried, last error reset to 0 | stored, routed to camera_native_runtime's logger level |
| SetDevXmlLen(user, length) | 17 for -1, 47 for an unknown id; with a login TRUE, last error unchanged; when length & 0xFFFF == 0 the four STD functions fail locally with 23 (case ``runtime_settings``) | same check; the length is kept per user and ``dev_xml_len(user)`` is passed to camera_native_fn_std, which refuses with 23 |
| SetSDKSecretKey(type, key) | without a login FALSE (12); with one: type < 0 -> 17, type 0 + key -> TRUE (any length, error unchanged), NULL key -> FALSE, type >= 1 -> 12; nothing sent | same contract; the key is kept in memory only (no vendor secret storage exists natively) |
| SetSimAbilityPath(xml, sdk_dir) | NULL -> 17; any path -> TRUE, error unchanged | same; simulated abilities are never used |
| IsSupport() | 0x1FF (error 0) on the bench PC after NET_DVR_Init: CPU/graphics capability bits of the vendor render stack; 0xFFFFFFFF, error 3 before Init and after Cleanup (2026-12-01) | initialised: ``is_support()`` returns 0 (no native render path; ``IS_SUPPORT_MEASURED_SDK`` keeps the bench value); not initialised: 0xFFFFFFFF, error 3, as measured |
| SetShowMode(mode, colour) | 0/1 -> TRUE (error 0), others -> 17 | same check; no render path to apply it to |
| SetDVRMessage(message, hwnd) | TRUE (error 0) | stored; native code dispatches Python callbacks, not window messages |
| ReleaseSDKMemPool(...) | TRUE (error 0) | TRUE: Python memory is not pooled by this runtime |
| CommandDevice(user, command, in, inLen, out, outLen) | FALSE, last error unchanged (primed 12 or 17 stays; 3 after Cleanup), nothing sent, buffers untouched (guard page), for every dwCommand 0..65535, any user id or buffers, with or without the ISAPI login bit (case ``device_controls``, 2026-12-01) | ``command_device()``: FALSE, last error unchanged, nothing sent |
| LoadAllCom() | TRUE, error unchanged | TRUE: there are no vendor components to load |
| LoadAdditionalLib(kind, NULL) | 17 | 17 for NULL; a library path is refused (nothing is ever loaded) |
| Get/SetOverlayFontPath | SDK crashed for every signature tried | not reproduced |
"""
from localcamhub_app.cameras.hikvision import camera_native_runtime as runtime_module

PARAMETER_ERROR = 17
USER_NOT_EXIST = 47
SDK_ORDER_ERROR = 12
IS_SUPPORT_NATIVE = 0
IS_SUPPORT_MEASURED_SDK = 0x1FF  # bench PC only; depends on the local graphics stack
IS_SUPPORT_NOT_INITIALISED = 0xFFFFFFFF  # measured: without NET_DVR_Init, last error 3 (NOINIT)
SHOW_MODES = (0, 1)
LOG_LEVELS = range(0, 7)


def _int32(value):
    return type(value) is int and -2 ** 31 <= value < 2 ** 32


class RuntimeExtras:
    """The remaining local functions over a camera_native_runtime.Runtime (shared last error)."""
    def __init__(self, runtime=None):
        self.runtime = runtime or runtime_module.default()
        self.log_print_action = None; self.sim_ability_paths = None; self.show_mode = None
        self.dvr_message = None; self.dev_xml_lengths = {}; self.secret_key = None

    def _ok(self, reset=True):
        return self.runtime._ok(reset)

    def _fail(self, code):
        return self.runtime._fail(code)

    def get_last_error_model_code(self):
        """(result, module code, module error) as measured: FALSE, 0, 0, last error unchanged."""
        return False, 0, 0

    def set_log_print_action(self, level, to_device, enable, reserved1=0, reserved2=0):
        if not all(_int32(v) for v in (level, to_device, enable, reserved1, reserved2)):
            raise TypeError('Argomenti interi richiesti.')
        self.log_print_action = (level, to_device, bool(enable))
        if enable and level in LOG_LEVELS:
            self.runtime.log_print = True
        return self._ok()

    def set_dev_xml_len(self, user_id, length=0):
        """-1 -> 17, unknown id -> 47; else TRUE (error unchanged) and the length is kept."""
        if not _int32(user_id) or not _int32(length):
            raise TypeError('Argomenti interi richiesti.')
        if user_id < 0 or user_id >= 2 ** 31:
            return self._fail(PARAMETER_ERROR)
        if user_id not in self.runtime._sessions:
            return self._fail(USER_NOT_EXIST)
        self.dev_xml_lengths[user_id] = length & 0xFFFFFFFF
        return True

    def dev_xml_len(self, user_id):
        """Length set for ``user_id`` (None = never set): pass it to camera_native_fn_std."""
        return self.dev_xml_lengths.get(user_id)

    def set_sdk_secret_key(self, key_type, key):
        """Measured contract (case ``runtime_settings``); nothing is sent, the key stays in memory."""
        if not _int32(key_type):
            raise TypeError('Tipo intero richiesto.')
        if not self.runtime._sessions:
            return self._fail(SDK_ORDER_ERROR)
        if key_type < 0 or key_type >= 2 ** 31:
            return self._fail(PARAMETER_ERROR)
        if key_type != 0:
            return self._fail(SDK_ORDER_ERROR)
        if key is None:
            return False  # measured: FALSE, last error unchanged
        if type(key) not in (bytes, bytearray):
            raise TypeError('Chiave in byte richiesta.')
        self.secret_key = bytes(key).split(b'\0', 1)[0]
        return True

    def set_sim_ability_path(self, ability_path, sdk_path):
        if ability_path is None or sdk_path is None:
            return self._fail(PARAMETER_ERROR)
        if type(ability_path) not in (str, bytes) or type(sdk_path) not in (str, bytes):
            raise TypeError('Percorsi richiesti.')
        self.sim_ability_paths = (ability_path, sdk_path)
        return True  # measured: TRUE, last error unchanged

    def is_support(self):
        # measured: before NET_DVR_Init / after NET_DVR_Cleanup the SDK returns 0xFFFFFFFF, last error 3
        if not self.runtime._guard():
            return IS_SUPPORT_NOT_INITIALISED
        return IS_SUPPORT_NATIVE

    def set_show_mode(self, mode, colour_key=0):
        if not _int32(mode) or not _int32(colour_key):
            raise TypeError('Argomenti interi richiesti.')
        if mode not in SHOW_MODES:
            return self._fail(PARAMETER_ERROR)
        self.show_mode = (mode, colour_key)
        return self._ok()

    def set_dvr_message(self, message, window=None):
        if not _int32(message):
            raise TypeError('Messaggio intero richiesto.')
        self.dvr_message = (message, window)
        return self._ok()

    def release_sdk_mem_pool(self, *_arguments):
        return self._ok()

    def load_all_com(self):
        return True  # measured: TRUE, last error unchanged

    def command_device(self, user_id, command, in_buffer=None, in_size=0, out_buffer=None, out_size=0):
        """NET_DVR_CommandDevice: measured FALSE with the last error unchanged for every dwCommand
        0..65535, any user id (valid, -1, unknown, no login), any buffers (NULL or not) and any
        initialisation state; nothing is sent and the buffers are never read or written."""
        return False

    def load_additional_lib(self, kind, path):
        if path is None:
            return self._fail(PARAMETER_ERROR)
        raise PermissionError('Nessuna libreria aggiuntiva viene caricata dal client nativo.')
