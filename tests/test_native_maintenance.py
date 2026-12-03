# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Maintenance candidate on a loopback fake camera; never a real camera, never the DLL."""
from datetime import datetime
import json
from pathlib import Path
import struct
import unittest
from unittest.mock import patch
from localcamhub_app.cameras.hikvision import camera_native as native
from localcamhub_app.cameras.hikvision import camera_native_maintenance as maintenance
import native_control_test_support as support
from runtime_test_support import RUNTIME_SOURCES

NOW = datetime(2026, 11, 27, 10, 20, 30)


def session():
    return native.Session(support.ROW).login()


def users_abi(names=('admin', 'viewer')):
    abi = bytearray(maintenance.USER_SDK_SIZE); struct.pack_into('<I', abi, 0, len(abi))
    for slot, name in enumerate(names):
        base = 4 + slot * maintenance.USER_SDK_ENTRY
        abi[base:base + 32] = name.encode().ljust(32, b'\0')
        abi[base + 32:base + 48] = b'private-secret!!'
        abi[base + 48] = 1; abi[base + 80 + 2] = 1; abi[base + 112] = 1; abi[base + 112 + 64 * 7 + 3] = 1
        abi[base + 624:base + 640] = b'192.0.2.9'.ljust(16, b'\0'); abi[base + 768:base + 774] = bytes((2, 0, 0, 0, 0, 9))
        abi[base + 774] = 2
    return bytes(abi)


class TimeCodec(unittest.TestCase):
    def test_round_trip_and_sdk_view(self):
        raw = maintenance.encode_time(NOW)
        self.assertEqual(raw, struct.pack('!6I', 2026, 11, 27, 10, 20, 30))
        self.assertEqual(maintenance.decode_time(raw), NOW)
        self.assertEqual(maintenance.time_sdk_view(raw), struct.pack('<6I', 2026, 11, 27, 10, 20, 30))
        self.assertEqual(maintenance.time_from_sdk_view(struct.pack('<6I', 2026, 11, 27, 10, 20, 30)), raw)

    def test_invalid_replies_fail_closed(self):
        for raw in (b'', bytes(23), bytes(25), bytes(24), struct.pack('!6I', 2026, 13, 1, 0, 0, 0), struct.pack('!6I', 2026, 2, 30, 0, 0, 0), None):
            with self.subTest(raw=raw), self.assertRaises(maintenance.MaintenanceError):
                maintenance.decode_time(raw)

    def test_invalid_values_are_refused_locally(self):
        from datetime import timezone
        for value in (NOW.replace(tzinfo=timezone.utc), NOW.replace(microsecond=1), NOW.replace(year=1999),
                      NOW.replace(year=2038), '2026-11-27T10:20:30', NOW.date()):
            with self.subTest(value=value), self.assertRaises(ValueError):
                maintenance.encode_time(value)


class Users(unittest.TestCase):
    def test_sdk_view_never_returns_passwords_and_masks_addresses(self):
        value = maintenance.users_from_sdk_view(users_abi())
        text = json.dumps(value)
        self.assertNotIn('private-secret', text); self.assertNotIn('192.0.2.9', text); self.assertNotIn('02:00', text)
        self.assertEqual([u['username'] for u in value['users']], ['admin', 'viewer'])
        self.assertEqual(value['users'][0]['rights']['local'], [1]); self.assertEqual(value['users'][0]['rights']['remote'], [3])
        self.assertEqual(value['users'][0]['rights']['net_preview'], [1]); self.assertEqual(value['users'][0]['rights']['local_backup'], [4])
        self.assertEqual(value['redacted_sections'], ['passwords', 'addresses', 'mac'])
        opened = maintenance.users_from_sdk_view(users_abi(), include_addresses=True)
        self.assertEqual(opened['users'][0]['address']['ipv4'], '192.0.2.9'); self.assertNotIn('private-secret', json.dumps(opened))

    def test_sdk_view_fails_closed(self):
        for abi in (b'', users_abi()[:-1], b'\0' * maintenance.USER_SDK_SIZE):
            with self.assertRaises(maintenance.MaintenanceError):
                maintenance.users_from_sdk_view(abi)
        bad = bytearray(users_abi()); bad[4] = 7
        with self.assertRaises(maintenance.MaintenanceError):
            maintenance.users_from_sdk_view(bytes(bad))
        with self.assertRaises(ValueError):
            maintenance.users_from_sdk_view(users_abi(), include_addresses=1)

    def test_wire_user_read_is_refused_before_any_io(self):
        from localcamhub_app.cameras.hikvision import camera_native_maintenance_config as config
        if maintenance.SDK_GET_USERCFG_V30 in config.GETS:
            self.skipTest('GET 1006 layout verified')
        class NoIO:
            def wire(self):
                raise AssertionError('I/O')
            def command(self, *args):
                raise AssertionError('I/O')
        with self.assertRaises(maintenance.NotMeasured):
            maintenance.Maintenance(NoIO()).users()


class Controls(unittest.TestCase):
    def test_tails_validate_locally(self):
        self.assertEqual(maintenance.control_tail('reboot'), b'')
        self.assertEqual(maintenance.control_tail('format_disk', disk=0), b'\0\0\0\0')
        self.assertEqual(maintenance.control_tail('dvr_record_start', channel=1, record_type=0), struct.pack('!II', 1, 0))
        for name, arguments in (('unknown', {}), ('reboot', {'disk': 1}), ('format_disk', {'disk': 33}), ('format_disk', {'disk': True}),
                                ('dvr_record_stop', {'channel': 0}), ('dvr_record_stop', {'channel': 65}), ('dvr_record_start', {'channel': 1})):
            with self.subTest(name=name, arguments=arguments), self.assertRaises(ValueError):
                maintenance.control_tail(name, **arguments)

    def test_opt_in_is_checked_before_arguments_and_io(self):
        class NoIO:
            def __getattr__(self, name):
                raise AssertionError('device touched')
        cases = [(maintenance.reboot, (), '_allow_destructive'), (maintenance.shutdown, (), '_allow_destructive'),
                 (maintenance.restore_config, (), '_allow_destructive'), (maintenance.save_config, (), '_allow_destructive'),
                 (maintenance.format_disk, ('not-a-disk',), '_allow_destructive'),
                 (maintenance.start_dvr_record, ('bad',), '_allow_write'), (maintenance.stop_dvr_record, ('bad',), '_allow_write')]
        for function, arguments, keyword in cases:
            for value in (False, 1, 'yes', None):
                with self.subTest(function=function.__name__, value=value), self.assertRaises(maintenance.OptInRequired):
                    function(NoIO(), *arguments, **{keyword: value})
        for value in (False, 1, None):
            with self.assertRaises(maintenance.OptInRequired):
                maintenance.Maintenance(NoIO()).set_time('bad', _allow_destructive=value)
            with self.assertRaises(maintenance.OptInRequired):
                maintenance.Maintenance(NoIO()).set_ntp('bad', {}, _allow_destructive=value)

    def test_unmeasured_control_is_refused_before_io(self):
        class NoIO:
            def __getattr__(self, name):
                raise AssertionError('device touched')
        saved = dict(maintenance.MEASURED_CONTROL_WIRE)
        try:
            maintenance.MEASURED_CONTROL_WIRE.clear()
            with self.assertRaises(maintenance.NotMeasured):
                maintenance.reboot(NoIO(), _allow_destructive=True)
        finally:
            maintenance.MEASURED_CONTROL_WIRE.update(saved)


class Loopback(unittest.TestCase):
    """Real native login and framing on 127.0.0.1 (FakeCamera); synthetic data only."""

    def test_time_read(self):
        with support.no_vendor_sdk(), support.FakeCamera(blobs={maintenance.TIME_GET: maintenance.encode_time(NOW)}) as camera:
            device = session()
            try:
                value = maintenance.Maintenance(device).time()
            finally:
                device.close()
        self.assertEqual(value['local_time'], NOW.isoformat())
        self.assertIn(maintenance.TIME_GET, camera.commands()); self.assertEqual(camera.bad_auth, 0)

    def test_time_read_rejection_and_bad_shape(self):
        for options in ({'status': {maintenance.TIME_GET: 13}}, {'blobs': {maintenance.TIME_GET: bytes(23)}}):
            with self.subTest(options=options), support.no_vendor_sdk(), support.FakeCamera(**options):
                device = session()
                try:
                    with self.assertRaises(maintenance.MaintenanceError):
                        maintenance.Maintenance(device).time()
                finally:
                    device.close()

    def _set_time(self, **camera_options):
        blobs = {maintenance.TIME_GET: maintenance.encode_time(NOW)}
        with support.no_vendor_sdk(), support.FakeCamera(blobs=blobs, **camera_options) as camera:
            device = session()
            try:
                try:
                    return maintenance.Maintenance(device).set_time(NOW, _allow_destructive=True), camera
                except maintenance.MaintenanceError as error:
                    return error, camera
            finally:
                device.close()

    def test_time_set_single_attempt_and_reread(self):
        result, camera = self._set_time(status={maintenance.TIME_SET: 1})
        self.assertEqual(result['device_time'], NOW.isoformat()); self.assertEqual(result['difference_seconds'], 0)
        sent = [entry for entry in camera.log if entry[0] == maintenance.TIME_SET]
        self.assertEqual(len(sent), 1); self.assertEqual(sent[0][1], maintenance.encode_time(NOW))

    def test_time_set_uncertain_outcomes_are_never_retried(self):
        for options in ({'status': {maintenance.TIME_SET: 0}}, {'status': {maintenance.TIME_SET: 2}},
                        {'close': {maintenance.TIME_SET}}):
            with self.subTest(options=options):
                error, camera = self._set_time(**options)
                self.assertIsInstance(error, maintenance.CommandUncertain); self.assertEqual(error.outcome, 'uncertain')
                self.assertEqual(sum(1 for entry in camera.log if entry[0] == maintenance.TIME_SET), 1)

    def test_measured_control_sent_once_on_loopback(self):
        synthetic = 0x7ff001
        with patch.dict(maintenance.MEASURED_CONTROL_WIRE, {'dvr_record_start': (synthetic, 0x63000000)}):
            with support.no_vendor_sdk(), support.FakeCamera(status={synthetic: 1}) as camera:
                device = session()
                try:
                    result = maintenance.start_dvr_record(device, 2, 1, _allow_write=True)
                finally:
                    device.close()
            self.assertTrue(result['acknowledged']); self.assertFalse(result['device_state_verified'])
            sent = [entry for entry in camera.log if entry[0] == synthetic]
            self.assertEqual(sent, [(synthetic, struct.pack('!II', 2, 1), True)])
            with support.no_vendor_sdk(), support.FakeCamera(status={synthetic: 0}) as camera:
                device = session()
                try:
                    with self.assertRaises(maintenance.CommandUncertain):
                        maintenance.start_dvr_record(device, 2, 1, _allow_write=True)
                finally:
                    device.close()
            self.assertEqual(sum(1 for entry in camera.log if entry[0] == synthetic), 1)

    def test_connection_failure_is_reported_as_not_sent(self):
        class Refused:
            def command(self, number, tail=b''):
                return struct.pack('!4I', 32 + len(tail), 0x63000000, 0, number) + bytes(16) + tail
            def wire(self):
                raise native.NativeNetworkError('down')
        with patch.dict(maintenance.MEASURED_CONTROL_WIRE, {'reboot': (0x7ff002, 0x63000000)}):
            with self.assertRaises(maintenance.CommandNotSent) as raised:
                maintenance.reboot(Refused(), _allow_destructive=True)
        self.assertEqual(raised.exception.outcome, 'not_sent')


class LocalContract(unittest.TestCase):
    FIXTURE = Path(__file__).resolve().parent / 'fixtures' / 'test_maintenance_sdk_local_fixtures.json'

    def test_native_local_checks_match_the_sdk_fixture(self):
        data = json.loads(self.FIXTURE.read_text(encoding='utf-8'))
        self.assertFalse(data['login_performed']); self.assertFalse(data['socket_opened'])
        registry = maintenance.LocalRegistry(); seen = set()
        for case in data['cases']:
            with self.subTest(name=case['name'], first=case['first_argument']):
                expected = {key: case[key] for key in ('return', 'error', 'first_output_word_le')}
                self.assertEqual(registry.check(case['name'], case['first_argument']), expected)
            seen.add(case['name'])
        self.assertEqual(seen | set(maintenance.LOCAL_NOT_PROBED), set(maintenance.LOCAL_CONTRACT))

    def test_open_session_and_handle_pass_the_local_check(self):
        registry = maintenance.LocalRegistry(); registry.sessions[3] = object(); registry.handles[5] = ('log', 'open')
        self.assertIsNone(registry.check('NET_DVR_RebootDVR', 3)); self.assertIsNone(registry.check('NET_DVR_FindNextLog_V30', 5))
        self.assertEqual(registry.check('NET_DVR_RebootDVR', 4)['error'], maintenance.SDK_USER_NOT_EXIST)
        with self.assertRaises(TypeError):
            registry.check('NET_DVR_RebootDVR', '3')


class Isolation(unittest.TestCase):
    def test_no_production_module_imports_the_candidate(self):
        for path in RUNTIME_SOURCES:
            if path.name.startswith(('test_', 'camera_native_maintenance')) or path.name == 'native_control_test_support.py':
                continue
            text = path.read_text(encoding='utf-8', errors='replace')
            self.assertNotIn('camera_native_maintenance', text, path.name)


class WorkStateV30Parity(unittest.TestCase):
    """GetDVRWorkState_V30: the SDK fails with error 43 on the eight-slot layout."""
    def test_six_slot_layout_is_decoded_like_the_sdk(self):
        from localcamhub_app.cameras.hikvision import camera_native_diagnostics as diagnostics
        from unittest import mock
        with mock.patch.object(diagnostics.Diagnostics, '_read', return_value=bytes(11704)):
            state = maintenance.Maintenance(object()).work_state_v30()
        self.assertEqual(state, diagnostics.work_state(bytes(11704)))

    def test_eight_slot_layout_fails_with_sdk_error_43_but_full_read_works(self):
        from localcamhub_app.cameras.hikvision import camera_native_diagnostics as diagnostics
        from unittest import mock
        with mock.patch.object(diagnostics.Diagnostics, '_read', return_value=bytes(14776)):
            with self.assertRaises(maintenance.MaintenanceError) as caught:
                maintenance.Maintenance(object()).work_state_v30()
            self.assertEqual((caught.exception.sdk_error, caught.exception.outcome), (43, 'acknowledged'))
            self.assertEqual(len(maintenance.Maintenance(object()).work_state()['channels']), 64)


if __name__ == '__main__':
    unittest.main()
