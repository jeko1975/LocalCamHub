# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""camera_native_fn_vca_getset against the SDK bench fixture (no DLL, no network).

test_fn_vca_getset_sdk_fixtures.json was written by tools/fn_vca_getset_capture.py from the
original HCNetSDK talking to a loopback fake peer with synthetic data only. The check inputs are
rebuilt from their labels with the same functions as the capture and the native output is
compared with the SDK digest of each.
"""
import hashlib
import json
from pathlib import Path
import struct
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1]
FIXTURE_DIR = Path(__file__).resolve().parent / 'fixtures'
sys.path.insert(0, str(ROOT / 'tools'))
from localcamhub_app.cameras.hikvision import camera_native_fn_vca_getset as vca  # noqa: E402
import fn_vca_getset_capture  # noqa: E402,F401  (registers the per-identifier check inputs)
import fn_getset_capture as tool  # noqa: E402

DATA = json.loads((FIXTURE_DIR / 'test_fn_vca_getset_sdk_fixtures.json').read_text(encoding='utf-8'))
ROWS = DATA['rows']
SYNTHETIC_LOGIN = dict(tool.login_bodies())['synthetic']


def sha(data):
    return hashlib.sha256(bytes(data)).hexdigest()


class Coverage(unittest.TestCase):
    def test_every_target_has_a_row_and_compared_rows_are_generated(self):
        coverage = json.loads((ROOT / 'docs' / 'coverage' / 'fn_vca_getset.json').read_text(encoding='utf-8'))
        self.assertEqual([row['name'] for row in coverage], list(fn_vca_getset_capture.TARGETS))
        for row in coverage:
            with self.subTest(name=row['name']):
                self.assertEqual(row['module'], 'camera_native_fn_vca_getset')
                if row['status'] == 'sdk_compared':
                    number = ROWS[row['name']]['sdk']
                    self.assertTrue(number in vca.GETS or number in vca.SETS or number in vca.REMOTES or number in vca.RECORDS)
                else:
                    self.assertEqual(row['status'], 'not_done')
                    self.assertTrue(row['blocker'])


class GetViews(unittest.TestCase):
    def test_views_equal_the_sdk_on_every_check_input(self):
        compared = 0
        for name, row in ROWS.items():
            if row['kind'] != 'get_view' or row['sdk'] not in vca.GETS:
                continue
            spec = vca.GETS[row['sdk']]
            shape = tool.GetShape(row['shape'])
            inputs = dict(tool.check_inputs(shape, spec['view']))
            with self.subTest(name=name):
                self.assertEqual(sorted(inputs), sorted(c['input'] for c in row['checks']))
                for check in row['checks']:
                    self.assertEqual(sha(vca.sdk_view(row['sdk'], inputs[check['input']], SYNTHETIC_LOGIN)), check['sdk_sha256'], check['input'])
            compared += 1
        self.assertGreaterEqual(compared, 1)

    def test_calibration_union(self):
        spec = vca.GETS[183]
        body = bytearray(spec['wire_size']); struct.pack_into('!I', body, 0, spec['wire_size'])
        body[5] = 5; struct.pack_into('!3I', body, 8, 7, 1500, 2500)
        out = vca.sdk_view(183, bytes(body))
        self.assertEqual(struct.unpack_from('<I', out, 8)[0], 7)
        self.assertEqual(struct.unpack_from('<2f', out, 12), (-358.5, -357.5))
        struct.pack_into('!I', body, 12, 0)
        self.assertEqual(vca.sdk_view(183, bytes(body))[8:20], bytes(12))  # an angle word 0: all zero
        body[5] = 9
        self.assertEqual(vca.sdk_view(183, bytes(body))[8:], bytes(spec['abi_size'] - 8))  # not a calibration type

    def test_framed_replies_are_refused_without_the_frame(self):
        from localcamhub_app.cameras.hikvision import camera_native_fn_getset as getset
        # measured: BE16 (length - 4) at 0 and, for DEFOCUSPARAM, byte 2 = 0; other replies refused natively
        for number in (3356, 3360, 3362, 3364, 6406):
            spec = vca.GETS[number]
            body = bytearray(spec['wire_size']); struct.pack_into('!H', body, 0, spec['wire_size'] - 4)
            self.assertEqual(len(vca.sdk_view(number, bytes(body))), spec['abi_size'])
            struct.pack_into('!H', body, 0, spec['wire_size'])
            with self.assertRaises(getset.BulkConfigError):
                vca.sdk_view(number, bytes(body))
        body = bytearray(368); struct.pack_into('!H', body, 0, 364); body[2] = 1
        with self.assertRaises(getset.BulkConfigError):
            vca.sdk_view(3364, bytes(body))

    def test_behavior_rule_union(self):
        # GET_IVMS_BEHAVIORCFG (measured): 224 rules, each through the arm its BE32 type selects; a single
        # bit picks an arm, 0 and several bits the default; a rule's type touches only its own unit
        spec = vca.GETS[177]
        [segment] = [s for s in spec['view'] if s[2] == 'runion']
        step = segment[4]
        self.assertEqual((step['count'], step['wire'], step['out'], step['sel']), (224, 140, 240, 40))
        self.assertNotIn('0', step['arms'])
        self.assertIn('1', step['arms'])
        body = bytearray(spec['wire_size'])
        unit = 12 + 140 * 7
        body[unit + 44:unit + 140] = bytes(range(1, 97))

        def view(value):
            struct.pack_into('!I', body, unit + 40, value)
            return vca.apply(spec['view'], bytes(body), spec['abi_size'], spec.get('view_rules', ()))
        default, armed, mixed = view(0), view(1), view(3)
        changed = [i for i in range(len(default)) if default[i] != armed[i]]
        self.assertTrue(changed)
        self.assertTrue(all(12 + 240 * 7 <= i < 12 + 240 * 8 for i in changed))
        self.assertEqual([i for i in range(len(default)) if default[i] != mixed[i]], [12 + 240 * 7 + 40])  # only the type field

    def test_detion_get_lists_and_records(self):
        # measured: BE32 counts at 240 / 568 -> entries from 240 / 16756 (0..63 BE->LE, 64..79 as they
        # are, 0xFFFFFFFF after; counts above 80 refused); nonzero bytes of 892.. / 1020.. / 1084..
        # -> records (k + 1, value), value from 1148.. for the third
        body = bytearray(1472); struct.pack_into('!H', body, 0, 1468)
        struct.pack_into('!I', body, 240, 65); struct.pack_into('!2I', body, 244, 7, 8)
        struct.pack_into('!I', body, 244 + 4 * 64, 0x01020304)
        body[892 + 2] = 0x80; body[1084 + 5] = 1; body[1148 + 5] = 9
        out = vca.sdk_view(5052, bytes(body))
        self.assertEqual(struct.unpack_from('<2I', out, 240), (7, 8))
        self.assertEqual(out[240 + 4 * 64:240 + 4 * 66], bytes.fromhex('01020304ffffffff'))
        self.assertEqual(struct.unpack_from('<3I', out, 18804), (1, 3, 0x80))
        self.assertEqual(struct.unpack_from('<3I', out, 27520), (1, 6, 9))
        self.assertEqual(struct.unpack_from('<I', out, 23420)[0], 0)
        struct.pack_into('!I', body, 568, 81)
        with self.assertRaises(vca.BulkConfigError):
            vca.sdk_view(5052, bytes(body))


class SetSerializations(unittest.TestCase):
    def test_tails_equal_the_sdk_on_every_check_input(self):
        compared = 0
        for name, row in ROWS.items():
            if row['kind'] != 'set_serialize' or row['sdk'] not in vca.SETS:
                continue
            spec = vca.SETS[row['sdk']]
            shape = tool.SetShape(row['shape'])
            inputs = dict(tool.set_inputs(shape, spec['serialize']))
            with self.subTest(name=name):
                self.assertEqual(sorted(inputs), sorted(c['input'] for c in row['checks']))
                for check in row['checks']:
                    data = inputs[check['input']]
                    cut = len(shape.cond) if spec['path'] == 'device' else 0
                    tail = vca.wire_body(row['sdk'], data[cut:], data[:cut]) if cut else vca.wire_body(row['sdk'], data)
                    self.assertEqual(sha(tail), check['sdk_sha256'], check['input'])
            compared += 1
        self.assertGreaterEqual(compared, 1)

    def test_calibration_set_float_rules(self):
        from localcamhub_app.cameras.hikvision import camera_native_fn_getset as getset
        # BE32 thousandths (measured values) and the 64-bit WORD conversion
        for value, wire in ((2.0005, 2001), (-0.0004, 1), (4294967.0, 4294967041), (1e9, 3567583233), (-1.0, 4294966296), (float('nan'), 0)):
            self.assertEqual(getset.milli32(value), wire, value)
        self.assertEqual(getset.milli32(-358.5, 360), 1500)
        for value, wire in ((238616.640625, 65), (61466844.0, 0xA000), (12.3456, 12345), (0.0025, 3)):
            self.assertEqual(getset._milli16(value), wire, value)
        spec = vca.SETS[182]
        structure = bytearray(spec['abi_size']); struct.pack_into('<I', structure, 0, spec['abi_size']); structure[5] = 5
        struct.pack_into('<I2f', structure, 8, 7, 1.0, 2.0)
        tail = vca.wire_body(182, bytes(structure))
        self.assertEqual(struct.unpack_from('!3I', tail, 8), (7, 361000, 362000))


    def test_rule42_channel_lists_and_counter_byte(self):
        # measured: list A (gate at 392, entries from 396) holds values 1..95, list B (from 716) 1..64;
        # both stop at 0 or 0xFFFFFFFF; wire byte 7 is an SDK counter the codec does not emulate (1)
        structure = bytearray(16808); struct.pack_into('<I', structure, 0, 16808)
        struct.pack_into('<I', structure, 20 + 392, 1)
        struct.pack_into('<5I', structure, 20 + 396, 1, 95, 96, 0, 2)
        struct.pack_into('<4I', structure, 20 + 716, 64, 65, 0xFFFFFFFF, 3)
        tail = vca.wire_body(5050, bytes(structure))
        self.assertEqual(tail[7], 1)
        self.assertEqual(tail[116 + 176:116 + 188], bytes.fromhex('010000000000000000000040'))
        self.assertEqual(tail[116 + 192:116 + 200], bytes.fromhex('0000000000000080'))
        struct.pack_into('<I', structure, 20 + 392, 0)
        self.assertEqual(vca.wire_body(5050, bytes(structure))[116 + 176:116 + 188], bytes(12))


    def test_aid_bitmaps_names_and_v41_login_gate(self):
        from localcamhub_app.cameras.hikvision import camera_native_fn_getset as getset
        # measured: wire byte k // 8 |= structure byte k << k % 8 (the raw byte), per rule from wire 204 / 220;
        # names stop at the first NUL
        structure = bytearray(3596); struct.pack_into('<I', structure, 0, 3596)
        structure[16 + 260 + 0], structure[16 + 260 + 5], structure[16 + 260 + 8] = 1, 3, 9
        structure[16 + 356 + 9] = 1
        structure[16:16 + 8] = b'AB\0CDEFG'
        tail = vca.wire_body(404, bytes(structure))
        self.assertEqual(tail[16 + 204:16 + 206], bytes([0x61, 0x09]))
        self.assertEqual(tail[16 + 221], 0x02)
        self.assertEqual(tail[16:24], b'AB' + bytes(6))
        # V41: with bit 3 of login byte 64 the SDK sends another form (0x115036): refused before sending
        login = bytearray(252); login[64] = 0x08

        class Device:
            login_info = bytes(login)
        with self.assertRaises(getset.NotMeasured):
            vca.write(Device(), 5014, 1, bytes(5868), _allow_write=True)
        login[64] = 0xF7
        getset._login_gate(vca.SETS[5014], bytes(login))  # bit 3 clear: no refusal


    def test_detion_set_lists_and_validated_word(self):
        from localcamhub_app.cameras.hikvision import camera_native_fn_getset as getset
        # measured: LE32 lists at 240 / 16756 -> BE32 count (index of the first 0xFFFFFFFF), then the
        # entries as BE32, 0xFFFFFFFF from the terminator on; the LE32 at 27520 must be 0
        structure = bytearray(31876); struct.pack_into('<I', structure, 0, 31876)
        struct.pack_into('<4I', structure, 240, 7, 0, 9, 0xFFFFFFFF)
        struct.pack_into('<I', structure, 240 + 4 * 5, 11)
        tail = vca.wire_body(5051, bytes(structure))
        self.assertEqual(struct.unpack_from('!6I', tail, 240), (3, 7, 0, 9, 0xFFFFFFFF, 0xFFFFFFFF))
        self.assertEqual(struct.unpack_from('!2I', tail, 568), (64, 0))
        structure[27520] = 1

        class Device:
            login_info = bytes(252)
        with self.assertRaisesRegex(ValueError, '27520'):  # refused before any request is built
            vca.write(Device(), 5051, 1, bytes(structure), _allow_write=True)



class RemoteViews(unittest.TestCase):
    """Long-connection GETs: items rebuilt from their labels, start request, loopback read."""
    def rows(self):
        found = [(name, row) for name, row in ROWS.items() if row['sdk'] in vca.REMOTES]
        self.assertGreaterEqual(len(found), 1)
        return found

    def test_items_and_start_request_equal_the_sdk(self):
        from localcamhub_app.cameras.hikvision import camera_native_bulk_remote as remote
        import fn_vca_getset_capture as vt
        for name, row in self.rows():
            spec, shape = vca.REMOTES[row['sdk']], row['shape']
            inputs = dict(vt.remote_inputs(row['sdk'], shape['item_size'], [tuple(x) for x in shape['item_fixed']], shape['validated']))
            with self.subTest(name=name):
                for check in row['checks']:
                    # the bulk long-connection reader's item view over this block's spec equals the SDK
                    self.assertEqual(sha(remote.item_view(spec, inputs[check['input']])), check['sdk_sha256'], check['input'])
                    self.assertEqual(remote.items_of(spec, struct.pack('!I', 1) + inputs[check['input']]),
                                     [remote.item_view(spec, inputs[check['input']])])
                for packet in (remote.start_request(RemoteStub(), spec), vca.start_packet(RemoteStub(), spec)):
                    captured = row['request']
                    self.assertEqual((len(packet), struct.unpack_from('!I', packet, 4)[0], struct.unpack_from('!I', packet, 12)[0],
                                      struct.unpack_from('!H', packet, 30)[0], packet[32:].hex()),
                                     (captured['size'], captured['family'], captured['command'], captured['channel_be16'], captured['tail']))
                # a validated byte at a value the SDK refuses
                offset = sorted(spec['validated'])[0]
                frame = bytearray(inputs['seed11']); frame[offset] = spec['validated'][offset].index('0')
                with self.assertRaises(vca.BulkConfigError):
                    remote.item_view(spec, bytes(frame))
                two = struct.pack('!I', 2) + inputs['seed11'] + inputs['seed12']
                if spec['multi_item_block']:  # measured: items back to back, up to max_count
                    self.assertEqual(remote.items_of(spec, two), [remote.item_view(spec, inputs['seed11']), remote.item_view(spec, inputs['seed12'])])
                    over = struct.pack('!I', spec['max_count'] + 1) + inputs['seed11'] * (spec['max_count'] + 1)
                    with self.assertRaises(vca.BulkConfigError):
                        remote.items_of(spec, over)
                else:
                    with self.assertRaises(vca.BulkConfigError):  # several items in one block: not measured
                        remote.items_of(spec, two)

    def test_read_remote_on_loopback(self):
        from localcamhub_app.cameras.hikvision import camera_native as native
        import native_control_test_support as support
        import fn_vca_getset_capture as vt
        from localcamhub_app.cameras.hikvision import camera_native_bulk_remote as remote
        for name, row in self.rows():
            number, spec, shape = row['sdk'], vca.REMOTES[row['sdk']], row['shape']
            inputs = dict(vt.remote_inputs(number, shape['item_size'], [tuple(x) for x in shape['item_fixed']], shape['validated']))
            data_kind, end_kind = spec.get('data_kind', 1001), spec.get('end_kind', 1000)
            end = bytes.fromhex(spec.get('end_payloads', ['00000000'])[0])

            class LongCamera(support.FakeCamera):
                def _command(self, family, auth, command, body):
                    if command == spec['wire']:
                        out = struct.pack('!4I', 16, 1, 1, 0)
                        for item in (inputs['seed11'], inputs['seed12']):
                            payload = struct.pack('!I', 1) + item
                            out += struct.pack('!2I', 8 + len(payload), data_kind) + payload
                        return out + struct.pack('!2I', 8 + len(end), end_kind) + end
                    return super()._command(family, auth, command, body)
            with self.subTest(name=name), support.no_vendor_sdk(), LongCamera() as camera:
                device = native.Session(support.ROW).login()
                try:
                    value = vca.read_remote(device, number)
                finally:
                    device.close()
                self.assertEqual(value, [remote.item_view(spec, inputs['seed11']), remote.item_view(spec, inputs['seed12'])])
                self.assertEqual(camera.bad_auth, 0)
        with self.assertRaises(vca.NotMeasured):
            vca.read_remote(object(), 411)


class Records(unittest.TestCase):
    """Long-connection GETs with buffers (face library, heat map): structure (pointer fields at 0) + buffers
    against the SDK digests."""
    def rows(self):
        found = [(name, row) for name, row in ROWS.items() if row['sdk'] in vca.RECORDS and 'send' not in vca.RECORDS[row['sdk']]]
        self.assertEqual(sorted(name for name, _row in found), ['NET_DVR_GET_FACE', 'NET_DVR_GET_FACE_AND_TEMPLATE', 'NET_DVR_GET_HEATMAP_RESULT'])
        return found

    def test_records_equal_the_sdk(self):
        import fn_vca_getset_capture as vt
        for name, row in self.rows():
            spec = vca.RECORDS[row['sdk']]
            inputs = dict(vt.record_check_inputs(row['sdk'], spec))
            with self.subTest(name=name):
                self.assertEqual(sorted(c['input'] for c in row['checks']), sorted(inputs))
                for check in row['checks']:
                    view = vca.record_view(spec, inputs[check['input']])
                    self.assertEqual(vt.record_digest(view), check['sdk_sha256'], check['input'])
                    self.assertEqual(vca.records_of(spec, struct.pack('!I', 1) + inputs[check['input']]), [view])
                    for buffer in spec['buffers']:  # pointer fields at 0, the bytes returned by offset
                        self.assertEqual(view['structure'][buffer['ptr_out']:buffer['ptr_out'] + 8], bytes(8))
                # the edge items both sides refuse
                edges = dict(vt.record_check_edges(row['sdk'], spec))
                self.assertEqual(sorted(b['input'] for b in row['boundaries']), sorted(edges))
                for boundary in row['boundaries']:
                    self.assertFalse(boundary['sdk_accepted'])
                    with self.assertRaises(vca.BulkConfigError):
                        vca.record_view(spec, edges[boundary['input']])
                item = inputs['seed11']
                if 'view' not in spec:  # face library: the SDK reads past items 1..4 bytes short; refused natively
                    lengths = sum(struct.unpack_from('!I', item, b['len_at'])[0] for b in spec['buffers'])
                    with self.assertRaises(vca.BulkConfigError):
                        vca.record_view(spec, item[:spec['data_at'] + lengths - 1])
                with self.assertRaises(vca.BulkConfigError):  # several items in one block: not measured
                    vca.records_of(spec, struct.pack('!I', 2) + item + item)
                packet = vca.start_packet(RemoteStub(), spec)
                captured = row['request']
                self.assertEqual((len(packet), struct.unpack_from('!I', packet, 4)[0], struct.unpack_from('!I', packet, 12)[0],
                                  struct.unpack_from('!H', packet, 30)[0], packet[32:].hex()),
                                 (captured['size'], captured['family'], captured['command'], captured['channel_be16'], captured['tail']))

    def test_start_bitmap(self):
        # GET_FACE (measured): the LE32 at 40 of the start structure, 0..511, sets bit max(v, 1) - 1 of the
        # 64-byte bitmap at request tail 36; 512 and over are refused locally by the SDK (17)
        from localcamhub_app.cameras.hikvision import camera_native_bulk_remote as remote
        specs = [spec for spec in vca.RECORDS.values() if spec.get('start_bitmap')]
        self.assertEqual([spec['name'] for spec in specs], ['NET_DVR_GET_FACE'])
        for spec in specs:
            bitmap = spec['start_bitmap']

            def tail(value):
                start = bytearray(remote.default_start(spec)); struct.pack_into('<I', start, bitmap['source'], value)
                return vca.start_bitmap_tail(spec, bytes(start))[bitmap['tail']:bitmap['tail'] + bitmap['size']]
            self.assertEqual(tail(0), tail(1))
            self.assertEqual(tail(0)[0], 1)
            self.assertEqual(tail(3)[0], 4)
            self.assertEqual(tail(255)[31], 0x40)
            self.assertEqual(tail(257)[32], 1)
            self.assertEqual(tail(bitmap['max'])[63], 0x40)
            self.assertEqual(sum(bin(b).count('1') for b in tail(100)), 1)
            with self.assertRaises(ValueError):
                tail(bitmap['max'] + 1)
            with self.assertRaises(ValueError):
                vca.start_bitmap_tail(spec, b'\x00' * spec['in_size'])

    def test_read_records_on_loopback(self):
        from localcamhub_app.cameras.hikvision import camera_native as native
        import native_control_test_support as support
        import fn_vca_getset_capture as vt
        for name, row in self.rows():
            number, spec = row['sdk'], vca.RECORDS[row['sdk']]
            inputs = dict(vt.record_check_inputs(number, spec))
            pair = (inputs['seed11'], inputs['max_lengths'] if 'max_lengths' in inputs else inputs['larger'])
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
                    if spec.get('biometric', True):
                        with self.assertRaises(vca.OptInRequired):  # biometric data: explicit opt-in
                            vca.read_records(device, number)
                        value = vca.read_records(device, number, _allow_biometric=True)
                    else:
                        value = vca.read_records(device, number)
                finally:
                    device.close()
                self.assertEqual(value, [vca.record_view(spec, item) for item in pair])
                self.assertEqual(camera.bad_auth, 0)
                self.assertEqual(len(sent), 1)  # one start request, nothing sent before the opt-in
        with self.assertRaises(vca.NotMeasured):
            vca.read_records(object(), 2567, _allow_biometric=True)


class RecordSet(unittest.TestCase):
    """SET_FACE_AND_TEMPLATE: data packet and status items against the SDK digests, the guarded exchange."""
    NUMBER = 2524

    def row(self):
        return ROWS['NET_DVR_SET_FACE_AND_TEMPLATE']

    def test_packets_and_statuses_equal_the_sdk(self):
        import fn_vca_getset_capture as vt
        row, spec = self.row(), vca.RECORDS[self.NUMBER]
        digests = {}
        for check in row['checks']:
            digests.setdefault(check['input'], []).append(check['sdk_sha256'])
        sends = vt.send_inputs(self.NUMBER)
        statuses = vt.status_inputs(self.NUMBER)
        self.assertEqual(len(row['checks']), len(sends) + len(statuses))
        for label, item in statuses:  # status checks come first in the capture
            self.assertEqual(sha(vca.status_view(spec, item)), digests[label][0], label)
        for label, structure, buffers in sends:
            self.assertEqual(sha(vca.record_packet(spec, structure, buffers)), digests[label][-1], label)
        # refused on both sides
        label, structure, buffers = sends[0]
        for buffer in spec['send']['buffers']:
            over = bytearray(structure); struct.pack_into('<I', over, buffer['len_in'], buffer['max'] + 1)
            with self.assertRaises(ValueError):
                vca.record_packet(spec, bytes(over), buffers)
        for word in (0, 188):
            other = bytearray(structure); struct.pack_into('<I', other, 0, word)
            with self.assertRaises(ValueError):
                vca.record_packet(spec, bytes(other), buffers)
        with self.assertRaises(ValueError):  # a length without its bytes (the SDK would send zeros)
            vca.record_packet(spec, structure, {k: b'' for k in buffers})
        below = bytearray(168); struct.pack_into('!H', below, 0, 167)
        with self.assertRaises(vca.BulkConfigError):
            vca.status_view(spec, bytes(below))
        self.assertTrue(all(not b['sdk_accepted'] and not b['native_accepted'] for b in row['boundaries']))
        packet = vca.start_packet(RemoteStub(), spec)
        self.assertEqual(packet[32:].hex(), row['request']['tail'])

    def test_write_record_on_loopback(self):
        from localcamhub_app.cameras.hikvision import camera_native as native
        import native_control_test_support as support
        import fn_vca_getset_capture as vt
        spec = vca.RECORDS[self.NUMBER]
        label, structure, buffers = vt.send_inputs(self.NUMBER)[0]
        status = vt.status_inputs(self.NUMBER)[0][1]
        received = []

        class LongCamera(support.FakeCamera):
            def _command(self, family, auth, command, body):
                if command == spec['wire']:
                    received.append(bytes(body))
                    return struct.pack('!4I', 16, 1, 1, 0)
                return super()._command(family, auth, command, body)
        with support.no_vendor_sdk(), LongCamera() as camera:
            device = native.Session(support.ROW).login()
            try:
                with self.assertRaises(vca.OptInRequired):
                    vca.write_record(device, self.NUMBER, structure, buffers, _allow_biometric=True)
                with self.assertRaises(vca.OptInRequired):
                    vca.write_record(device, self.NUMBER, structure, buffers, _allow_write=True)
            finally:
                device.close()
        self.assertEqual(received, [])  # nothing sent before both opt-ins

        # the exchange on a scripted wire: start, ACK, data packet, status item, end block
        class Wire:
            def __init__(self):
                self.sent = []
                self.blocks = [(1001, struct.pack('!I', 1) + status), (1000, bytes(4))]

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def send(self, data):
                self.sent.append(bytes(data))

            def frame(self):
                return 1, 1, 0, b''

            def block(self):
                return self.blocks.pop(0)

        class Device(RemoteStub):
            def __init__(self):
                self.used = Wire()

            def wire(self):
                return self.used
        device = Device()
        value = vca.write_record(device, self.NUMBER, structure, buffers, _allow_write=True, _allow_biometric=True)
        self.assertEqual(value, [vca.status_view(spec, status)])
        self.assertEqual(device.used.sent, [vca.start_packet(RemoteStub(), spec), vca.record_packet(spec, structure, buffers)])


class RemoteStub:
    def command(self, number, tail=b''):
        return struct.pack('!4I', 32 + len(tail), 0x63000000, 0, number) + bytes(16) + tail


if __name__ == '__main__':
    unittest.main()
