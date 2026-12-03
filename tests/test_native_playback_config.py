# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Generated playback GET/SET layouts against the original-SDK capture fixture.

test_playback_config_sdk_fixtures.json was recorded by tools/playback_config_sdk_capture.py
from HCNetSDK V6.1.9.4 on a loopback fake peer with synthetic data. These tests never
load the DLL and never contact a camera: they regenerate the same synthetic inputs and
compare the native outputs with the SDK's (sha256) and the native requests with the
captured ones (tail, size, command, family, header bytes 30:32).
"""
import json
from pathlib import Path
import random
import struct
import unittest
from localcamhub_app.cameras.hikvision import camera_native as native
from localcamhub_app.cameras.hikvision import camera_native_playback as wire
from localcamhub_app.cameras.hikvision import camera_native_playback_config as config
import native_control_test_support as support

FIXTURE = Path(__file__).resolve().parent / 'fixtures' / 'test_playback_config_sdk_fixtures.json'
DATA = json.loads(FIXTURE.read_text(encoding='utf-8'))
VERIFIED_GETS = {row['sdk']: row for row in DATA['gets'].values() if row['result'] == 'verified'}
VERIFIED_SETS = {row['sdk']: row for row in DATA['sets'].values() if row['result'] == 'verified'}


class Stub:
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


def get_row_for(row):
    return DATA['gets'].get(row['name'].replace('_SET_', '_GET_', 1))


def set_inputs(row, get_row):
    keep = struct.pack('<I', row['abi_size'])
    if get_row is not None and get_row['result'] == 'verified':
        keep = keep if get_view(get_row, 0)[:4] == keep else b''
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
            self.assertEqual([list(s) for s in spec['view']], row['view'])
        for number, row in VERIFIED_SETS.items():
            spec = config.SETS[number]
            self.assertEqual((spec['wire'], spec['family'], spec['channel'], spec['abi_size'], spec['body_size']),
                             (row['wire'], row['family'], row['channel'], row['abi_size'], row['body_size']))
            self.assertEqual([list(s) for s in spec['serialize']], row['serialize'])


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
            for channel, key in ((1, 'requests_ch1'), (2, 'requests_ch2')):
                with self.subTest(command=row['name'], channel=channel):
                    self.assertEqual(compared(config.request(Stub(), config.GETS[number], channel)), expected(row['ack_only'][key][0]))

    def test_set_requests_match_the_sdk_requests(self):
        for number, row in VERIFIED_SETS.items():
            get_row = get_row_for(row)
            abi = get_view(get_row, 0) if get_row and get_row['result'] == 'verified' else \
                struct.pack('<I', row['abi_size']) + bytes(row['abi_size'] - 4)
            for channel in (1, 2):
                with self.subTest(command=row['name'], channel=channel):
                    packet = config.request(Stub(), config.SETS[number], channel, config.wire_body(number, abi))
                    self.assertEqual(compared(packet), expected(row['first_structure'][str(channel)]['requests'][0]))

    def test_unverified_rows_are_not_generated(self):
        for table, rows in ((config.GETS, DATA['gets']), (config.SETS, DATA['sets'])):
            for row in rows.values():
                if row['result'] != 'verified':
                    self.assertNotIn(row['sdk'], table)


class NoIO:
    def __getattr__(self, name):
        raise AssertionError('device touched')


class Policy(unittest.TestCase):
    def test_writes_need_the_private_opt_in_first(self):
        for value in (False, 1, None, 'yes'):
            with self.subTest(value=value), self.assertRaises(wire.WriteBlocked):
                config.write(NoIO(), 'not even a number', None, None, _allow_write=value)

    def test_secret_reads_need_opt_in_before_io(self):
        secret = [n for n, spec in config.GETS.items() if config.secret_bearing(spec['name'])]
        self.assertIn(6303, secret)
        for number in secret:
            with self.subTest(number=number), self.assertRaises(config.SecretOptIn):
                config.read(NoIO(), number)
        with self.assertRaises(wire.UnmeasuredWire):
            config.read(NoIO(), 999999)

    def test_secret_writes_need_opt_in_before_io(self):
        secret = [n for n, spec in config.SETS.items() if config.secret_bearing(spec['name'])]
        self.assertTrue({6304, 6322} <= set(secret), secret)  # CLOUD_STORAGE, RECORDINGHOST
        for number in secret:
            abi = bytes(config.SETS[number]['abi_size'])
            for value in (False, 1, None, 'yes'):
                with self.subTest(number=number, value=value), self.assertRaises(config.SecretOptIn):
                    config.write(NoIO(), number, 1, abi, _allow_write=True, _allow_secret_bytes=value)
        with self.assertRaises(wire.WriteBlocked):  # the write gate still comes first
            config.write(NoIO(), secret[0], 1, b'', _allow_secret_bytes=True)

    def test_shapes_fail_closed(self):
        number, spec = next(iter(config.GETS.items()))
        for body in (b'', bytes(spec['wire_size'] - 1), bytes(spec['wire_size'] + 1)):
            with self.assertRaises(wire.UnmeasuredReply):
                config.sdk_view(number, body)
        number, spec = next(iter(config.SETS.items()))
        with self.assertRaises(wire.PlaybackError):
            config.wire_body(number, bytes(spec['abi_size'] + 1))


def plain_get():
    for number, spec in sorted(config.GETS.items()):
        if not config.secret_bearing(spec['name']) and spec['channel'] == 'none':
            return number, spec
    raise unittest.SkipTest('no plain verified GET')


class Loopback(unittest.TestCase):
    def test_read_returns_the_sdk_view(self):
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

    def test_status_13_is_unsupported(self):
        number, spec = plain_get()
        with support.no_vendor_sdk(), support.FakeCamera(status={spec['wire']: 13}):
            device = native.Session(support.ROW).login()
            try:
                with self.assertRaises(config.Unsupported):
                    config.read(device, number)
            finally:
                device.close()

    def test_write_single_attempt(self):
        number, spec = sorted(config.SETS.items())[0]
        abi = struct.pack('<I', spec['abi_size']) + bytes(spec['abi_size'] - 4)
        for status, error in ((1, None), (0, wire.WriteRejected)):
            with self.subTest(status=status), support.no_vendor_sdk(), support.FakeCamera(status={spec['wire']: status}) as camera:
                device = native.Session(support.ROW).login()
                try:
                    if error is None:
                        self.assertTrue(config.write(device, number, 1, abi, _allow_write=True)['acknowledged'])
                    else:
                        with self.assertRaises(error):
                            config.write(device, number, 1, abi, _allow_write=True)
                finally:
                    device.close()
                self.assertEqual(sum(1 for entry in camera.log if entry[0] == spec['wire']), 1)


if __name__ == '__main__':
    unittest.main()
