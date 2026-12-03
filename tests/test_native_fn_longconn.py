# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""camera_native_fn_longconn against the SDK bench fixture (no DLL, no network).

test_fn_longconn_sdk_fixtures.json was written by tools/fn_longconn_capture.py from the original
HCNetSDK talking to a loopback fake peer with synthetic data only. The check items are rebuilt from
their labels with the capture's functions and the native view is compared with the SDK digest.
"""
import json
from pathlib import Path
import struct
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1]
FIXTURE_DIR = Path(__file__).resolve().parent / 'fixtures'
sys.path.insert(0, str(ROOT / 'tools'))
from localcamhub_app.cameras.hikvision import camera_native_fn_longconn as longconn  # noqa: E402
import fn_longconn_capture as lt  # noqa: E402
import fn_vca_getset_capture as vt  # noqa: E402

DATA = json.loads((FIXTURE_DIR / 'test_fn_longconn_sdk_fixtures.json').read_text(encoding='utf-8'))
ROWS = DATA['rows']


class RemoteStub:
    def command(self, number, tail=b''):
        return struct.pack('!4I', 32 + len(tail), 0x63000000, 0, number) + bytes(16) + tail


class Coverage(unittest.TestCase):
    def test_every_target_has_a_row_and_compared_rows_are_generated(self):
        coverage = json.loads((ROOT / 'docs' / 'coverage' / 'fn_longconn.json').read_text(encoding='utf-8'))
        self.assertEqual([row['name'] for row in coverage], list(lt.TARGETS))
        for row in coverage:
            with self.subTest(name=row['name']):
                self.assertEqual(row['module'], 'camera_native_fn_longconn')
                if row['status'] == 'sdk_compared':
                    self.assertIn(ROWS[row['name']]['sdk'], longconn.RECORDS)
                else:
                    self.assertEqual(row['status'], 'not_done')
                    self.assertTrue(row['blocker'])


class Records(unittest.TestCase):
    def rows(self):
        found = [(name, row) for name, row in ROWS.items() if row['sdk'] in longconn.RECORDS]
        self.assertGreaterEqual(len(found), 4)
        return found

    def test_records_equal_the_sdk(self):
        for name, row in self.rows():
            spec = longconn.RECORDS[row['sdk']]
            inputs = dict(lt.record_inputs(row['sdk'], spec))
            with self.subTest(name=name):
                self.assertEqual(sorted(c['input'] for c in row['checks']), sorted(inputs))
                for check in row['checks']:
                    view = longconn.record_view(spec, inputs[check['input']])
                    self.assertEqual(vt.record_digest(view), check['sdk_sha256'], check['input'])
                    self.assertEqual(longconn.records_of(spec, struct.pack('!I', 1) + inputs[check['input']]), [view])
                    for buffer in spec['buffers']:
                        self.assertEqual(view['structure'][buffer['ptr_out']:buffer['ptr_out'] + 8], bytes(8))
                for label, item in lt.record_edges(row['sdk']):  # one byte short: refused natively
                    with self.assertRaises(longconn.BulkConfigError):
                        longconn.record_view(spec, item)
                with self.assertRaises(longconn.BulkConfigError):  # several items in one block: not measured
                    longconn.records_of(spec, struct.pack('!I', 2) + inputs['seed11'] + inputs['seed12'])
                packet = longconn.start_packet(RemoteStub(), spec)
                self.assertEqual((struct.unpack_from('!I', packet, 12)[0], packet[32:].hex()), (row['request']['command'], row['request']['tail']))

    def test_string_and_length_rules(self):
        form, figure, notice = longconn.RECORDS[2556], longconn.RECORDS[6610], longconn.RECORDS[16050]
        view = longconn.record_view(form, b'abc\0def')
        self.assertEqual((view['buffers'][96], struct.unpack_from('<I', view['structure'], 104)[0]), (b'abc', 3))
        self.assertEqual(longconn.record_view(form, b'xyz')['buffers'][96], b'xyz')
        view = longconn.record_view(figure, struct.pack('!I', 3) + b'abc')
        self.assertEqual((view['buffers'][8], struct.unpack_from('<I', view['structure'], 0)[0]), (b'abc', 3))
        with self.assertRaises(longconn.BulkConfigError):
            longconn.record_view(figure, struct.pack('!I', figure['buffers'][0]['max'] + 1))
        head = bytearray(72); head[0] = 1; struct.pack_into('!I', head, 4, 2)
        self.assertEqual(longconn.record_view(notice, bytes(head) + b'zz')['buffers'][8], b'zz')
        with self.assertRaises(longconn.BulkConfigError):  # the SDK reads 4 bytes past such an item
            longconn.record_view(notice, bytes(head)[:70] + b'zz')
        zero_word = bytearray(head); zero_word[0] = 0
        with self.assertRaises(longconn.BulkConfigError):  # first head word: no byte accepted
            longconn.record_view(notice, bytes(zero_word) + b'zz')
        self.assertEqual(longconn.record_view(longconn.RECORDS[4193], b'\x01\x02')['structure'], bytes(528))

    def test_read_records_on_loopback(self):
        from localcamhub_app.cameras.hikvision import camera_native as native
        import native_control_test_support as support
        for name, row in self.rows():
            number, spec = row['sdk'], longconn.RECORDS[row['sdk']]
            inputs = dict(lt.record_inputs(number, spec))
            pair = (inputs['seed11'], inputs['seed12'])
            sent = []

            class LongCamera(support.FakeCamera):
                def _command(self, family, auth, command, body):
                    if command == spec['wire']:
                        sent.append(bytes(body))
                        out = struct.pack('!4I', 16, 1, 1, 0)
                        for item in pair:
                            payload = struct.pack('!I', 1) + item
                            out += struct.pack('!2I', 8 + len(payload), 1001) + payload
                        return out + struct.pack('!2I', 12, 1000) + bytes(4)
                    return super()._command(family, auth, command, body)
            with self.subTest(name=name), support.no_vendor_sdk(), LongCamera() as camera:
                device = native.Session(support.ROW).login()
                try:
                    value = longconn.read_records(device, number)
                finally:
                    device.close()
                self.assertEqual(value, [longconn.record_view(spec, item) for item in pair])
                self.assertEqual(camera.bad_auth, 0)
                self.assertEqual(len(sent), 1)
        with self.assertRaises(longconn.NotMeasured):
            longconn.read_records(object(), 2555)

    def test_sensitive_rows_need_their_opt_in_before_anything_is_sent(self):
        from unittest import mock

        class Reached(Exception):
            pass

        class Device:  # any use of the device (packet or connection) counts as reaching it
            opened = 0

            def command(self, *args, **kwargs):
                Device.opened += 1
                raise Reached()
            wire = command
        base = dict(longconn.RECORDS[6610])
        fakes = {
            1: dict(base, biometric=True),                                   # marked biometric
            2: {k: v for k, v in base.items() if k != 'biometric'},          # unmarked: biometric by default
            3: dict(base, name='NET_DVR_GET_FAKE_PASSWORD_LIST'),             # secret by name
            4: dict(base, secret=True),                                       # marked secret
        }
        opt_in = {1: {'_allow_biometric': True}, 2: {'_allow_biometric': True},
                  3: {'_allow_secret_bytes': True}, 4: {'_allow_secret_bytes': True}}
        self.assertTrue(longconn.bulk.secret_bearing(fakes[3]['name']))
        with mock.patch.dict(longconn.RECORDS, fakes):
            for number in fakes:
                with self.subTest(number=number):
                    for wrong in ({}, {'_allow_biometric': 1}, {'_allow_secret_bytes': 'yes'}):
                        with self.assertRaises(longconn.OptInRequired):
                            longconn.read_records(Device(), number, **wrong)
                    self.assertEqual(Device.opened, 0)
                    with self.assertRaises(Reached):  # with its own opt-in the call goes on to the wire
                        longconn.read_records(Device(), number, **opt_in[number])
                    Device.opened = 0
        for number in longconn.RECORDS:  # the measured rows carry no biometric or secret data
            with self.subTest(number=number), self.assertRaises(Reached):
                longconn.read_records(Device(), number)


if __name__ == '__main__':
    unittest.main()
