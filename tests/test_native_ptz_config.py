# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""PTZ configuration GET/SET on a loopback TCP fake camera. No SDK, no real camera."""
import struct
import unittest
from localcamhub_app.cameras.hikvision import camera_native_ptz_config as config
from localcamhub_app.cameras.hikvision import camera_native_ptz_measured as measured
from localcamhub_app.cameras.hikvision import camera_native_ptz_struct as layouts
import native_control_test_support as support
import native_ptz_test_support as fake
from localcamhub_app.cameras.sd_recordings import RecordingError

P = config.PROFILES


def park(enable=0, seconds=30):
    values = layouts.blank(layouts.PARKACTION); values.update(byEnable=enable, dwParkTime=seconds, wActionType=5, wID=2)
    return values


def wire(name, values):
    spec = config.COMMANDS[name]; return config.abi_to_wire(spec.layout, P[name], spec.layout.encode(values))


def cruise():
    values = layouts.blank(layouts.CRUISE_PARA)
    values.update(byPresetNo=tuple(range(1, 33)), byCruiseSpeed=(5,) * 32, wDwellTime=(300,) * 32, byEnableThisCruise=1)
    return values


def reads():
    return {P['NET_DVR_GET_PTZSCOPE'].number: struct.pack('!6H', 0, 0x3599, 0, 0x0900, 0x0010, 0x0400),
            P['NET_DVR_GET_PTZ_PARKACTION_CFG'].number: wire('NET_DVR_GET_PTZ_PARKACTION_CFG', park()),
            P['NET_DVR_GET_CRUISE'].number: wire('NET_DVR_GET_CRUISE', layouts.blank(layouts.CRUISE_PARA))}


class Reads(unittest.TestCase):
    def test_measured_gets_decode_and_use_the_sdk_request(self):
        with fake.session(reads=reads()) as (camera, device):
            scope = config.read(device, 'NET_DVR_GET_PTZSCOPE', 1)
            self.assertEqual(scope['view'], {'wPanPosMin': 0, 'wPanPosMax': 3599, 'wTiltPosMin': 0, 'wTiltPosMax': 900,
                                             'wZoomPosMin': 10, 'wZoomPosMax': 400})
            self.assertEqual(fake.fields(camera.sent()[-1]), {'command': 0x30293, 'size': 36, 'family': 0x63000002, 'channel_30': 1, 'tail_hex': '00000001'})
            parked = config.read(device, 'NET_DVR_GET_PTZ_PARKACTION_CFG', 1)
            self.assertEqual((parked['values']['dwSize'], parked['values']['dwParkTime'], parked['values']['wID']), (144, 30, 2))
            cruise_values = config.read(device, 'NET_DVR_GET_CRUISE', 1)
            self.assertEqual(cruise_values['values']['dwSize'], 148)
            self.assertEqual(fake.fields(camera.sent()[-1]), {'command': 0x1100E0, 'size': 32, 'family': 0x63000000, 'channel_30': 0, 'tail_hex': ''})
            position = config.read(device, 'NET_DVR_GET_PTZPOS', 1)
            self.assertEqual(position['view'], {'wPanPos': 1750, 'wTiltPos': 789, 'wZoomPos': 1100})

    def test_unmeasured_identifiers_and_bad_arguments_send_nothing(self):
        with fake.session(reads=reads()) as (camera, device):
            for name, spec in config.COMMANDS.items():
                if spec.kind == 'get' and name not in P and name not in measured.GETS:
                    with self.assertRaises(config.WireNotMeasured):
                        config.read(device, name, 1)
            for call in (lambda: config.read(device, 'NET_DVR_SET_CRUISE', 1), lambda: config.read(device, 'NOPE', 1),
                         lambda: config.read(device, 'NET_DVR_GET_PTZSCOPE', 65), lambda: config.read(device, 'NET_DVR_GET_CRUISE', 2)):
                with self.assertRaises(ValueError):
                    call()
            self.assertEqual(camera.sent(), [])

    def test_unknown_reply_shapes_fail_closed(self):
        broken = {P['NET_DVR_GET_PTZSCOPE'].number: bytes(10),
                  P['NET_DVR_GET_PTZ_PARKACTION_CFG'].number: struct.pack('!I', 144) + bytes(140),
                  P['NET_DVR_GET_CRUISE'].number: struct.pack('!I', 148) + bytes(192)}
        with fake.session(reads=broken) as (camera, device):
            for name in ('NET_DVR_GET_PTZSCOPE', 'NET_DVR_GET_PTZ_PARKACTION_CFG', 'NET_DVR_GET_CRUISE'):
                with self.assertRaisesRegex(RecordingError, 'non (riconosciuta|verificata)'):
                    config.read(device, name, 1)
            # Header-only status 13: the SDK reports error 23 (physical reads 2026-11-27).
            camera.reply[P['NET_DVR_GET_PTZSCOPE'].number] = support.frame(1, 13)
            with self.assertRaises(config.PtzUnsupported) as caught:
                config.read(device, 'NET_DVR_GET_PTZSCOPE', 1)
            self.assertEqual(caught.exception.sdk_error, 23)
            camera.reply[P['NET_DVR_GET_PTZSCOPE'].number] = support.frame(1, 13, b'x')
            with self.assertRaisesRegex(RecordingError, 'non riconosciuta'):
                config.read(device, 'NET_DVR_GET_PTZSCOPE', 1)


class Writes(unittest.TestCase):
    def test_gates_are_checked_first(self):
        with fake.session(reads=reads()) as (camera, device):
            with self.assertRaises(config.PtzWriteBlocked):
                config.write(device, 'garbage', 99, None, None)
            with self.assertRaises(config.PtzWriteBlocked):
                config.write(device, 'NET_DVR_SET_PTZ_PARKACTION_CFG', 1, 'x', park(), _allow_write=True)
            with self.assertRaises(config.WireNotMeasured):
                config.write(device, 'NET_DVR_SET_PTZ_NOTIFICATION', 1, 'x', {}, _allow_write=True)
            name = layouts.blank(layouts.PRESET_NAME); name.update(wPresetNum=1, byName=b'A'.ljust(32, bytes(1)))
            with self.assertRaises(config.WireNotMeasured):
                # SET request is SDK-compared, but GET_PRESET_NAME has no measured form: no re-read, no write.
                config.write(device, 'NET_DVR_SET_PRESET_NAME', 1, 'x', name, _allow_write=True)
            self.assertEqual(camera.sent(), [])

    def test_park_action_write_once_then_reread(self):
        with fake.session(reads=reads(), sets=fake.profile_sets()) as (camera, device):
            before = config.read(device, 'NET_DVR_GET_PTZ_PARKACTION_CFG', 1)
            outcome = config.write(device, 'NET_DVR_SET_PTZ_PARKACTION_CFG', 1, before['revision'], park(1, 60), _allow_write=True, _allow_motion=True)
            self.assertTrue(outcome['verified']); sets = camera.sent(P['NET_DVR_SET_PTZ_PARKACTION_CFG'].number)
            self.assertEqual(len(sets), 1)
            self.assertEqual(fake.fields(sets[0]), fake.fields(config.set_packet(device, 'NET_DVR_SET_PTZ_PARKACTION_CFG', 1, layouts.PARKACTION.encode(park(1, 60)))))
            with self.assertRaisesRegex(RecordingError, 'cambiate'):
                config.write(device, 'NET_DVR_SET_PTZ_PARKACTION_CFG', 1, before['revision'], park(0, 10), _allow_write=True, _allow_motion=True)
            self.assertEqual(len(camera.sent(P['NET_DVR_SET_PTZ_PARKACTION_CFG'].number)), 1)

    def test_cruise_write_uses_the_196_byte_sdk_body(self):
        with fake.session(reads=reads(), sets=fake.profile_sets()) as (camera, device):
            before = config.read(device, 'NET_DVR_GET_CRUISE', 1)
            self.assertTrue(config.write(device, 'NET_DVR_SET_CRUISE', 1, before['revision'], cruise(), _allow_write=True, _allow_motion=True)['verified'])
            body = camera.sent(P['NET_DVR_SET_CRUISE'].number)[0][32:]
            self.assertEqual((len(body), body[:4], body[148:]), (196, struct.pack('!I', 196), bytes(48)))
            self.assertEqual(config.read(device, 'NET_DVR_GET_CRUISE', 1)['values']['wDwellTime'], (300,) * 32)

    def test_uncertain_rejected_and_unapplied_writes_are_not_retried(self):
        number = P['NET_DVR_SET_PTZ_PARKACTION_CFG'].number
        for reply, expected in (('close', 'uncertain'), (support.frame(1, 0), 'not_confirmed'), (support.frame(1, 1, b'x'), 'not_confirmed'), (fake.ACK, 'accepted')):
            with fake.session(reads=reads(), sets=fake.profile_sets()) as (camera, device):
                camera.reply[number] = reply
                before = config.read(device, 'NET_DVR_GET_PTZ_PARKACTION_CFG', 1)
                with self.assertRaises(config.PtzWriteOutcome) as raised:
                    config.write(device, 'NET_DVR_SET_PTZ_PARKACTION_CFG', 1, before['revision'], park(1, 60), _allow_write=True, _allow_motion=True)
                self.assertEqual(raised.exception.outcome['ack'], expected); self.assertEqual(len(camera.sent(number)), 1)

    def test_ptzpos_write_delegates_to_the_motion_candidate(self):
        with fake.session() as (camera, device):
            before = config.read(device, 'NET_DVR_GET_PTZPOS', 1)
            values = {'wAction': 2, 'wPanPos': 0x1770, 'wTiltPos': 0x0789, 'wZoomPos': 0x1100}
            with self.assertRaises(config.PtzWriteBlocked):
                config.write(device, 'NET_DVR_SET_PTZPOS', 1, before['revision'], values, _allow_write=True)
            result = config.write(device, 'NET_DVR_SET_PTZPOS', 1, before['revision'], values, _allow_write=True, _allow_motion=True)
            self.assertFalse(result['physical_completion_verified'])
            self.assertEqual(config.read(device, 'NET_DVR_GET_PTZPOS', 1)['view']['wPanPos'], 1770)


class Codecs(unittest.TestCase):
    def test_wire_forms_round_trip(self):
        for name in ('NET_DVR_SET_CRUISE', 'NET_DVR_SET_PTZ_PARKACTION_CFG', 'NET_DVR_SET_PRESET_NAME', 'NET_DVR_SET_PTZPOS'):
            spec = config.COMMANDS[name]; found = P[name]; abi = spec.layout.encode(layouts.blank(spec.layout))
            body = config.abi_to_wire(spec.layout, found, abi)
            self.assertEqual(len(body), found.size); self.assertEqual(config.wire_to_abi(spec.layout, found, body), abi)

    def test_profiles_and_request_only_tables_are_disjoint_and_known(self):
        self.assertFalse(set(P) & set(config.REQUEST_ONLY))
        self.assertTrue(set(P) | set(config.REQUEST_ONLY) <= set(config.COMMANDS))
        self.assertEqual(len(config.COMMANDS), 55)


if __name__ == '__main__':
    unittest.main()
