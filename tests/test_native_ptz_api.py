# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""SDK-shaped PTZ facade on a loopback TCP fake camera. No SDK, no real camera."""
import json
from pathlib import Path
import struct
import subprocess
import sys
import time
import unittest
from unittest.mock import patch
from localcamhub_app.cameras.hikvision import camera_native_ptz as ptz
from localcamhub_app.cameras.hikvision import camera_native_ptz_api as api
from localcamhub_app.cameras.hikvision import camera_native_ptz_struct as layouts
import native_control_test_support as support
import native_ptz_test_support as fake
from localcamhub_app.cameras.sd_recordings import RecordingError

ROOT = Path(__file__).resolve().parents[1]
FIXTURE_DIR = Path(__file__).resolve().parent / 'fixtures'
SDK = json.loads((FIXTURE_DIR / 'test_ptz_sdk_fixtures.json').read_text(encoding='utf-8'))['cases']
_SLEEP = time.sleep  # real sleep, kept before tests patch time.sleep
EXTENDED = json.loads((FIXTURE_DIR / 'test_ptz_sdk_extended_fixtures.json').read_text(encoding='utf-8'))
FRAME = {'xTop': 10, 'yTop': 20, 'xBottom': 100, 'yBottom': 120, 'bCounter': 0}


def sdk_request(api_name, args):
    case = next(c for c in SDK if c['api'] == api_name and c.get('args') == args and c['ok'])
    return case['requests'][0]


def position_values():
    values = layouts.blank(layouts.PTZ_POSITION); values['byEnable'] = 1; values['byPtzPositionName'] = b'GATE'.ljust(32, bytes(1))
    values['struPtzPos'] = {'wAction': 1, 'wPanPos': 0x1750, 'wTiltPos': 0x0789, 'wZoomPos': 0x0010}
    return values


class Gates(unittest.TestCase):
    def test_default_facade_sends_nothing_but_still_stops(self):
        with fake.session() as (camera, device), patch.object(api.ptz.time, 'sleep'):
            facade = api.PtzApi(device); handle = facade.open_preview_handle(1)
            blocked = [lambda: facade.ptz_control_other(1, 23, 0), lambda: facade.ptz_control(handle, 23, 0),
                       lambda: facade.ptz_control_with_speed_ex(handle, 23, 0, 3), lambda: facade.ptz_preset(handle, 39, 1),
                       lambda: facade.ptz_cruise_other(1, 37, 1, 0, 0), lambda: facade.ptz_cruise(handle, 30, 1, 1, 1),
                       lambda: facade.ptz_track_other(1, 36), lambda: facade.ptz_track_ex(handle, 34),
                       lambda: facade.ptz_sel_zoom_in_ex(1, FRAME), lambda: facade.ptz_sel_zoom_in(handle, FRAME),
                       lambda: facade.trans_ptz_other(1, b'\1'), lambda: facade.trans_ptz_ex(handle, b'\1'),
                       lambda: facade.get_ptz_ctrl_other(1), lambda: facade.get_ptz_ctrl(handle),
                       lambda: facade.focus_one_push(1), lambda: facade.reset_lens(1)]
            for call in blocked:
                with self.assertRaisesRegex(RecordingError, 'disabilitati'):
                    call()
            self.assertEqual(camera.sent(), [])
            self.assertTrue(facade.ptz_control(handle, 23, 1)['acknowledged'])
            self.assertTrue(facade.ptz_cruise_other(1, 38, 1, 0, 0)['acknowledged'])
            self.assertTrue(facade.ptz_track_other(1, 44)['acknowledged'])
            tails = [fake.fields(p)['tail_hex'] for p in camera.sent()]
            self.assertEqual(tails, ['00000001ffffffe8', '000000010000002601000000', '000000010000002c'])

    def test_write_gate_is_checked_before_arguments(self):
        with fake.session() as (camera, device):
            with self.assertRaises(api.PtzWriteBlocked):
                api.PtzApi(device, _allow_motion=True).set_ptz_position('bad', 'bad', None, None)
            self.assertEqual(camera.sent(), [])


HANDLE_ROWS = [r for r in EXTENDED['handles'] if 'api' in r and 'stream_reply' not in r and not r.get('after_stop')]


def native_handle_call(facade, handle, name, args):
    method = getattr(facade, api.FUNCTIONS[name])
    if name.startswith('NET_DVR_TransPTZ'):
        return method(handle, bytes.fromhex(args[0])[:args[1]])
    if name == 'NET_DVR_PTZSelZoomIn':
        return method(handle, FRAME)
    return method(handle, *args)


class Handles(unittest.TestCase):
    def test_sdk_handle_requests_with_a_live_preview(self):
        """Plain variants: _Other request on a new connection; _EX: same request on the preview socket."""
        self.assertEqual(len(HANDLE_ROWS), 2 * 26)
        for row in HANDLE_ROWS:
            self.assertEqual(row['ok'], 1, row['api'])
            self.assertEqual({r['socket'] for r in row['requests']}, {'stream' if row['api'].endswith('_EX') else 'new'}, row['api'])
        for channel, stream in ((1, 'main'), (2, 'sub')):
            rows = [r for r in HANDLE_ROWS if r['preview_channel'] == channel]
            with fake.session() as (camera, device), patch.object(api.ptz.time, 'sleep'), patch.object(api.time, 'sleep'):
                facade = api.PtzApi(device, _allow_motion=True); handle = facade.open_preview_handle(channel, stream)
                self.assertEqual(camera.opens[0][32:], api.preview.open_tail(api.preview.PreviewInfo(channel, stream)))
                for row in rows:
                    camera.ptz.clear(); camera.stream_log.clear()
                    native_handle_call(facade, handle, row['api'], row['args'])
                    expected = [{k: v for k, v in r.items() if k != 'socket'} for r in row['requests']]
                    stream_sent = self.wait_stream(camera, 1 if row['api'].endswith('_EX') else 0)
                    if row['api'].endswith('_EX'):
                        # A bounded start also sends the stop there and confirms it on a new socket.
                        self.assertEqual([fake.fields(p) for p in stream_sent[:1]], expected, row)
                    else:
                        self.assertEqual([fake.fields(p) for p in camera.sent()[:1]], expected, row)
                        self.assertEqual(stream_sent, [])
                facade.close_preview_handle(handle)

    @staticmethod
    def wait_stream(camera, count):
        for _ in range(200):
            if len(camera.stream_sent()) >= count:
                break
            _SLEEP(.01)
        _SLEEP(.02)
        return camera.stream_sent()

    def test_ex_start_is_bounded_and_the_stop_is_confirmed_on_an_independent_socket(self):
        with fake.session() as (camera, device), patch.object(api.ptz.time, 'sleep'), patch.object(api.time, 'sleep'):
            facade = api.PtzApi(device, _allow_motion=True); handle = facade.open_preview_handle(1)
            got = facade.ptz_control_with_speed_ex(handle, 21, 0, 7)
            self.assertEqual((got['sent_on_preview_socket'], got['acknowledged'], got['stop_acknowledged']), (True, False, True))
            tails = [fake.fields(p)['tail_hex'] for p in self.wait_stream(camera, 2)]
            self.assertEqual(tails, ['000000010000001500000007', '00000001ffffffea00000007'])
            self.assertEqual([fake.fields(p)['tail_hex'] for p in camera.sent()], ['00000001ffffffea00000007'])
            facade.close_preview_handle(handle)

    def test_ex_reads_no_reply_like_the_sdk(self):
        rows = [r for r in EXTENDED['handles'] if 'stream_reply' in r]
        self.assertEqual({r['stream_reply']: (r['ok'], r['returned_within_s'] != 'slow') for r in rows},
                         {'no_reply': (1, True), 'status0': (1, True), 'close': (1, True)})
        self.assertTrue(next(r for r in rows if r['stream_reply'] == 'status0')['reply_in_stream_callback'])
        with fake.session() as (camera, device):
            camera.stream_reply = struct.pack('!4I', 16, 1, 0, 0)
            seen = []
            facade = api.PtzApi(device); handle = facade.open_preview_handle(1, callback=lambda h, kind, data, user: seen.append(data))
            self.assertEqual(facade.ptz_control_ex(handle, 23, 1)['acknowledged'], False)
            for _ in range(200):
                if camera.stream_reply in b''.join(seen):
                    break
                _SLEEP(.01)
            self.assertIn(camera.stream_reply, b''.join(seen))  # delivered as stream data, as the SDK does
            facade.close_preview_handle(handle)

    def test_stopped_unknown_or_closed_handles_send_nothing(self):
        stopped = [r for r in EXTENDED['handles'] if r.get('after_stop')]
        self.assertTrue(stopped)
        for row in stopped:
            self.assertEqual((row['ok'], row['error'], row['requests']), (0, 12, []), row['api'])
        with fake.session() as (camera, device):
            facade = api.PtzApi(device, _allow_motion=True); handle = facade.open_preview_handle(1)
            facade.close_preview_handle(handle)
            for call in (lambda: facade.ptz_control(handle, 23, 1), lambda: facade.ptz_control_ex(handle, 23, 1),
                         lambda: facade.ptz_preset_ex(-1, 39, 1), lambda: facade.trans_ptz(True, b'\1'),
                         lambda: facade.close_preview_handle(handle), lambda: facade.attach_preview_handle(object())):
                with self.assertRaises(api.HandleError):
                    call()
            self.assertEqual(camera.sent(), []); self.assertEqual(camera.stream_sent(), [])


class Actuation(unittest.TestCase):
    def test_bounded_starts_and_sdk_requests(self):
        with fake.session() as (camera, device), patch.object(api.ptz.time, 'sleep'):
            facade = api.PtzApi(device, _allow_motion=True); handle = facade.open_preview_handle(1)
            facade.ptz_control_with_speed(handle, 21, 0, 7)
            self.assertEqual([fake.fields(p) for p in camera.sent()],
                             [sdk_request('NET_DVR_PTZControlWithSpeed_Other', [1, 21, 0, 7]),
                              {**sdk_request('NET_DVR_PTZControlWithSpeed_Other', [1, 21, 0, 7]), 'tail_hex': '00000001ffffffea00000007'}])
            camera.ptz.clear(); facade.ptz_cruise(handle, 37, 1, 0, 0)
            self.assertEqual([fake.fields(p) for p in camera.sent()],
                             [sdk_request('NET_DVR_PTZCruise_Other', [1, 37, 1, 0, 0]), sdk_request('NET_DVR_PTZCruise_Other', [1, 38, 1, 0, 0])])
            camera.ptz.clear(); facade.ptz_track(handle, 36)
            self.assertEqual([fake.fields(p) for p in camera.sent()],
                             [sdk_request('NET_DVR_PTZTrack_Other', [1, 36]), sdk_request('NET_DVR_PTZTrack_Other', [1, 44])])
            camera.ptz.clear(); facade.ptz_preset(handle, 39, 300)
            self.assertEqual([fake.fields(p) for p in camera.sent()], [sdk_request('NET_DVR_PTZPreset_Other', [1, 39, 300])])

    def test_arguments_the_sdk_forwards_unchecked_are_refused_locally(self):
        with fake.session() as (camera, device):
            facade = api.PtzApi(device, _allow_motion=True)
            for call in (lambda: facade.ptz_control_other(1, 99, 0), lambda: facade.ptz_control_with_speed_other(1, 21, 0, 0),
                         lambda: facade.ptz_control_with_speed_other(1, 21, 0, 8), lambda: facade.ptz_preset_other(1, 39, 0),
                         lambda: facade.ptz_preset_other(1, 39, 301), lambda: facade.ptz_cruise_other(1, 37, 1, 2, 3),
                         lambda: facade.ptz_track_other(1, 47), lambda: facade.ptz_control_other(1, 23, 2),
                         lambda: facade.ptz_sel_zoom_in_ex(1, {**FRAME, 'xTop': -1}), lambda: facade.trans_ptz_other(1, b''),
                         lambda: facade.trans_ptz_other(1, bytes(257)), lambda: facade.get_ptz_cruise(1, 33),
                         lambda: facade.get_ptz_position(1, 258)):
                with self.assertRaises(ValueError):
                    call()
            self.assertEqual(camera.sent(), [])

    def test_new_actuations_match_the_sdk_requests(self):
        with fake.session() as (camera, device):
            facade = api.PtzApi(device, _allow_motion=True)
            cases = [(lambda: facade.ptz_sel_zoom_in_ex(1, FRAME), 'NET_DVR_PTZSelZoomIn_EX', [1]),
                     (lambda: facade.trans_ptz_other(2, bytes.fromhex('e7eee7')), 'NET_DVR_TransPTZ_Other', [2]),
                     (lambda: facade.get_ptz_ctrl_other(2), 'NET_DVR_GetPTZCtrl_Other', [2]),
                     (lambda: facade.focus_one_push(2), 'NET_DVR_FocusOnePush', [2]),
                     (lambda: facade.reset_lens(2), 'NET_DVR_ResetLens', [2])]
            for call, name, args in cases:
                camera.ptz.clear()
                self.assertEqual(call(), {'acknowledged': True, 'physical_completion_verified': False})
                self.assertEqual([fake.fields(p) for p in camera.sent()], [sdk_request(name, args)], name)

    def test_unconfirmed_or_lost_actuation_is_never_retried(self):
        # Size 0 or 8 with status 1, a payload, fourth word 7: error 43/unmeasured for the SDK.
        for reply in ('close', support.frame(1, 0), support.frame(1, 1, b'x'), struct.pack('!4I', 16, 1, 1, 7),
                      struct.pack('!4I', 0, 1, 1, 0), struct.pack('!4I', 8, 1, 1, 0) + b'\0' * 8):
            with fake.session() as (camera, device):
                camera.reply[api.FOCUS_ONE_PUSH] = reply
                with self.assertRaisesRegex(RecordingError, 'senza conferma'):
                    api.PtzApi(device, _allow_motion=True).focus_one_push(1)
                self.assertEqual(len(camera.sent(api.FOCUS_ONE_PUSH)), 1)


class Reads(unittest.TestCase):
    def test_cruise_protocol_and_position_reads(self):
        route = bytes(range(128)); proto = bytearray(api.PROTOCOL_WIRE); struct.pack_into('!II', proto, 0, api.PROTOCOL_WIRE, 7)
        proto[8:12] = b'AB12'; struct.pack_into('!I', proto, 4004, 3)
        position = layouts.PTZ_POSITION.to_wire(layouts.PTZ_POSITION.encode(position_values()))
        reads = {api.GET_PTZ_CRUISE: route, api.GET_PTZ_PROTOCOL: bytes(proto), api.GET_PTZ_PROTOCOL_EX: bytes(proto),
                 api.GET_PTZ_POSITION: position}
        with fake.session(reads=reads) as (camera, device):
            facade = api.PtzApi(device)
            cruise = facade.get_ptz_cruise(2, 32)
            self.assertEqual(cruise['abi'], route); self.assertEqual(cruise['values']['struCruisePoint'][1]['PresetNum'], 4)
            self.assertEqual(fake.fields(camera.sent()[-1]), sdk_request('NET_DVR_GetPTZCruise', [2, 32]))
            plain = facade.get_ptz_protocol()['values']
            self.assertEqual((plain['dwSize'], plain['dwPtzNum'], plain['struPtz'][0]['dwType']), (4016, 3, 7))
            extended = facade.get_ptz_protocol_ex(1)['values']
            self.assertEqual((extended['dwPtzNum'], extended['struPtz'][0]['dwType']), (7, 0x41423132))
            got = facade.get_ptz_position(2, 2)
            self.assertEqual(got['values']['struPtzPos']['wPanPos'], 0x1750)
            self.assertEqual(fake.fields(camera.sent()[-1]), sdk_request('NET_DVR_GetPtzPosition', [2, 2]))

    def test_unknown_reply_shapes_fail_closed(self):
        bad_proto = struct.pack('!I', 4016) + bytes(4004)
        for reads, call in (({api.GET_PTZ_CRUISE: bytes(127)}, lambda f: f.get_ptz_cruise(1, 1)),
                            ({api.GET_PTZ_PROTOCOL: bad_proto}, lambda f: f.get_ptz_protocol()),
                            ({api.GET_PTZ_PROTOCOL_EX: struct.pack('!II', 4008, 201) + bytes(4000)}, lambda f: f.get_ptz_protocol_ex(1)),
                            ({api.GET_PTZ_POSITION: bytes(83)}, lambda f: f.get_ptz_position(1, 1))):
            with fake.session(reads=reads) as (camera, device):
                with self.assertRaisesRegex(RecordingError, 'non (riconosciuta|verificata)'):
                    call(api.PtzApi(device))

    def test_status_13_returns_the_sdk_builtin_protocol_table_for_the_plain_variant(self):
        HANDLED = {api.GET_PTZ_PROTOCOL: b'', api.GET_PTZ_PROTOCOL_EX: b''}  # the fake answers only listed reads
        # Physical reads on C6N/H8c/C90 got wire status 13 without payload; the original SDK
        # then returns TRUE with its built-in table (measured on the bench 2026-11-27).
        with fake.session(reads=HANDLED) as (camera, device):
            camera.reply[api.GET_PTZ_PROTOCOL] = support.frame(0, 13)
            got = api.PtzApi(device).get_ptz_protocol()
            self.assertEqual(got['source'], 'sdk_builtin_table')
            self.assertEqual((got['values']['dwSize'], got['values']['dwPtzNum']), (4016, 103))
            self.assertEqual(got['values']['struPtz'][102]['dwType'], 102)
            self.assertEqual(got['values']['struPtz'][103]['dwType'], 0)
            self.assertEqual(got['abi'], api.default_protocol_abi())
        with fake.session(reads=HANDLED) as (camera, device):
            camera.reply[api.GET_PTZ_PROTOCOL_EX] = support.frame(0, 13)
            with self.assertRaises(api.config.PtzUnsupported) as caught:
                api.PtzApi(device).get_ptz_protocol_ex(1)
            self.assertEqual(caught.exception.sdk_error, 23)  # the SDK _Ex variant: error 23
        for reply in (support.frame(0, 13, b'x'), support.frame(0, 0), support.frame(0, 2)):
            with fake.session(reads=HANDLED) as (camera, device):
                camera.reply[api.GET_PTZ_PROTOCOL] = reply
                with self.assertRaisesRegex(RecordingError, 'non riconosciuta'):
                    api.PtzApi(device).get_ptz_protocol()

    def test_legacy_position_read_uses_the_sdk_request_form(self):
        with fake.session() as (camera, device):
            ptz.PTZ(device).position(1)
            gets = [c for c in SDK if c['group'] == 'config_get_probe' and c['label'] == 'NET_DVR_GET_PTZPOS']
            self.assertEqual([fake.fields(p) for p in camera.sent()], gets[0]['requests'])


class PositionWrite(unittest.TestCase):
    def test_guarded_write_rereads_and_matches_the_sdk_set(self):
        start = layouts.PTZ_POSITION.to_wire(layouts.PTZ_POSITION.encode(layouts.blank(layouts.PTZ_POSITION)))
        with fake.session(reads={api.GET_PTZ_POSITION: start}) as (camera, device):
            facade = api.PtzApi(device, _allow_write=True)
            before = facade.get_ptz_position(1, 1)
            outcome = facade.set_ptz_position(1, 1, before['revision'], position_values())
            self.assertTrue(outcome['verified']); self.assertEqual(len(camera.sent(api.SET_PTZ_POSITION)), 1)
            sent = fake.fields(camera.sent(api.SET_PTZ_POSITION)[0])
            self.assertEqual(sent['tail_hex'][:16], '0000000101000000')
            self.assertEqual(bytes.fromhex(sent['tail_hex'][16:]), layouts.PTZ_POSITION.to_wire(layouts.PTZ_POSITION.encode(position_values())))
            with self.assertRaisesRegex(RecordingError, 'cambiata'):
                facade.set_ptz_position(1, 1, before['revision'], position_values())
            self.assertEqual(len(camera.sent(api.SET_PTZ_POSITION)), 1)

    def test_uncertain_write_is_not_retried(self):
        start = layouts.PTZ_POSITION.to_wire(layouts.PTZ_POSITION.encode(layouts.blank(layouts.PTZ_POSITION)))
        with fake.session(reads={api.GET_PTZ_POSITION: start}) as (camera, device):
            camera.reply[api.SET_PTZ_POSITION] = 'close'; facade = api.PtzApi(device, _allow_write=True)
            with self.assertRaises(api.PtzWriteOutcome) as raised:
                facade.set_ptz_position(1, 1, facade.get_ptz_position(1, 1)['revision'], position_values())
            self.assertEqual(raised.exception.outcome['ack'], 'uncertain'); self.assertEqual(len(camera.sent(api.SET_PTZ_POSITION)), 1)


class Inventory(unittest.TestCase):
    def test_facade_and_coverage_cover_every_family_name(self):
        listed = subprocess.run([sys.executable, str(ROOT / 'tools' / 'sdk_families.py'), 'list', 'ptz'], capture_output=True, text=True, check=True).stdout.split('\n')
        names = {line.split()[1]: line.split()[0] for line in listed if line.strip()}
        self.assertEqual({n for n, k in names.items() if k == 'function'}, set(api.FUNCTIONS))
        for method in api.FUNCTIONS.values():
            self.assertTrue(callable(getattr(api.PtzApi, method)))
        coverage = json.loads((ROOT / 'docs' / 'coverage' / 'ptz.json').read_text(encoding='utf-8'))
        self.assertEqual(sorted(e['name'] for e in coverage), sorted(names))
        statuses = {'implemented_loopback', 'sdk_compared', 'not_applicable_available_devices', 'client_side_python_equivalent', 'not_done'}
        for entry in coverage:
            self.assertEqual(entry['kind'], names[entry['name']]); self.assertIn(entry['status'], statuses)
            self.assertTrue(entry['evidence'])
            if entry['status'] != 'sdk_compared':
                self.assertTrue(entry.get('blocker'), entry['name'])


if __name__ == '__main__':
    unittest.main()
