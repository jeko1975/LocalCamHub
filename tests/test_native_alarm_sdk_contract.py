# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Native alarm family compared with original-SDK fixtures (test_alarm_sdk_fixtures.json).

The fixtures were captured by tools/alarm_sdk_capture.py from HCNetSDK V6.1.9.4 against a
loopback fake device with synthetic inputs. No SDK is loaded here and nothing touches the
network except loopback peers created by the tests themselves.
"""
import json
from pathlib import Path
import unittest
from localcamhub_app.cameras.hikvision import camera_native_alarm as alarm
from localcamhub_app.cameras.hikvision import camera_native_alarm_config as config
from test_native_alarm import Device

FIXTURE = Path(__file__).resolve().parent / 'fixtures' / 'test_alarm_sdk_fixtures.json'


def load():
    if not FIXTURE.is_file():
        raise unittest.SkipTest('SDK alarm fixtures not captured.')
    return json.loads(FIXTURE.read_text(encoding='utf-8'))


class SdkContract(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.f = load()

    def test_every_arming_api_sends_the_same_header_only_request(self):
        native = alarm.arm_request(Device())
        for name, entry in self.f['arming']['requests'].items():
            with self.subTest(name):
                self.assertTrue(entry['handle_ok'])
                [packet] = entry['packets']
                self.assertEqual((packet['command'], packet['size'], packet['tail']), (alarm.ARM_COMMAND, len(native), native[32:].hex()))
                self.assertEqual(self.f['arming']['close_requests'][name]['packets'], [])

    def test_arming_reply_status_errors(self):
        status = self.f['arming']['reply_status']
        for wire, code in alarm.ARM_REPLY_ERRORS.items():
            self.assertEqual(status[str(wire)], {'handle_ok': False, 'error': code})
        for label in ('1', '1_family0', '1_size24'):
            self.assertTrue(status[label]['handle_ok'])
        self.assertEqual(status['closed']['error'], alarm.SDK_ERROR_NETWORK_RECV_TIMEOUT)
        self.assertEqual(status['silent']['error'], alarm.SDK_ERROR_NETWORK_RECV_TIMEOUT)
        if 'idle' in self.f['arming']:
            self.assertAlmostEqual(self.f['arming']['idle']['rearm_after_seconds'][0], alarm.SDK_IDLE_SECONDS, delta=2)

    def test_pushed_frames_match_sdk_callback_buffers(self):
        for case in self.f['pushes']:
            with self.subTest(case['name']):
                payload = bytes.fromhex(case['payload']); events = case['events']
                try:
                    message = alarm.decode_alarm(case['wire_type'], payload)
                except alarm.AlarmFrameError as error:
                    if error.kind in ('heartbeat', 'unknown_type'):
                        self.assertEqual(events, [])
                    else:
                        self.assertEqual(error.kind, 'short'); self.assertEqual(events[0]['command'], 0x7fff)
                    continue
                [event] = events
                expected = bytearray.fromhex(event['buffer'])
                if message.command == alarm.COMM_ALARM_V40:
                    expected[152:160] = bytes(8)  # pAlarmData
                    if message.decoded.get('picture_length'):
                        expected[32:40] = bytes(8)  # pDataBuff
                self.assertEqual(event['command'], message.command)
                self.assertEqual(message.buffer.hex(), expected.hex())
                self.assertEqual(event['length'], len(message.buffer))
                self.assertEqual(message.alarm_data.hex(), event['alarm_data'])

    def test_v40_type_classes(self):
        classes = {int(k): v for k, v in self.f['v40_type_classes'].items()}
        self.assertEqual({k for k, v in classes.items() if v == 'needs:404'}, set(alarm.V40_IO_TYPES))
        self.assertEqual({k for k, v in classes.items() if v == 'needs:400'}, set(alarm.V40_DISK_TYPES))
        self.assertEqual({k for k, v in classes.items() if v == 'needs:401'}, set(alarm.V40_CHANNEL_TYPES))
        self.assertEqual({k for k, v in classes.items() if v not in ('no_data', 'needs:404', 'needs:400', 'needs:401')}, set(alarm.V40_UNMEASURED_TYPES))

    def test_alarmer_matches_sdk(self):
        event = self.f['pushes'][0]['events'][0]
        native = alarm.Alarmer(user_id=0, serial=self.f['login_serial'].encode(), device_ip='127.0.0.1', link_port=self.f['device_port']).abi()
        self.assertEqual(native.hex(), event['alarmer'])

    def test_callback_registry_semantics(self):
        callbacks = self.f['callbacks']
        for index, (ok, error) in callbacks['v50_index'].items():
            registry = alarm.MessageCallbacks()
            if ok:
                self.assertTrue(registry.set_v50(int(index), print))
            else:
                with self.assertRaises(alarm.AlarmError) as caught:
                    registry.set_v50(int(index), print)
                self.assertEqual(caught.exception.sdk_error, error)
        registry = alarm.MessageCallbacks(); seen = []
        registry.set_v31(lambda *a: seen.append('v31'))
        for index in (0, 3):
            registry.set_v50(index, lambda *a, i=index: seen.append('v50_%d' % i))
        registry.set_v50(15, lambda *a: seen.append('v50_15')); registry.set_v50(15, None)
        registry.dispatch(alarm.decode_alarm(104, bytes(100)), alarm.Alarmer())
        self.assertEqual(sorted(seen), callbacks['fanout_one_alarm'])

    def test_alarm_output_requests_and_replies(self):
        out = self.f['alarm_out']
        for key, command, decoder in (('get_v30', alarm.ALARM_OUT_GET_V30, alarm.decode_alarm_out_v30), ('get_v1', alarm.ALARM_OUT_GET, alarm.decode_alarm_out_v1)):
            for case in out[key]:
                with self.subTest(key, body=case['reply_body']):
                    self.assertEqual([(p['command'], p['tail']) for p in case['packets']], [(command, '')])
                    body = bytes.fromhex(case['reply_body'])
                    if case['ok']:
                        self.assertEqual(decoder(body).hex(), case['output'])
                    else:
                        with self.assertRaises(alarm.AlarmError) as error:
                            decoder(body)
                        self.assertEqual(error.exception.sdk_error, case['error'])
        for case in out['set']:
            [packet] = case['packets']
            self.assertEqual((packet['command'], packet['tail']), (alarm.ALARM_OUT_SET, alarm.alarm_out_tail(case['port'], case['state']).hex()))
        for status, entry in out['status'].items():
            self.assertEqual(entry['get_v30'], [0, alarm.ARM_REPLY_ERRORS[int(status)]])
            self.assertEqual(entry['set'], [0, alarm.ARM_REPLY_ERRORS[int(status)]])

    def test_listen_lifecycle_codes(self):
        listen = self.f['listen']
        self.assertEqual((listen['start'], listen['stop']), ([True, 0], [1, 0]))
        self.assertEqual((listen['start_same_port'][1], listen['stop_unknown_handle'][1], listen['stop_again'][1]),
                         (alarm.SDK_ERROR_PARAMETER, alarm.SDK_ERROR_PARAMETER, alarm.SDK_ERROR_ORDER))
        self.assertTrue(all(v['callbacks'] == 0 for v in listen['pushes'].values()))  # push form still unmeasured
        registry = alarm.ListenRegistry(); callbacks = alarm.MessageCallbacks(); options = {'allowed_sources': ['127.0.0.1']}
        self.assertEqual([registry.start_v1('127.0.0.1', 0, callbacks, **options), 0], listen['v1_start'])
        for key, call in (('v1_start_again', lambda: registry.start_v1('127.0.0.1', 0, callbacks, **options)), ('v1_stop', registry.stop_v1),
                          ('v1_stop_again', registry.stop_v1)):
            ok, code = listen[key]
            if ok:
                self.assertTrue(call())
            else:
                with self.assertRaises(alarm.AlarmError) as error:
                    call()
                self.assertEqual(error.exception.sdk_error, code)

    def test_configuration_conversions(self):
        for name, g in config.GROUPS.items():
            entry = self.f['config'][str(g['get'])]
            self.assertEqual((entry['wire_get'], entry['abi_size'], entry['wire_size']), (g['wire_get'], g['abi'], g['wire']))
            for case in entry['get']:
                with self.subTest(name, get=case['channel']):
                    [packet] = case['packets']
                    self.assertEqual((packet['command'], packet['tail']), (g['wire_get'], config.get_tail(name, case['channel']).hex()))
                    abi = config.wire_to_abi(name, bytes.fromhex(case['wire']))
                    self.assertEqual(abi.hex(), case['abi'][:2 * len(abi)])
                    self.assertEqual(case['returned'], g['abi'])
            for case in entry['set']:
                with self.subTest(name, set=case['channel']):
                    [packet] = case['packets']; tail = bytes.fromhex(packet['tail'])
                    keep = tail[-g['wire']:] if g.get('partial_abi') else b''
                    native = config.set_tail(name, config.abi_to_wire(name, bytes.fromhex(case['abi']), preserve=keep), case['channel'])
                    self.assertEqual((packet['command'], len(native)), (g['wire_get'] + 1, len(tail)))
                    self.assertEqual(native.hex(), tail.hex())


if __name__ == '__main__':
    unittest.main()
