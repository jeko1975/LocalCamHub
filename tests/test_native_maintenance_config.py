# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Generated maintenance GET/SET layouts against the original-SDK capture fixture.

The fixture was recorded by tools/maintenance_sdk_capture.py capture from HCNetSDK
V6.1.9.4 on a loopback fake peer with synthetic data. These tests never load the
DLL and never contact a camera: they regenerate the same synthetic inputs and
compare the native outputs with the SDK's (sha256) and the native requests with
the captured ones (tail, size, command, family, header bytes 30:32).
"""
import json
from pathlib import Path
import random
import struct
import unittest
from localcamhub_app.cameras.hikvision import camera_native as native
from localcamhub_app.cameras.hikvision import camera_native_maintenance as maintenance
from localcamhub_app.cameras.hikvision import camera_native_maintenance_config as config
import native_control_test_support as support

FIXTURE = Path(__file__).resolve().parent / 'fixtures' / 'test_maintenance_sdk_capture_fixtures.json'
DATA = json.loads(FIXTURE.read_text(encoding='utf-8'))
VERIFIED_GETS = {row['sdk']: row for row in DATA['gets'].values() if row['result'] == 'verified'}
VERIFIED_SETS = {row['sdk']: row for row in DATA['sets'].values() if row['result'] == 'verified'}


class Stub:
    """Only the header framing of camera_native.Session.command (no session secrets)."""
    def command(self, number, tail=b''):
        return struct.pack('!4I', 32 + len(tail), 0x63000000, 0, number) + bytes(16) + tail


def compared(packet):
    return {'size': len(packet), 'family': struct.unpack_from('!I', packet, 4)[0], 'command': struct.unpack_from('!I', packet, 12)[0],
            'channel_be16': struct.unpack_from('!H', packet, 30)[0], 'tail': packet[32:].hex()}


def expected(request):
    return {key: request[key] for key in ('size', 'family', 'command', 'channel_be16', 'tail')}


def get_inputs(row):
    size, header = row['size']['wire_size'], row['size']['header']
    for item in row['checks']:
        if item['input'] == 'ones':
            body = bytearray(b'\xff' * size); prefix = config.header_bytes(header, size); body[:len(prefix)] = prefix
            yield item, bytes(body)
        else:
            yield item, config.synthetic_body(row['sdk'], int(item['input'][4:]), size, header)


def get_view(get_row, seed):
    size = get_row['size']
    return config.sdk_view(get_row['sdk'], config.synthetic_body(get_row['sdk'], seed, size['wire_size'], size['header']))


def set_keep(row, get_row):
    keep = struct.pack('<I', row['abi_size'])
    if get_row is not None and get_row['result'] == 'verified':
        return keep if get_view(get_row, 0)[:4] == keep else b''
    return keep


def set_inputs(row, get_row):
    keep = set_keep(row, get_row)
    for item in row['checks']:
        label = item['input']
        if label == 'ones':
            data = bytearray(b'\xff' * row['abi_size']); data[:len(keep)] = keep
            yield item, bytes(data)
        elif label.startswith('sdk_view_of_synthetic_get_seed'):
            yield item, get_view(get_row, int(label.rsplit('seed', 1)[1]))
        else:
            seed = int(label[6:])
            yield item, keep + random.Random('setcheck:%d:%d' % (row['sdk'], seed)).randbytes(row['abi_size'] - len(keep))


def get_row_for(row):
    return DATA['gets'].get(row['name'].replace('_SET_', '_GET_', 1))


class Fixture(unittest.TestCase):
    def test_capture_was_synthetic_and_loopback_only(self):
        self.assertTrue(DATA['loopback_peer_only']); self.assertTrue(DATA['synthetic_only']); self.assertTrue(DATA['no_camera_contacted'])
        self.assertTrue(VERIFIED_GETS); self.assertTrue(VERIFIED_SETS)

    def test_generated_layouts_are_exactly_the_verified_rows(self):
        self.assertEqual(set(config.GETS), set(VERIFIED_GETS)); self.assertEqual(set(config.SETS), set(VERIFIED_SETS))
        for number, row in VERIFIED_GETS.items():
            spec = config.GETS[number]
            self.assertEqual((spec['wire'], spec['family'], spec['channel'], spec['wire_size'], spec['header'], spec['abi_size']),
                             (row['wire'], row['family'], row['channel'], row['size']['wire_size'], row['size']['header'], row['size']['abi_size']))
            self.assertEqual([list(s) for s in spec['view']], row['view']); self.assertEqual([list(s) for s in spec['view_rules']], row['view_rules'])
        for number, row in VERIFIED_SETS.items():
            spec = config.SETS[number]
            self.assertEqual((spec['wire'], spec['family'], spec['channel'], spec['abi_size'], spec['body_size']),
                             (row['wire'], row['family'], row['channel'], row['abi_size'], row['body_size']))
            self.assertEqual([list(s) for s in spec['serialize']], row['serialize'])
            self.assertEqual([list(s) for s in spec['serialize_rules']], row['serialize_rules'])


class SdkComparison(unittest.TestCase):
    def test_get_views_reproduce_the_sdk_outputs(self):
        for number, row in VERIFIED_GETS.items():
            for item, body in get_inputs(row):
                with self.subTest(command=row['name'], input=item['input']):
                    self.assertEqual(config.digest(config.sdk_view(number, body)), item['sdk_sha256'])

    def test_set_serializations_reproduce_the_sdk_outputs(self):
        for number, row in VERIFIED_SETS.items():
            for item, abi in set_inputs(row, get_row_for(row)):
                with self.subTest(command=row['name'], input=item['input']):
                    self.assertEqual(config.digest(config.wire_body(number, abi)), item['sdk_sha256'])

    def test_get_requests_match_the_sdk_requests(self):
        for number, row in VERIFIED_GETS.items():
            spec = config.GETS[number]
            for channel, key in ((1, 'requests_ch1'), (2, 'requests_ch2')):
                with self.subTest(command=row['name'], channel=channel):
                    self.assertEqual(compared(config.request(Stub(), spec, channel)), expected(row['ack_only'][key][0]))

    def test_set_requests_match_the_sdk_requests(self):
        for number, row in VERIFIED_SETS.items():
            spec = config.SETS[number]; get_row = get_row_for(row)
            if get_row is not None and get_row['result'] == 'verified':
                abi = get_view(get_row, 0)
            else:
                abi = struct.pack('<I', row['abi_size']) + bytes(row['abi_size'] - 4)
            for channel in (1, 2):
                with self.subTest(command=row['name'], channel=channel):
                    packet = config.request(Stub(), spec, channel, config.wire_body(number, abi))
                    self.assertEqual(compared(packet), expected(row['first_structure'][str(channel)]['requests'][0]))


class Controls(unittest.TestCase):
    def test_control_requests_match_the_sdk_requests(self):
        self.assertEqual({row['name'] for row in DATA['controls']}, set(maintenance.CONTROLS))
        for row in DATA['controls']:
            with self.subTest(control=row['name']):
                self.assertEqual(len(row['requests']), 1)
                arguments = dict(zip(maintenance.CONTROLS[row['name']]['arguments'], row['arguments']))
                packet = maintenance.control_request(Stub(), row['name'], **arguments)
                self.assertEqual(compared(packet), expected(row['requests'][0]))

    def test_time_set_command_is_the_captured_one(self):
        row = DATA['sets']['NET_DVR_SET_TIMECFG']
        self.assertEqual((row['wire'], row['family'], row['channel']), (maintenance.TIME_SET, maintenance.FAMILY, 'none'))
        packet = maintenance.time_set_request(Stub(), maintenance.decode_time(struct.pack('!6I', 2026, 1, 2, 3, 4, 5)))
        self.assertEqual(packet[32:], config.wire_body(119, maintenance.time_sdk_view(struct.pack('!6I', 2026, 1, 2, 3, 4, 5))))


class Policy(unittest.TestCase):
    def test_secret_bearing_reads_need_explicit_opt_in_before_io(self):
        class NoIO:
            def __getattr__(self, name):
                raise AssertionError('device touched')
        secret = [number for number, spec in config.GETS.items() if config.secret_bearing(spec['name'])]
        for number in secret:
            with self.subTest(number=number), self.assertRaises(maintenance.OptInRequired):
                config.read(NoIO(), number)
        with self.assertRaises(maintenance.NotMeasured):
            config.read(NoIO(), 999999)

    def test_every_set_needs_destructive_opt_in_before_io(self):
        class NoIO:
            def __getattr__(self, name):
                raise AssertionError('device touched')
        for number in config.SETS:
            for value in (False, 1, None, 'yes'):
                with self.subTest(number=number, value=value), self.assertRaises(maintenance.OptInRequired):
                    config.write(NoIO(), number, 1, b'', _allow_destructive=value)

    def test_reply_shape_and_structure_size_fail_closed(self):
        number, spec = next(iter(config.GETS.items()))
        for body in (b'', bytes(spec['wire_size'] - 1), bytes(spec['wire_size'] + 1)):
            with self.assertRaises(maintenance.MaintenanceError):
                config.sdk_view(number, body)
        number, spec = next(iter(config.SETS.items()))
        with self.assertRaises(ValueError):
            config.wire_body(number, bytes(spec['abi_size'] + 1))


def plain_get():
    """A verified GET without channel tail and without secrets, for loopback reads."""
    for number, spec in sorted(config.GETS.items()):
        if not config.secret_bearing(spec['name']) and spec['channel'] == 'none':
            return number, spec
    raise unittest.SkipTest('no plain verified GET')


class Loopback(unittest.TestCase):
    def test_read_on_loopback_returns_the_sdk_view(self):
        number, spec = plain_get()
        body = config.synthetic_body(number, 1, spec['wire_size'], spec['header'])
        with support.no_vendor_sdk(), support.FakeCamera(blobs={spec['wire']: body}) as camera:
            device = native.Session(support.ROW).login()
            try:
                value = config.read(device, number)
            finally:
                device.close()
        self.assertEqual(value, config.sdk_view(number, body)); self.assertEqual(camera.bad_auth, 0)
        self.assertEqual(sum(1 for entry in camera.log if entry[0] == spec['wire']), 1)

    def test_read_rejection_is_not_hidden(self):
        number, spec = plain_get()
        with support.no_vendor_sdk(), support.FakeCamera(status={spec['wire']: 13}):
            device = native.Session(support.ROW).login()
            try:
                with self.assertRaises(maintenance.MaintenanceError):
                    config.read(device, number)
            finally:
                device.close()

    def test_write_on_loopback_single_attempt(self):
        number, spec = next((n, s) for n, s in sorted(config.SETS.items()))
        abi = struct.pack('<I', spec['abi_size']) + bytes(spec['abi_size'] - 4)
        for status, accepted in ((1, True), (0, False)):
            with self.subTest(status=status), support.no_vendor_sdk(), support.FakeCamera(status={spec['wire']: status}) as camera:
                device = native.Session(support.ROW).login()
                try:
                    if accepted:
                        self.assertTrue(config.write(device, number, 1, abi, _allow_destructive=True)['acknowledged'])
                    else:
                        with self.assertRaises(maintenance.CommandUncertain):
                            config.write(device, number, 1, abi, _allow_destructive=True)
                finally:
                    device.close()
                self.assertEqual(sum(1 for entry in camera.log if entry[0] == spec['wire']), 1)


class StatusThirteen(unittest.TestCase):
    """Header-only wire status 13 -> MaintenanceError with sdk_error 23, as the SDK."""
    def test_status_13_reports_sdk_error_23_and_other_failures_do_not(self):
        from contextlib import contextmanager
        class Wire:
            def __init__(self, reply): self.reply = reply
            def send(self, packet): pass
            def frame(self): return self.reply
        class Device:
            def __init__(self, reply): self.reply = reply
            def command(self, number, tail=b''): return struct.pack('!4I', 32 + len(tail), 0x63000000, 0, number) + bytes(16) + tail
            @contextmanager
            def wire(self): yield Wire(self.reply)
        number = sorted(config.GETS)[0]
        with self.assertRaises(MaintenanceErrorAlias) as caught:
            config.read(Device((0, 13, 0, b'')), number, 1, _allow_secret_bytes=True)
        self.assertEqual((caught.exception.sdk_error, caught.exception.outcome), (23, 'acknowledged'))
        with self.assertRaises(MaintenanceErrorAlias) as caught:
            config.read(Device((0, 1, 0, b'')), number, 1, _allow_secret_bytes=True)
        self.assertEqual(caught.exception.sdk_error, 6)  # empty status-1 reply, as the SDK
        for reply in ((0, 13, 0, b'x'), (0, 2, 0, b'')):
            with self.assertRaises(MaintenanceErrorAlias) as caught:
                config.read(Device(reply), number, 1, _allow_secret_bytes=True)
            self.assertIsNone(caught.exception.sdk_error)


MaintenanceErrorAlias = maintenance.MaintenanceError


if __name__ == '__main__':
    unittest.main()
