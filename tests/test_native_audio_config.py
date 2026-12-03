# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""AUDIO/VOICE configuration layouts against the original-SDK capture fixture.

The fixture was recorded by tools/audio_config_sdk_capture.py from HCNetSDK V6.1.9.4
on a loopback fake peer with synthetic data. These tests never load the DLL and
never contact a camera: they regenerate the same synthetic inputs, compare native
outputs with the SDK's (sha256) and native requests with the captured ones (tail,
size, command, family, header bytes 30:32).
"""
import json
from pathlib import Path
import struct
import unittest
from localcamhub_app.cameras.hikvision import camera_native as native
from localcamhub_app.cameras.hikvision import camera_native_audio_config as audio
from localcamhub_app.cameras.hikvision import camera_native_maintenance_config as layout
import native_control_test_support as support

FIXTURE = Path(__file__).resolve().parent / 'fixtures' / 'test_audio_config_sdk_capture_fixtures.json'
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


def get_view(get_row, seed):
    size = get_row['size']
    return audio.sdk_view(get_row['sdk'], layout.synthetic_body(get_row['sdk'], seed, size['wire_size'], size['header']))


def get_row_for(row):
    return DATA['gets'].get(row['name'].replace('_SET_', '_GET_', 1))


def set_inputs(row):
    get_row = get_row_for(row)
    keep = struct.pack('<I', row['abi_size'])
    keep = keep if get_view(get_row, 0)[:4] == keep else b''
    for item in row['checks']:
        if item['input'] == 'ones':
            data = bytearray(b'\xff' * row['abi_size']); data[:len(keep)] = keep
            yield item, bytes(data)
        else:
            yield item, get_view(get_row, int(item['input'].rsplit('seed', 1)[1]))


class Fixture(unittest.TestCase):
    def test_capture_was_synthetic_and_loopback_only(self):
        self.assertTrue(DATA['loopback_peer_only']); self.assertTrue(DATA['synthetic_only']); self.assertTrue(DATA['no_camera_contacted'])
        self.assertEqual(len(DATA['gets']) + len(DATA['sets']), 26)

    def test_generated_layouts_are_exactly_the_verified_rows(self):
        self.assertEqual(set(audio.GETS), set(VERIFIED_GETS)); self.assertEqual(set(audio.SETS), set(VERIFIED_SETS))
        for number, row in VERIFIED_GETS.items():
            spec = audio.GETS[number]
            self.assertEqual((spec['wire'], spec['family'], spec['channel'], spec['wire_size'], spec['header'], spec['abi_size']),
                             (row['wire'], row['family'], row['channel'], row['size']['wire_size'], row['size']['header'], row['size']['abi_size']))
            self.assertEqual([list(s) for s in spec['view']], row['view'])
        for number, row in VERIFIED_SETS.items():
            self.assertEqual([list(s) for s in audio.SETS[number]['serialize']], row['serialize'])

    def test_not_done_identifiers_are_the_unverified_ones(self):
        done = set(audio.known())
        for row in list(DATA['gets'].values()) + list(DATA['sets'].values()):
            with self.subTest(name=row['name']):
                if row['sdk'] in done:
                    self.assertTrue(row['result'] == 'verified' or row['sdk'] in (audio.AUDIO_NAME_GET, audio.AUDIOCHAN_SET))
                else:
                    self.assertIn(row['sdk'], audio.NOT_DONE)
                    self.assertIn(row['result'], ('no_single_request', 'structure_size_unknown'))


class SdkComparison(unittest.TestCase):
    def test_get_views_reproduce_the_sdk_outputs(self):
        for number, row in VERIFIED_GETS.items():
            size, header = row['size']['wire_size'], row['size']['header']
            for item in row['checks']:
                if item['input'] == 'ones':
                    body = bytearray(b'\xff' * size); prefix = layout.header_bytes(header, size); body[:len(prefix)] = prefix
                    body = bytes(body)
                else:
                    body = layout.synthetic_body(number, int(item['input'][4:]), size, header)
                with self.subTest(command=row['name'], input=item['input']):
                    self.assertEqual(layout.digest(audio.sdk_view(number, body)), item['sdk_sha256'])

    def test_set_serializations_reproduce_the_sdk_outputs(self):
        for number, row in VERIFIED_SETS.items():
            for item, abi in set_inputs(row):
                with self.subTest(command=row['name'], input=item['input']):
                    self.assertEqual(layout.digest(audio.wire_body(number, abi)), item['sdk_sha256'])

    def test_audiochan_set_parses_address_text_like_the_sdk(self):
        row = DATA['sets']['NET_DVR_SET_AUDIOCHAN_CFG']
        self.assertEqual(row['result'], 'serialize_mismatch')  # byte map alone cannot express text parsing
        checked = 0
        for item in row['checks']:
            if item['input'].startswith('sdk_view_of_synthetic_get_seed'):
                abi = get_view(DATA['gets']['NET_DVR_GET_AUDIOCHAN_CFG'], int(item['input'].rsplit('seed', 1)[1]))
                self.assertEqual(layout.digest(audio.wire_body(1321, abi)), item['sdk_sha256']); checked += 1
        self.assertEqual(checked, 3)
        abi = bytearray(get_view(DATA['gets']['NET_DVR_GET_AUDIOCHAN_CFG'], 1))
        for bad in (b'01.2.3.4', b'1.2.3', b'not-an-ip'):
            text = bytearray(abi); text[16:32] = bad.ljust(16, b'\0')
            with self.subTest(text=bad), self.assertRaises(audio.AudioConfigError):
                audio.wire_body(1321, bytes(text))

    def test_get_requests_match_the_sdk_requests(self):
        for number, row in list(VERIFIED_GETS.items()) + [(3385, DATA['gets']['NET_DVR_GET_AUDIO_NAME'])]:
            spec = audio.AUDIO_NAME_SPEC if number == 3385 else audio.GETS[number]
            for channel, key in ((1, 'requests_ch1'), (2, 'requests_ch2')):
                with self.subTest(command=row['name'], channel=channel):
                    self.assertEqual(compared(audio.request(Stub(), spec, channel)), expected(row['ack_only'][key][0]))

    def test_set_requests_match_the_sdk_requests(self):
        rows = list(VERIFIED_SETS.items()) + [(1321, DATA['sets']['NET_DVR_SET_AUDIOCHAN_CFG'])]
        for number, row in rows:
            spec = audio.AUDIOCHAN_SPEC if number == 1321 else audio.SETS[number]
            abi = get_view(get_row_for(row), 0)
            for channel in (1, 2):
                with self.subTest(command=row['name'], channel=channel):
                    packet = audio.request(Stub(), spec, channel, audio.wire_body(number, abi))
                    self.assertEqual(compared(packet), expected(row['first_structure'][str(channel)]['requests'][0]))

    def test_audio_name_view_is_empty_like_the_sdk(self):
        probe = DATA['gets']['NET_DVR_GET_AUDIO_NAME']['empty_view_probe']
        for item in probe:
            with self.subTest(size=item['wire_size']):
                body = bytes((i * 7 + 3) & 255 for i in range(item['wire_size']))
                if item['SDK_bool']:
                    self.assertEqual((item['bytes_returned'], item['buffer_touched']), (0, False))
                    self.assertEqual(audio.sdk_view(3385, body), b'')
                else:
                    with self.assertRaises(audio.AudioConfigError) as caught:
                        audio.sdk_view(3385, body)
                    self.assertEqual(caught.exception.sdk_error, item['SDK_error'])


class Policy(unittest.TestCase):
    class NoIO:
        def __getattr__(self, name):
            raise AssertionError('device touched')

    def test_write_gate_is_checked_before_any_argument(self):
        for value in (False, 1, None, 'yes'):
            with self.subTest(value=value), self.assertRaises(audio.WriteBlocked):
                audio.write(self.NoIO(), 'not-a-number', object(), None, _allow_write=value)

    def test_not_done_and_unknown_identifiers_send_nothing(self):
        for number in list(audio.NOT_DONE) + [999999]:
            with self.subTest(number=number), self.assertRaises(audio.NotMeasured):
                audio.read(self.NoIO(), number)
            with self.assertRaises(audio.NotMeasured):
                audio.write(self.NoIO(), number, 1, b'', _allow_write=True)

    def test_reply_shape_and_structure_size_fail_closed(self):
        for number, spec in audio.GETS.items():
            for body in (b'', bytes(spec['wire_size'] - 1), bytes(spec['wire_size'] + 1)):
                with self.subTest(number=number, size=len(body)), self.assertRaises(audio.AudioConfigError):
                    audio.sdk_view(number, body)
        for number, spec in audio.SETS.items():
            with self.assertRaises(audio.AudioConfigError):
                audio.wire_body(number, bytes(spec['abi_size'] + 1))
        with self.assertRaises(audio.AudioConfigError):
            audio.request(Stub(), audio.GETS[6351], 0)


class Loopback(unittest.TestCase):
    def test_read_and_single_write_on_loopback(self):
        number, spec = 6355, audio.GETS[6355]
        body = layout.synthetic_body(number, 1, spec['wire_size'], spec['header'])
        with support.no_vendor_sdk(), support.FakeCamera(blobs={spec['wire']: body}, status={audio.SETS[6356]['wire']: 1}) as camera:
            device = native.Session(support.ROW).login()
            try:
                view = audio.read(device, number, 1)
                outcome = audio.write(device, 6356, 1, view, _allow_write=True)
            finally:
                device.close()
        self.assertEqual(view, audio.sdk_view(number, body)); self.assertTrue(outcome['acknowledged'])
        self.assertFalse(outcome['device_state_verified']); self.assertEqual(camera.bad_auth, 0)
        sent = [entry for entry in camera.log if entry[0] == audio.SETS[6356]['wire']]
        self.assertEqual(len(sent), 1); self.assertEqual(sent[0][1], struct.pack('!I', 1) + audio.wire_body(6356, view))

    def test_rejected_write_is_reported_and_not_retried(self):
        wire = audio.SETS[6370]['wire']
        abi = get_view(DATA['gets']['NET_DVR_GET_AUDIOOUT_VOLUME_CFG'], 2)
        with support.no_vendor_sdk(), support.FakeCamera(status={wire: 0}) as camera:
            device = native.Session(support.ROW).login()
            try:
                with self.assertRaises(audio.AudioConfigError) as caught:
                    audio.write(device, 6370, 1, abi, _allow_write=True)
            finally:
                device.close()
        self.assertTrue(caught.exception.sent); self.assertEqual(caught.exception.sdk_error, 9)
        self.assertEqual(sum(1 for entry in camera.log if entry[0] == wire), 1)

    def test_status_13_is_sdk_error_23(self):
        wire = audio.GETS[9118]['wire']
        with support.no_vendor_sdk(), support.FakeCamera(status={wire: 13}):
            device = native.Session(support.ROW).login()
            try:
                with self.assertRaises(audio.AudioConfigError) as caught:
                    audio.read(device, 9118, 1)
            finally:
                device.close()
        self.assertEqual(caught.exception.sdk_error, 23)


if __name__ == '__main__':
    unittest.main()
