# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Undocumented PTZ structures vs the original SDK (test_ptz_sdk_extended_fixtures.json).

The fixture was captured by tools/ptz_sdk_capture_extended.py: original HCNetSDK V6.1.9.4
on a loopback fake device, synthetic inputs only. Never loads the SDK, never a camera.
"""
import json
from pathlib import Path
import struct
import unittest
from localcamhub_app.cameras.hikvision import camera_native_ptz_config as config
from localcamhub_app.cameras.hikvision import camera_native_ptz_layouts as table
from localcamhub_app.cameras.hikvision import camera_native_ptz_measured as measured
import native_ptz_test_support as fake
from localcamhub_app.cameras.sd_recordings import RecordingError

DATA = json.loads((Path(__file__).resolve().parent / 'fixtures' / 'test_ptz_sdk_extended_fixtures.json').read_text(encoding='utf-8'))


class Header:
    """The native 32-byte header as camera_native.Session.command builds it (auth not compared)."""
    def command(self, number, tail=b''):
        return struct.pack('!4I', 32 + len(tail), 0x63000000, 0, number) + bytes(16) + tail


def fields(packet):
    return {k: v for k, v in fake.fields(packet).items()}


def reply(spec, payload):
    kind = spec['reply']
    if kind[0] == 'dvr':
        head = {'dword': struct.pack('!I', kind[2]), 'word': struct.pack('!HH', kind[2], 0), 'none': b''}[kind[1]]
        return head + payload
    return struct.pack('!I', kind[1]) + payload + struct.pack('!I', 1)


class Provenance(unittest.TestCase):
    def test_synthetic_loopback_capture(self):
        self.assertTrue(DATA['loopback_peer_only']); self.assertTrue(DATA['synthetic_only'])
        self.assertEqual(DATA['login_mode'], 'synthetic')

    def test_generated_table_holds_exactly_the_verified_rows(self):
        self.assertEqual(set(table.GETS), {n for n, r in DATA['gets'].items() if r['result'] == 'verified'})
        self.assertEqual(set(table.SETS), {n for n, r in DATA['sets'].items() if r['result'] == 'verified'})
        for name in set(table.GETS) | set(table.SETS):
            self.assertIn(name, config.COMMANDS)
            self.assertNotIn(name, config.PROFILES)


class Gets(unittest.TestCase):
    def test_requests_match_the_sdk_for_two_channels(self):
        for name, row in DATA['gets'].items():
            if name not in table.GETS:
                continue
            for channel, key in ((1, 'tail_ch1_hex'), (2, 'tail_ch2_hex')):
                if channel == 2 and row['request']['tail_ch1_hex'] == row['request']['tail_ch2_hex'] and not row['request']['ch30']:
                    # The SDK does not transmit the channel here: native refuses channel 2.
                    with self.assertRaises(ValueError):
                        measured.get_packet(Header(), name, channel)
                    continue
                got = fields(measured.get_packet(Header(), name, channel))
                self.assertEqual(got['tail_hex'], row['request'][key], name)
                self.assertEqual((got['command'], got['family']), (row['request']['command'], row['request']['family']), name)
                self.assertEqual(got['channel_30'], channel if row['request']['ch30'] else 0, name)

    def test_views_equal_the_sdk_output_on_random_and_edge_bodies(self):
        compared = 0
        for name, row in DATA['gets'].items():
            if name not in table.GETS:
                continue
            spec = table.GETS[name]
            self.assertEqual(row['mismatches'], 0, name); self.assertGreaterEqual(row['checked'], 6, name)
            for check in row['checks']:
                abi, status = measured.view(name, reply(spec, bytes.fromhex(check['payload_hex'])))
                self.assertEqual(abi.hex(), check['sdk_abi_hex'], name); compared += 1
                self.assertEqual(status, 1 if spec['reply'][0] == 'item' else None)
        self.assertGreater(compared, 40)

    def test_unmeasured_reply_shapes_are_refused(self):
        for name, spec in table.GETS.items():
            size = spec['reply'][2] - len(reply(spec, b'')) if spec['reply'][0] == 'dvr' else spec['reply'][1] - 4
            good = reply(spec, bytes(size))
            self.assertEqual(len(measured.view(name, good)[0]), spec['abi_size'])
            for bad in (good + b'\0', good[:-1], b''):
                with self.assertRaises(RecordingError, msg=name):
                    measured.view(name, bad)


class Sets(unittest.TestCase):
    def test_requests_and_serialization_equal_the_sdk(self):
        compared = 0
        for name, row in DATA['sets'].items():
            if name not in table.SETS:
                continue
            spec = table.SETS[name]; self.assertEqual(row['mismatches'], 0, name)
            zero = struct.pack('<I', spec['abi_size']) + bytes(spec['abi_size'] - 4)
            for channel, key in ((1, 'tail_ch1_hex'), (2, 'tail_ch2_hex')):
                if channel == 2 and row['request']['tail_ch1_hex'] == row['request']['tail_ch2_hex'] and not row['request']['ch30']:
                    with self.assertRaises(ValueError):
                        measured.set_packet(Header(), name, channel, zero)
                    continue
                got = fields(measured.set_packet(Header(), name, channel, zero if 'POINT' not in name else bytes(8)))
                if 'POINT' not in name:
                    self.assertEqual(got['tail_hex'], row['request'][key], name)
                self.assertEqual((got['command'], got['family'], got['channel_30']),
                                 (row['request']['command'], row['request']['family'], channel if row['request']['ch30'] else 0), name)
            for check in row['checks']:
                abi = bytes.fromhex(check['abi_hex'])
                try:
                    body = measured.set_body(name, 1, abi)
                except ValueError:
                    self.assertTrue('POINT' in name or struct.unpack_from('<I', abi)[0] != spec['abi_size'], name); continue
                self.assertEqual(body[4 if spec['channel_prefix'] else 0:].hex(), check['sdk_tail_hex'], name); compared += 1
        self.assertGreater(compared, 40)

    def test_ptz_point_conversion(self):
        row = DATA['sets']['NET_DVR_SET_PTZ_POINT']
        self.assertEqual((row['result'], row['mismatches']), ('verified', 0)); self.assertGreater(row['checked'], 4000)
        for n in range(0, 6553):  # rounded branch: every float32 n/1000 gives n back
            self.assertEqual(measured.thousandths(struct.unpack('<f', struct.pack('<f', n / 1000))[0]), n)
        for bad in (-0.001, 65.536, float('nan'), float('inf')):
            with self.assertRaises(ValueError):
                measured.set_body('NET_DVR_SET_PTZ_POINT', 1, struct.pack('<ff', bad, 1.0))


class Loopback(unittest.TestCase):
    def test_read_through_config_and_write_gates(self):
        name = 'NET_DVR_GET_PTZLOCKCFG'
        spec = table.GETS[name]; body = reply(spec, bytes([1]) + bytes(spec['reply'][2] - 5))
        with fake.session(reads={spec['request']['command']: body}) as (camera, device):
            got = config.read(device, name, 1)
            self.assertEqual(got['abi'], measured.view(name, body)[0]); self.assertEqual(got['abi'][4], 1)
            self.assertEqual(fields(camera.sent()[-1])['tail_hex'], '00000001')
            for call in (lambda: config.write(device, 'NET_DVR_SET_PTZLOCKCFG', 1, got['revision'], got['abi']),
                         lambda: measured.write(device, 'NET_DVR_SET_PTZLOCKCFG', 'bad', None, None),
                         lambda: config.write(device, 'NET_DVR_SET_PTZ_POINT', 1, got['revision'], bytes(8), _allow_write=True)):
                with self.assertRaises(config.PtzWriteBlocked):
                    call()
            self.assertEqual(len(camera.sent()), 1)

    def test_guarded_write_rereads_and_never_retries(self):
        get = table.GETS['NET_DVR_GET_PTZ_CTRL_INFO']; put = table.SETS['NET_DVR_SET_PTZ_CTRL_INFO']
        start = reply(get, bytes(get['reply'][2] - 4))
        sets = {put['request']['command']: (get['request']['command'], 4)}
        target = struct.pack('<II', put['abi_size'], 5) + bytes(put['abi_size'] - 8)
        with fake.session(reads={get['request']['command']: start}, sets=sets) as (camera, device):
            before = config.read(device, 'NET_DVR_GET_PTZ_CTRL_INFO', 1)
            outcome = config.write(device, 'NET_DVR_SET_PTZ_CTRL_INFO', 1, before['revision'], target, _allow_write=True)
            self.assertTrue(outcome['verified']); self.assertEqual(len(camera.sent(put['request']['command'])), 1)
            sent = fields(camera.sent(put['request']['command'])[0])
            self.assertEqual(sent['tail_hex'], measured.set_body('NET_DVR_SET_PTZ_CTRL_INFO', 1, target).hex())
            self.assertEqual(config.read(device, 'NET_DVR_GET_PTZ_CTRL_INFO', 1)['abi'], target)
            with self.assertRaisesRegex(RecordingError, 'cambiate'):
                config.write(device, 'NET_DVR_SET_PTZ_CTRL_INFO', 1, before['revision'], target, _allow_write=True)
            self.assertEqual(len(camera.sent(put['request']['command'])), 1)
        with fake.session(reads={get['request']['command']: start}, sets=sets) as (camera, device):
            camera.reply[put['request']['command']] = 'close'
            before = config.read(device, 'NET_DVR_GET_PTZ_CTRL_INFO', 1)
            with self.assertRaises(config.PtzWriteOutcome) as raised:
                config.write(device, 'NET_DVR_SET_PTZ_CTRL_INFO', 1, before['revision'], target, _allow_write=True)
            self.assertEqual(raised.exception.outcome['ack'], 'uncertain'); self.assertEqual(len(camera.sent(put['request']['command'])), 1)

    def test_sent_view_matches_the_get_view_for_every_pair(self):
        for name in table.SETS:
            spec = table.SETS[name]
            abi = struct.pack('<ff', 1.5, 2.25) if 'POINT' in name else struct.pack('<I', spec['abi_size']) + bytes(spec['abi_size'] - 4)
            self.assertIsNotNone(measured.sent_view(name, 1, abi), name)


if __name__ == '__main__':
    unittest.main()
