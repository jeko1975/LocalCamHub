# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Native PTZ serializers vs the original SDK, from test_ptz_sdk_fixtures.json.

The fixture was captured by tools/ptz_sdk_capture.py: original HCNetSDK V6.1.9.4 on a
loopback fake device, synthetic inputs only. This test never loads the SDK. Compared:
command word, size, family word, channel at header bytes 30:32 and tail; NOT the auth
word or bytes 24:30 (the SDK's login variant differs from the native one).
"""
import json
from pathlib import Path
import struct
import unittest
from localcamhub_app.cameras.hikvision import camera_native_ptz as ptz
from localcamhub_app.cameras.hikvision import camera_native_ptz_api as api
from localcamhub_app.cameras.hikvision import camera_native_ptz_config as config
from localcamhub_app.cameras.hikvision import camera_native_ptz_struct as layouts

FIXTURE = Path(__file__).resolve().parent / 'fixtures' / 'test_ptz_sdk_fixtures.json'
DATA = json.loads(FIXTURE.read_text(encoding='utf-8'))
CASES = DATA['cases']


class Header:
    """Builds the native 32-byte header the way camera_native.Session.command does."""
    def command(self, number, tail=b''):
        return struct.pack('!4I', 32 + len(tail), 0x63000000, 0, number) + bytes(16) + tail


def fields(packet):
    size, family, _, number = struct.unpack_from('!4I', packet)
    return {'command': number, 'size': size, 'family': family, 'channel_30': struct.unpack_from('!H', packet, 30)[0],
            'tail_hex': packet[32:].hex()}


def native_move(number, body):
    return fields(Header().command(number, body))


def cases(group, api_name=None, label=None):
    return [c for c in CASES if c['group'] == group and (api_name is None or c['api'] == api_name) and (label is None or c.get('label') == label)]


class Fixture(unittest.TestCase):
    def test_fixture_is_synthetic_and_complete(self):
        self.assertEqual(DATA['login_mode'], 'synthetic')
        self.assertGreater(len(CASES), 300)
        for case in CASES:
            for request in case['requests']:
                self.assertEqual(set(request), {'command', 'size', 'family', 'channel_30', 'tail_hex'})


class Movement(unittest.TestCase):
    def check(self, case, payload):
        self.assertEqual(case['ok'], 1); self.assertEqual(len(case['requests']), 1)
        self.assertEqual(case['requests'][0], native_move(*payload), case['args'])

    def test_control_speed_preset_cruise_track_match_where_native_accepts(self):
        compared = refused = 0
        for group, build in (('move', lambda a: ptz.move_payload(a[0], a[1], bool(a[2]))),
                             ('speed', lambda a: ptz.move_payload(a[0], a[1], bool(a[2]), a[3])),
                             ('preset', lambda a: ptz.preset_payload(*a)),
                             ('cruise', lambda a: ptz.cruise_payload(*a)),
                             ('track', lambda a: ptz.track_payload(*a))):
            for case in cases(group):
                try:
                    payload = build(case['args'])
                except ValueError:
                    # The SDK forwards these unchecked; the native candidate refuses them locally.
                    refused += 1; self.assertEqual(len(case['requests']), 1); continue
                self.check(case, payload); compared += 1
        self.assertGreaterEqual(compared, 190); self.assertGreater(refused, 20)

    def test_handle_variants_fail_locally_in_the_sdk_without_traffic(self):
        found = cases('handle_invalid')
        self.assertEqual(len(found), 14)
        for case in found:
            self.assertEqual((case['ok'], case['error'], case['requests']), (0, 12, []))


class OtherFunctions(unittest.TestCase):
    def one(self, case):
        self.assertEqual(case['ok'], 1); self.assertEqual(len(case['requests']), 1)
        return case['requests'][0]

    def test_transparent_ptz(self):
        for case in cases('trans'):
            body = api.PtzApi.trans_ptz_body(case['args'][0], bytes.fromhex(case['input_hex']))
            self.assertEqual(self.one(case), fields(config.request(Header(), api.TRANS_PTZ, body)))

    def test_sel_zoom_in(self):
        compared = 0
        for case in cases('selzoom'):
            frame = layouts.POINT_FRAME.decode(bytes.fromhex(case['input_hex']))
            try:
                body = api.PtzApi.sel_zoom_in_body(case['args'][0], frame)
            except ValueError:
                continue
            self.assertEqual(self.one(case), fields(config.request(Header(), api.SEL_ZOOM_IN, body))); compared += 1
        self.assertEqual(compared, 2)

    def test_ctrl_and_lens(self):
        for case in cases('ctrl') + cases('lens'):
            channel = case['args'][0]; body = struct.pack('!I', channel)
            number, ch30 = {'NET_DVR_GetPTZCtrl_Other': (api.GET_PTZ_CTRL, None), 'NET_DVR_FocusOnePush': (api.FOCUS_ONE_PUSH, channel),
                            'NET_DVR_ResetLens': (api.RESET_LENS, None)}[case['api']]
            self.assertEqual(self.one(case), fields(config.request(Header(), number, body, ch30)))

    def test_get_ptz_cruise_request_and_identity_reply(self):
        compared = 0
        for case in cases('cruise_get'):
            channel, route = case['args']
            if not 1 <= route <= 32:
                with self.assertRaises(ValueError):
                    ptz.integer(route, 1, 32)
                continue
            body = struct.pack('!II', channel, route)
            self.assertEqual(self.one(case), fields(config.request(Header(), api.GET_PTZ_CRUISE, body, channel)))
            self.assertEqual(case['output_hex'], case['reply_hex']); compared += 1
        self.assertEqual(compared, 2)

    def test_ptz_protocol_replies(self):
        checked = 0
        for case in cases('protocol'):
            if 'output_hex' not in case:
                continue
            extended = case['api'] == 'NET_DVR_GetPTZProtocol_Ex'
            reply = bytes.fromhex(case['reply_wire_hex']); output = bytes.fromhex(case['output_hex'])
            if len(reply) != api.PROTOCOL_WIRE:
                self.assertEqual(case['ok'], 0); continue
            self.assertEqual(case['ok'], 1)
            if extended and struct.unpack_from('!I', reply, 4)[0] > layouts.PTZ_PROTOCOL_NUM:
                with self.assertRaises(layouts.StructError):
                    api.protocol_abi(reply, extended=True)
                continue
            abi = api.protocol_abi(reply, extended=extended)
            # Plain variant leaves the caller's byRes bytes untouched; the native view zeroes them.
            self.assertEqual(abi if extended else abi[:-8], output if extended else output[:-8]); checked += 1
        self.assertEqual(checked, 3)
        requests = {c['api']: c['requests'][0] for c in cases('protocol') if 'output_hex' not in c}
        self.assertEqual(requests['NET_DVR_GetPTZProtocol'], fields(config.request(Header(), api.GET_PTZ_PROTOCOL, b'')))
        self.assertEqual(requests['NET_DVR_GetPTZProtocol_Ex'], fields(config.request(Header(), api.GET_PTZ_PROTOCOL_EX, struct.pack('!I', 1))))

    def test_ptz_position_get_and_set(self):
        compared = 0
        for case in cases('position'):
            channel, position = case['args']
            if position > 255:
                self.assertEqual((case['ok'], case['error'], case['requests']), (0, 17, []))
                with self.assertRaises(ValueError):
                    api.position_tail(channel, position)
                continue
            if case['api'] == 'NET_DVR_GetPtzPosition':
                expected = fields(config.request(Header(), api.GET_PTZ_POSITION, api.position_tail(channel, position)))
                self.assertEqual(bytes.fromhex(case['output_hex']), layouts.PTZ_POSITION.from_wire(bytes.fromhex(case['reply_wire_hex'])))
            else:
                values = layouts.PTZ_POSITION.decode(bytes.fromhex(case['input_hex']))
                body = api.position_tail(channel, position) + layouts.PTZ_POSITION.to_wire(layouts.PTZ_POSITION.encode(values))
                expected = fields(config.request(Header(), api.SET_PTZ_POSITION, body))
            self.assertEqual(self.one(case), expected); compared += 1
        self.assertEqual(compared, 4)


class Configuration(unittest.TestCase):
    def test_get_requests_and_reply_conversions(self):
        converted = 0
        for case in cases('config_get_probe') + cases('config_get'):
            name = case['label']; found = config.PROFILES.get(name)
            if found is None:
                continue
            channel = 1
            expected = fields(config.request(Header(), found.number, config.tail(found, channel), channel if found.ch30 else None))
            self.assertEqual(case['requests'], [expected], name)
            if case['group'] == 'config_get':
                self.assertEqual(case['ok'], 1, name)
                abi = config.wire_to_abi(config.COMMANDS[name].layout, found, bytes.fromhex(case['reply_wire_hex']))
                self.assertEqual(abi.hex(), case['output_hex'], name); converted += 1
        self.assertEqual(converted, 6 + 6 + 2 + 2)

    def test_accepted_reply_sizes_match_profiles(self):
        for case in cases('config_get_probe'):
            found = config.PROFILES.get(case['label'])
            if found is None or found.form == 'plain':
                continue
            self.assertEqual(case['accepted_replies'], [[found.form, found.size]], case['label'])

    def test_set_requests(self):
        compared = 0
        for case in cases('config_set'):
            name = case['label']; channel = case.get('channel', 1); abi = bytes.fromhex(case['input_hex'])
            found = config.PROFILES[name]
            self.assertEqual(case['ok'], 1)
            if found.tail == 'none' and channel != 1:
                # The SDK does not transmit lChannel here; native refuses instead of ignoring it.
                with self.assertRaises(ValueError):
                    config.set_packet(Header(), name, channel, abi)
                self.assertEqual(case['requests'][0]['channel_30'], 0)
                continue
            self.assertEqual(case['requests'], [fields(config.set_packet(Header(), name, channel, abi))], name); compared += 1
        self.assertEqual(compared, 2 + 2 + 3 + 3)

    def test_request_only_numbers_and_unsent_identifiers(self):
        seen = {}
        for case in cases('config_get_probe') + cases('config_get_device_probe') + cases('config_set_probe'):
            if case['requests']:
                seen.setdefault(case['label'], set()).update(r['command'] for r in case['requests'])
        for name, number in config.REQUEST_ONLY.items():
            self.assertEqual(seen.get(name), {number}, name)
        for name in config.COMMANDS:
            if name not in seen and name not in config.PROFILES:
                self.assertNotIn(name, config.REQUEST_ONLY)


if __name__ == '__main__':
    unittest.main()
