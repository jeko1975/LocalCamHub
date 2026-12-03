# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""camera_native_runtime against the original-SDK capture (no DLL, no device, no network)."""
import json
import logging
from pathlib import Path
import re
import struct
import tempfile
import threading
import unittest
from localcamhub_app.cameras.hikvision import camera_native_runtime as rt

FIXTURE = json.loads((Path(__file__).resolve().parent / 'fixtures' / 'test_runtime_sdk_fixtures.json').read_text(encoding='utf-8'))


def ready():
    runtime = rt.Runtime(); runtime.init(); return runtime


class Versions(unittest.TestCase):
    def test_versions_match_capture(self):
        self.assertEqual(rt.VERSION, FIXTURE['version']['GetSDKVersion'])
        self.assertEqual(rt.BUILD_VERSION, FIXTURE['version']['GetSDKBuildVersion'])
        runtime = ready()
        self.assertEqual((runtime.get_sdk_version(), runtime.get_sdk_build_version()), (rt.VERSION, rt.BUILD_VERSION))

    def test_after_cleanup_like_sdk(self):
        runtime = ready(); self.assertTrue(runtime.cleanup())
        after = FIXTURE['after_cleanup']
        self.assertEqual(runtime.get_sdk_version(), after['GetSDKVersion'])
        self.assertEqual(int(runtime.set_connect_time(3000, 1)), after['SetConnectTime(3000,1)']['result'])
        self.assertEqual(runtime.get_last_error(), after['SetConnectTime(3000,1)']['error'])
        self.assertEqual(int(runtime.cleanup()), after['Cleanup again']['result'])
        self.assertEqual(runtime.get_last_error(), after['Cleanup again']['error'])


class Errors(unittest.TestCase):
    def test_unknown_partition_equals_capture(self):
        sweep = FIXTURE['login_status_sweep']
        self.assertEqual([list(r) for r in rt.SDK_UNKNOWN_RANGES], sweep['unknown_error_code_ranges'])
        self.assertEqual(rt.UNKNOWN_TEXT, sweep['unknown_error_text'])
        tried = [tuple(r) for r in sweep['statuses_tried']]
        self.assertEqual([(a, b + 1) for a, b in rt.SDK_SWEPT_RANGES], tried)
        for code in map(int, sweep['messages']):
            with self.subTest(code=code):
                self.assertTrue(rt.sdk_knows(code)); self.assertNotEqual(rt.error_message(code), rt.UNKNOWN_TEXT)
        for low, high in sweep['unknown_error_code_ranges']:
            for code in (low, high):
                self.assertFalse(rt.sdk_knows(code)); self.assertEqual(rt.error_message(code), rt.UNKNOWN_TEXT)
        self.assertIsNone(rt.sdk_knows(40000)); self.assertEqual(rt.error_message(40000), rt.UNKNOWN_TEXT)

    def test_no_error_text_and_vendor_texts_not_copied(self):
        self.assertEqual(rt.error_message(0), FIXTURE['message_after_success'][1])
        digests = set(FIXTURE['login_status_sweep']['messages'].values())
        import hashlib
        for code, text in rt._OWN_TEXTS.items():
            digest = 'sha256:%s:len%d' % (hashlib.sha256(text.encode('latin-1')).hexdigest()[:16], len(text))
            if text != 'No error':
                self.assertNotIn(digest, digests)

    def test_last_error_is_thread_local(self):
        runtime = ready(); runtime.set_capture_picture_mode(9)
        seen = []
        thread = threading.Thread(target=lambda: seen.append(runtime.get_last_error())); thread.start(); thread.join()
        self.assertEqual(seen, [0]); self.assertEqual(runtime.get_last_error(), rt.PARAMETER_ERROR)
        self.assertEqual(runtime.get_error_msg(), (rt.PARAMETER_ERROR, rt.error_message(rt.PARAMETER_ERROR)))

    def test_route_codes_have_own_text(self):
        for route in FIXTURE['error_routes'].values():
            self.assertIn(route['error'], rt._OWN_TEXTS)


class Setters(unittest.TestCase):
    PATTERN = re.compile(r'^(\w+)\(([^)]*)\)$')
    CALLS = {'SetConnectTime': 'set_connect_time', 'SetRecvTimeOut': 'set_recv_timeout', 'SetReconnect': 'set_reconnect',
             'SetCapturePictureMode': 'set_capture_picture_mode', 'SetNetworkEnvironment': 'set_network_environment',
             'EnableRelogon': 'enable_relogon', 'SetLogPrint': 'set_log_print'}

    def test_results_match_capture(self):
        compared = 0
        for key, value in FIXTURE['setters'].items():
            match = self.PATTERN.match(key)
            if not match or match.group(1) not in self.CALLS:
                continue
            args = [int(a) for a in match.group(2).split(',')]
            runtime = ready()
            result = getattr(runtime, self.CALLS[match.group(1)])(*args)
            with self.subTest(key=key):
                self.assertEqual(int(result), value['result'])
                if not value['result']:
                    self.assertEqual(runtime.get_last_error(), value['error'])
            compared += 1
        self.assertGreaterEqual(compared, 36)

    def test_network_environment_keeps_earlier_error(self):
        runtime = ready(); runtime.set_capture_picture_mode(2)
        self.assertTrue(runtime.set_network_environment(0)); self.assertEqual(runtime.get_last_error(), rt.PARAMETER_ERROR)

    def test_effective_timeouts_are_clamped(self):
        runtime = ready(); runtime.set_connect_time(0, 0); runtime.set_recv_timeout(0xFFFFFFFF)
        self.assertEqual(runtime.connect_timeout_seconds(), .3); self.assertEqual(runtime.recv_timeout_seconds(), 60)
        self.assertFalse(runtime.set_connect_time(-1, 1)); self.assertEqual(runtime.get_last_error(), rt.PARAMETER_ERROR)

    def test_valid_ip_index_bounds(self):
        runtime = ready()
        for index in (0,):
            self.assertEqual(int(runtime.set_valid_ip(index, 0)), FIXTURE['setters']['SetValidIP(0,0)']['result'])
        self.assertEqual(int(runtime.set_valid_ip(99, 1)), FIXTURE['setters']['SetValidIP(99,1)']['result'])
        self.assertEqual(runtime.get_last_error(), FIXTURE['setters']['SetValidIP(99,1)']['error'])
        self.assertEqual(int(runtime.set_valid_ip(16, 0, ipv6=True)), FIXTURE['setters']['SetValidIPv6(16,0)']['result'])


class LocalConfig(unittest.TestCase):
    def test_sizes_defaults_and_rejections_match_capture(self):
        runtime = ready()
        for kind, measured in FIXTURE['local_cfg'].items():
            if not kind.isdigit():
                continue
            data = runtime.get_local_cfg(int(kind))
            with self.subTest(kind=kind):
                if not measured['result']:
                    self.assertIsNone(data); self.assertEqual(runtime.get_last_error(), measured['error']); continue
                size = rt.LOCAL_CFG[int(kind)][0]
                self.assertGreaterEqual(size, measured['written_upto'])
                if measured['head_hex'] != 'redacted-local-path':
                    head = bytes.fromhex(measured['head_hex'])
                    self.assertEqual(data[:len(head)], head)
                    # The SDK wrote exactly up to the last non-sentinel byte.
                    self.assertTrue(size == measured['written_upto'] or not any(data[measured['written_upto']:]))
        config = FIXTURE['local_cfg']['GetSDKLocalConfig']
        self.assertEqual(len(runtime.get_local_config()), config['written_upto'])

    def test_module_timeouts_and_check_dev_defaults(self):
        runtime = ready()
        self.assertEqual(runtime.module_recv_timeouts_ms(), (5000,) * 4); self.assertEqual(runtime.check_online(), (120000, 1))
        self.assertFalse(runtime.set_local_cfg(3, b'\0' * 15))
        self.assertTrue(runtime.set_local_cfg(3, struct.pack('<4I', 1, 2, 3, 4))); self.assertEqual(runtime.module_recv_timeouts_ms(), (1, 2, 3, 4))

    def test_counters(self):
        runtime = ready()
        counters = FIXTURE['counters']
        self.assertEqual(list(runtime.get_sdk_ability()), counters['idle']['NET_DVR_GetSDKAbility']['dwords'])
        self.assertEqual(list(runtime.get_sdk_state()), counters['idle']['NET_DVR_GetSDKState']['dwords'])
        runtime.register_session(0)
        self.assertEqual(list(runtime.get_sdk_state()), counters['one_login']['NET_DVR_GetSDKState']['dwords'])
        runtime.unregister_session(0)
        self.assertEqual(list(runtime.get_sdk_state()), counters['after_logout']['NET_DVR_GetSDKState']['dwords'])

    def test_local_ip_shape(self):
        runtime = ready(); addresses, bind = runtime.get_local_ip()
        self.assertLessEqual(len(addresses), 16); self.assertFalse(bind)
        self.assertEqual(int(bind), FIXTURE['local_ip']['NET_DVR_GetLocalIP']['enable_bind'])
        for address in addresses:
            self.assertLess(len(address), 16)


class LoggingAndCallbacks(unittest.TestCase):
    def test_log_file_is_bounded_and_closed(self):
        runtime = ready()
        with tempfile.TemporaryDirectory() as folder:
            self.assertTrue(runtime.set_log_to_file(3, folder))
            handler = runtime._logger.handlers[0]
            self.assertEqual((handler.maxBytes, handler.backupCount), (rt.LOG_MAX_BYTES, rt.LOG_BACKUPS))
            runtime.log(logging.INFO, 'synthetic line')
            self.assertTrue(runtime.set_log_to_file(0, None)); self.assertIsNone(runtime._logger)
            self.assertIn('synthetic line', (Path(folder) / 'LocalCamHubNative.log').read_text(encoding='utf-8'))
            self.assertTrue(runtime.cleanup())

    def test_exception_callback_dispatch_isolated(self):
        runtime = ready(); seen = []
        self.assertFalse(runtime.raise_exception(rt.EXCEPTION_EXCHANGE, 0))
        self.assertTrue(runtime.set_exception_callback(lambda *a: seen.append(a), 'u'))
        self.assertTrue(runtime.raise_exception(rt.EXCEPTION_RECONNECT, 4))
        self.assertEqual(seen, [(rt.EXCEPTION_RECONNECT, 4, -1, 'u')])
        runtime.set_exception_callback(lambda *a: 1 / 0); self.assertTrue(runtime.raise_exception(rt.EXCEPTION_EXCHANGE, 0))
        self.assertFalse(runtime.set_exception_callback(42)); self.assertTrue(runtime.set_exception_callback(None))

    def test_fixture_has_no_vendor_texts_or_local_paths(self):
        text = json.dumps(FIXTURE)
        self.assertNotRegex(text, r'(?i)[a-z]:[\\/]'); self.assertNotIn('Parameter error', text)


if __name__ == '__main__':
    unittest.main()
