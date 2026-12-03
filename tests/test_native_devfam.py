# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Device-family functions (face_db, vca_analytics, other_device) against the SDK capture.

test_devfam_sdk_fixtures.json was recorded by tools/devfam_functions_sdk_capture.py from
HCNetSDK V6.1.9.4 on a loopback fake peer with synthetic data. These tests never load the
DLL and never contact a camera: they rebuild the same synthetic inputs and compare the
native requests (header bytes 30:32 + tail) and decoded replies with what the SDK did,
then exercise the transports on loopback fakes.
"""
from contextlib import contextmanager
import hashlib
import json
from pathlib import Path
import struct
import sys
import unittest

from localcamhub_app.cameras.hikvision import camera_native as native
from localcamhub_app.cameras.hikvision import camera_native_devfam as devfam
from localcamhub_app.cameras.hikvision import camera_native_devfam_face as face
from localcamhub_app.cameras.hikvision import camera_native_devfam_misc as misc
from localcamhub_app.cameras.hikvision import camera_native_devfam_vca as vca
from localcamhub_app.cameras.hikvision import camera_native_playback_rest as rest
import native_control_test_support as support
from runtime_test_support import runtime_source

ROOT = Path(__file__).resolve().parents[1]
FIXTURE_DIR = Path(__file__).resolve().parent / 'fixtures'
sys.path.insert(0, str(ROOT / 'tools'))
import devfam_functions_sdk_capture as capture  # noqa: E402  (pure helpers only; no SDK is loaded)

DATA = json.loads((FIXTURE_DIR / 'test_devfam_sdk_fixtures.json').read_text(encoding='utf-8'))
ROWS = DATA['functions']
VERIFIED = {name: row for name, row in ROWS.items() if row['result'] == 'verified'}
COVERAGE = json.loads((ROOT / 'docs' / 'coverage' / 'devfam_functions.json').read_text(encoding='utf-8'))


def sha(data):
    return hashlib.sha256(bytes(data)).hexdigest()


def split_virtual(name, virtual):
    """Virtual input -> (integer values by name, structure bytes) through the native table."""
    item = devfam.FUNCTIONS[name]; values = {}; structure = None; offset = 0
    for arg in item['args']:
        if arg['kind'] == 'int':
            values[arg['name']] = struct.unpack_from('<I', virtual, offset)[0]; offset += 4
        else:
            structure = virtual[offset:offset + arg['size']]; offset += arg['size']
    return values, structure


def request_inputs(name, row):
    """The labelled check inputs, rebuilt by the capture tool's own generator."""
    labels = {check['input']: check for check in row['request']['checks']}
    for label, data in capture.check_inputs(name, row):
        yield labels[label], data


def masked(name, data):
    """Request bytes with the SDK's volatile fields (client tick count) zeroed."""
    out = bytearray(data)
    for start, length in devfam.FUNCTIONS[name]['request'].get('volatile', ()):
        out[start:start + length] = bytes(length)
    return bytes(out)


def reply_inputs(name, size, header, checks, label_prefix):
    fixed = {k: b for k, b in enumerate(devfam.header_bytes(header, size))}
    for check in checks:
        label = check['input']
        if label == 'ones':
            yield check, capture.ones_input(size, fixed)
        else:
            yield check, capture.random_input(size, '%s:%s:%d' % (label_prefix, name, int(label[6:])), fixed)


class Stub:
    """Header framing of camera_native.Session.command only (no session secrets)."""
    def __init__(self, replies=()):
        self.replies = list(replies); self.sent = []; self.connections = 0

    def command(self, number, tail=b''):
        return struct.pack('!4I', 32 + len(tail), 0x63000000, 0, number) + bytes(16) + tail

    @contextmanager
    def wire(self):
        self.connections += 1
        stub = self

        class Wire:
            def send(self, packet):
                stub.sent.append(packet)

            def frame(self):
                item = stub.replies.pop(0)
                if item == 'close':
                    raise native.NativeNetworkError('closed')
                return item

            def block(self):
                item = stub.replies.pop(0)
                return item
        yield Wire()


class NoIO:
    def command(self, *_args):
        raise AssertionError('no request may be built')

    def wire(self):
        raise AssertionError('no connection may be opened')


class FixtureComparison(unittest.TestCase):
    def test_fixture_is_synthetic_and_loopback(self):
        self.assertTrue(DATA['loopback_peer_only']); self.assertTrue(DATA['synthetic_only']); self.assertTrue(DATA['no_camera_contacted'])
        self.assertGreaterEqual(len(VERIFIED), 30)

    def test_every_verified_function_is_generated(self):
        self.assertEqual(set(VERIFIED), set(devfam.FUNCTIONS))
        for name, item in devfam.FUNCTIONS.items():
            self.assertEqual(item['wire'], VERIFIED[name]['wire'], name)
            self.assertEqual(item['wire_family'], devfam.FAMILY, name)

    def test_requests_match_the_sdk(self):
        compared = 0
        for name, row in VERIFIED.items():
            item = devfam.FUNCTIONS[name]
            for check, virtual in request_inputs(name, row):
                with self.subTest(name=name, input=check['input']):
                    values, structure = split_virtual(name, virtual)
                    if check['input'].startswith('refused'):
                        # Union value whose map was not learned: the SDK accepted it, the
                        # native side refuses before building anything.
                        self.assertTrue(check['SDK_accepted']); self.assertTrue(check['native_refuses'])
                        with self.assertRaises(devfam.NotMeasured):
                            devfam.request(NoIO(), name, values, structure)
                        continue
                    bytes30, tail = devfam.request_bytes(item, values, structure)
                    self.assertEqual(sha(masked(name, bytes30 + tail)), check['sdk_sha256'])
                    packet = devfam.request(Stub(), name, values, structure)
                    self.assertEqual(struct.unpack_from('!I', packet, 12)[0], row['wire'])
                    self.assertEqual(struct.unpack_from('!I', packet, 4)[0], row['wire_family'])
                    self.assertEqual(len(packet), 32 + len(tail))
                    compared += 1
            for sample in row['request']['samples']:
                if isinstance(sample['sdk_hex'], str):
                    values, structure = split_virtual(name, bytes.fromhex(sample['virtual_hex']))
                    bytes30, tail = devfam.request_bytes(item, values, structure)
                    self.assertEqual(masked(name, bytes30 + tail).hex(), sample['sdk_hex'], name)
        self.assertGreater(compared, 100)

    def test_base_request_matches_the_sdk_capture(self):
        for name, row in VERIFIED.items():
            base = row['base']['requests'][0]
            args = capture.SPECS[name][2]
            values, structure = split_virtual(name, capture.base_virtual(args))
            union = devfam.FUNCTIONS[name]['request'].get('union')
            if union and capture.selector_value(union, capture.base_virtual(args)) in set(union['values']) - set(union['cases']):
                with self.subTest(name=name), self.assertRaises(devfam.NotMeasured):
                    devfam.request(NoIO(), name, values, structure)  # base on a union value whose map was not learned
                continue
            packet = devfam.request(Stub(), name, values, structure)
            with self.subTest(name=name):
                sdk = bytearray(packet[30:32]) + bytes.fromhex(base['tail'])
                for start, length in devfam.FUNCTIONS[name]['request'].get('volatile', ()):
                    sdk[start:start + length] = packet[30 + start:30 + start + length]  # client tick count, differs per call
                self.assertEqual(packet[32:].hex(), bytes(sdk[2:]).hex()); self.assertEqual(len(packet), base['size'])
                self.assertEqual(struct.unpack_from('!H', packet, 30)[0], base['channel_be16'])

    def test_replies_match_the_sdk(self):
        for name, row in VERIFIED.items():
            reply = row.get('reply')
            if not reply or 'view' not in reply:
                continue
            for check, body in reply_inputs(name, reply['wire_size'], reply['header'], reply['view']['checks'], 'viewcheck'):
                with self.subTest(name=name, input=check['input']):
                    self.assertEqual(sha(devfam.view(name, body)), check['sdk_sha256'])
            for sample in reply['view']['samples']:
                if isinstance(sample['sdk_hex'], str):
                    self.assertEqual(devfam.view(name, bytes.fromhex(sample['body_hex'])).hex(), sample['sdk_hex'], name)

    def test_reply_size_errors_match_the_sdk(self):
        for name, row in VERIFIED.items():
            reply = row.get('reply')
            if not reply or 'view' not in reply:
                continue
            size, header = reply['wire_size'], reply['header']
            fixed = {k: b for k, b in enumerate(devfam.header_bytes(header, size))}
            longer = capture.random_input(size + 1, 'over:' + name, fixed)
            shorter = capture.random_input(size - 1, 'under:' + name, fixed) if size > 1 else None
            cases = [(b'', reply['empty_body']), (longer, reply['one_byte_more'])]
            if shorter is not None and reply.get('one_byte_less'):
                cases.append((shorter, reply['one_byte_less']))
            with self.subTest(name=name):
                for body, outcome in cases:
                    with self.assertRaises(devfam.DevfamError) as caught:
                        devfam.view(name, body)
                    # SDK failure: same error. SDK success on a partial reply: not mapped, fail closed.
                    self.assertEqual(caught.exception.sdk_error, outcome['SDK_error'] if outcome['SDK_return'] <= 0 else None)

    def test_search_entries_match_the_sdk(self):
        searched = 0
        for name, row in VERIFIED.items():
            find = row.get('find')
            if not find or not (find.get('view') or {}).get('verified'):
                self.assertNotIn('find', devfam.FUNCTIONS[name], name)
                continue
            self.assertIn('find', devfam.FUNCTIONS[name], name)
            for check, entry in reply_inputs(name, find['entry_size'], find['header'], find['view']['checks'], 'entrycheck'):
                with self.subTest(name=name, input=check['input']):
                    self.assertEqual(sha(devfam.entry_view(name, entry)), check['sdk_sha256'])
                    searched += 1
        self.assertGreater(searched, 0)

    def test_status_replies_carry_the_measured_sdk_error(self):
        for name, row in VERIFIED.items():
            item = devfam.FUNCTIONS[name]
            for label, status in (('status13', 13), ('status0', 0)):
                measured = row['replies'][label]
                if row['replies'][label]['SDK_return'] not in (0, -1):
                    continue
                stub = Stub([(1, status, 0, b'')])
                options = {'_allow_write': True} if item['access'] == 'write' else ({'_allow_destructive': True} if item['access'] == 'destructive' else {})
                args = capture.SPECS[name][2]
                virtual = bytearray(capture.base_virtual(args)); union = item['request'].get('union')
                if union and capture.selector_value(union, virtual) in set(union['values']) - set(union['cases']):
                    capture.set_selector(union, virtual, 0xA5)  # outside the union: the status reply does not depend on it
                values, structure = split_virtual(name, bytes(virtual))
                with self.subTest(name=name, status=status):
                    with self.assertRaises(devfam.DevfamError) as caught:
                        devfam.call(stub, name, values, structure, **options)
                    self.assertEqual(caught.exception.sdk_error, measured['SDK_error'])
                    self.assertEqual(len(stub.sent), 1)


class Guards(unittest.TestCase):
    def test_write_and_destructive_refuse_before_any_argument_or_io(self):
        checked = 0
        for name, item in devfam.FUNCTIONS.items():
            if item['access'] == 'read':
                continue
            with self.subTest(name=name):
                with self.assertRaises(devfam.OptInRequired):
                    devfam.call(NoIO(), name, {'bogus': object()}, object())
                if item['access'] == 'destructive':
                    with self.assertRaises(devfam.OptInRequired):
                        devfam.call(NoIO(), name, {}, None, _allow_write=True)
                checked += 1
        self.assertGreater(checked, 10)
        with self.assertRaises(devfam.OptInRequired):
            vca.set_scene_mode(NoIO(), 1, 3)
        with self.assertRaises(devfam.OptInRequired):
            face.delete(NoIO(), 'NET_DVR_DeleteDataBase', b'')
        with self.assertRaises(devfam.OptInRequired):
            misc.click_key(NoIO(), 5, )
        with self.assertRaises(devfam.OptInRequired):
            misc.lock_panel(NoIO())

    def test_unmeasured_and_invalid_inputs_are_refused_before_io(self):
        with self.assertRaises(devfam.NotMeasured):
            devfam.call(NoIO(), 'NET_DVR_FindMatchPicture', {}, None)
        with self.assertRaises(ValueError):
            devfam.request_bytes(devfam.FUNCTIONS['NET_DVR_GetVCAVersion'], {'channel': -1})
        with self.assertRaises(ValueError):
            devfam.request_bytes(devfam.FUNCTIONS['NET_DVR_GetVCAVersion'], {'channel': 1, 'extra': 2})
        item = devfam.FUNCTIONS['NET_DVR_AddDataBase']
        with self.assertRaises(ValueError):
            devfam.request_bytes(item, {}, bytes(12))
        with self.assertRaises(devfam.NotMeasured):  # checked size word must stay the measured one
            devfam.request_bytes(item, {}, bytes(item['args'][0]['size']))

    def test_byte_placed_integers_keep_the_measured_range(self):
        limited = {name: item['int_limits'] for name, item in devfam.FUNCTIONS.items() if item['int_limits']}
        self.assertIn('NET_DVR_GetPatrolTrack', limited)
        low, high = limited['NET_DVR_GetPatrolTrack']['patrol']
        self.assertEqual((low, high), (0, 255))
        with self.assertRaises(ValueError):
            devfam.request_bytes(devfam.FUNCTIONS['NET_DVR_GetPatrolTrack'], {'channel': 1, 'patrol': 256})


class Transport(unittest.TestCase):
    def test_read_on_loopback_fake_camera(self):
        name = 'NET_DVR_GetVCAVersion'; row = VERIFIED[name]
        sample = row['reply']['view']['samples'][0]
        body = bytes.fromhex(sample['body_hex'])
        with support.no_vendor_sdk(), support.FakeCamera(blobs={row['wire']: body}) as camera:
            device = native.Session(support.ROW).login()
            try:
                version = vca.version(device, 1)
            finally:
                device.close()
        expected = vca.decode_version(bytes.fromhex(sample['sdk_hex']))
        self.assertEqual(version, expected); self.assertEqual(camera.bad_auth, 0)
        sent = [entry for entry in camera.log if entry[0] == row['wire']]
        self.assertEqual(sent, [(row['wire'], struct.pack('!I', 1), True)])

    def test_write_on_loopback_fake_camera_single_attempt(self):
        name = 'NET_DVR_SetSceneMode'; wire = VERIFIED[name]['wire']
        with support.no_vendor_sdk(), support.FakeCamera(status={wire: 1}) as camera:
            device = native.Session(support.ROW).login()
            try:
                result = vca.set_scene_mode(device, 2, 7, _allow_write=True)
            finally:
                device.close()
        self.assertTrue(result['acknowledged']); self.assertFalse(result['device_state_verified'])
        self.assertEqual([e for e in camera.log if e[0] == wire], [(wire, struct.pack('!II', 2, 7), True)])
        for options in ({'status': {wire: 2}}, {'close': {wire}}):
            with self.subTest(options=options), support.no_vendor_sdk(), support.FakeCamera(**options) as camera:
                device = native.Session(support.ROW).login()
                try:
                    with self.assertRaises(devfam.CommandUncertain):
                        vca.set_scene_mode(device, 2, 7, _allow_write=True)
                finally:
                    device.close()
                self.assertEqual(sum(1 for e in camera.log if e[0] == wire), 1)

    def test_unsupported_read_carries_sdk_error_23(self):
        wire = VERIFIED['NET_DVR_GetSceneMode']['wire']
        with support.no_vendor_sdk(), support.FakeCamera(unsupported={wire}):
            device = native.Session(support.ROW).login()
            try:
                with self.assertRaises(devfam.DevfamError) as caught:
                    vca.scene_mode(device, 1)
            finally:
                device.close()
        self.assertEqual(caught.exception.sdk_error, VERIFIED['NET_DVR_GetSceneMode']['replies']['status13']['SDK_error'])

    def test_search_decodes_entries_like_find_next(self):
        name = 'NET_DVR_FindDataBase'; row = VERIFIED[name]; find = row['find']
        sample = find['view']['samples']
        entries = [bytes.fromhex(s['body_hex']) for s in sample]
        payload = struct.pack('!I', len(entries)) + b''.join(entries)
        stub = Stub([(1, 1, 0, b''), (25, b''), (27, payload), (26, b'')])
        values, structure = split_virtual(name, capture.base_virtual(capture.SPECS[name][2]))
        result = face.search(stub, name, structure, **values)
        self.assertEqual(result['state'], devfam.FIND_SUCCESS)
        self.assertEqual([e.hex() for e in result['entries']], [s['sdk_hex'] for s in sample])
        empty = Stub([(1, 1, 0, b''), (25, b''), (26, b'')])
        self.assertEqual(face.search(empty, name, structure, **values)['state'], devfam.FIND_NO_FILE)
        for bad in ([(1, 1, 0, b''), (27, payload)], [(1, 1, 0, b''), (25, b''), (27, payload[:-1])]):
            with self.assertRaises(devfam.DevfamError):
                face.search(Stub(bad), name, structure, **values)


PICTURE = json.loads((FIXTURE_DIR / 'test_devfam_picture_sdk_fixtures.json').read_text(encoding='utf-8'))


class SmartSearchUnion(unittest.TestCase):
    """The union of SmartSearch_V40 (byte 76) as measured: grid case, refused cases, fixed bytes."""
    NAME = 'NET_DVR_SmartSearch_V40'

    def condition(self, kind, grid=None):
        data = bytearray(capture.base_virtual(capture.SPECS[self.NAME][2])); data[76] = kind
        if grid is not None:
            data[96:96 + len(grid)] = grid
        return bytes(data)

    def test_grid_case_packs_each_eight_bytes_with_shifts(self):
        import random
        grid = bytes(random.Random(5).randrange(2) for _ in range(6144))
        _bytes30, tail = devfam.request_bytes(devfam.FUNCTIONS[self.NAME], {}, self.condition(0, grid))
        expected = bytes(sum(grid[8 * j + i] << i for i in range(8)) for j in range(768))
        self.assertEqual(tail[52:52 + 768], expected)  # request bytes 54.. = tail offset 52
        self.assertEqual(tail[820], 1)  # byte 77 (base fill 0x01) copied at request byte 822
        wide = bytes([0xFF, 0x02] + [0] * 6142)
        _bytes30, tail = devfam.request_bytes(devfam.FUNCTIONS[self.NAME], {}, self.condition(0, wide))
        self.assertEqual(tail[52], (0xFF | 0x02 << 1) & 0xFF)

    def test_types_with_converted_fields_are_refused_before_io(self):
        for kind in (1, 2, 3):
            with self.subTest(kind=kind), self.assertRaises(devfam.NotMeasured):
                devfam.request(NoIO(), self.NAME, {}, self.condition(kind))
        with self.assertRaises(devfam.NotMeasured):
            rest.smart_search_v40(NoIO(), self.condition(2))

    def test_bytes_past_the_learned_part_must_stay_zero_outside_the_grid_case(self):
        data = bytearray(self.condition(5)); data[2000] = 1
        with self.assertRaises(devfam.NotMeasured):
            devfam.request(NoIO(), self.NAME, {}, bytes(data))
        _bytes30, tail = devfam.request_bytes(devfam.FUNCTIONS[self.NAME], {}, self.condition(5))
        self.assertEqual(tail[52:832], bytes(780))  # union zero for types 4..255


class PictureV30(unittest.TestCase):
    def test_request_and_replies_match_the_sdk(self):
        self.assertTrue(PICTURE['loopback_peer_only']); self.assertTrue(PICTURE['synthetic_only'])
        capacity = PICTURE['buffer_bytes']; compared = 0
        for case in PICTURE['cases']:
            with self.subTest(case=case['case']):
                name = bytes.fromhex(case['name_hex'])
                packet = Stub().command(misc.PICTURE_WIRE, misc.picture_tail(name))
                sent = case['requests'][0]
                self.assertEqual(packet[32:].hex(), sent['tail']); self.assertEqual(len(packet), sent['size'])
                self.assertEqual(sent['command'], misc.PICTURE_WIRE); self.assertEqual(sent['family'], devfam.FAMILY)
                if case['reply_hex'] is None:
                    reply = None
                else:
                    raw = bytes.fromhex(case['reply_hex']); reply = (struct.unpack_from('!I', raw, 8)[0], raw[16:])
                if reply is None:  # large synthetic body: rebuilt from the capture's own generator
                    reply = (1, bytes(capacity + 1) if case['case'] == 'buffer_plus_one' else bytes((k * 7) & 255 for k in range(capacity)))
                status, body = reply
                if case['SDK_return']:
                    data = misc.picture_from_reply(status, body, capacity)
                    self.assertEqual(len(data), case['returned_length']); self.assertEqual(sha(data), case['written_sha256'])
                else:
                    with self.assertRaises(devfam.DevfamError) as caught:
                        misc.picture_from_reply(status, body, capacity)
                    self.assertEqual(caught.exception.sdk_error, case['SDK_error'])
                compared += 1
        self.assertEqual(compared, len(PICTURE['cases']))
        for bad in (b'', b'a\0b', b'N' * 201, 'text'):
            with self.assertRaises(ValueError):
                misc.picture_tail(bad)

    def test_picture_on_loopback_fake_camera(self):
        with support.no_vendor_sdk(), support.FakeCamera(blobs={misc.PICTURE_WIRE: bytes(range(256))}) as camera:
            device = native.Session(support.ROW).login()
            try:
                data = misc.get_picture_v30(device, b'ch01_pic_0001.jpg', 8192)
            finally:
                device.close()
        self.assertEqual(data, bytes(range(256)))
        self.assertEqual([e for e in camera.log if e[0] == misc.PICTURE_WIRE], [(misc.PICTURE_WIRE, b'ch01_pic_0001.jpg', True)])


class CoverageFile(unittest.TestCase):
    def test_coverage_entries(self):
        allowed = {'implemented_loopback', 'sdk_compared', 'client_side_python_equivalent', 'not_applicable_available_devices', 'not_done'}
        names = [row['name'] for row in COVERAGE]
        self.assertEqual(len(names), len(set(names)))
        for row in COVERAGE:
            with self.subTest(name=row['name']):
                self.assertIn(row['status'], allowed)
                self.assertEqual(row['kind'], 'function')
                self.assertTrue(row['evidence'])
                if row['status'] == 'not_done':
                    self.assertTrue(row.get('blocker'))
                if row['status'] == 'sdk_compared':
                    base = row['name']
                    if base in capture.OTHER_COVERED:
                        # backed by test_rest_functions_sdk_fixtures.json (resolve_server), compared in test_native_resolve.py
                        rest = json.loads((FIXTURE_DIR / 'test_rest_functions_sdk_fixtures.json').read_text(encoding='utf-8'))
                        section = capture.OTHER_SECTIONS[base]  # compared in test_native_t1.py / _upload.py / _resolve.py / _devfam_replies.py
                        self.assertIn(section, rest['sections']); self.assertEqual(row['module'], capture.OTHER_COVERED[base][0])
                        continue
                    self.assertTrue(base in VERIFIED or row.get('compared_via') in VERIFIED or base == PICTURE['function'], base)

    def test_closed_functions_have_no_stale_blocker(self):
        # A name closed through OTHER_COVERED must not keep an outdated BLOCKERS text
        # (OTHER_COVERED wins in the coverage, so the stale text would only mislead).
        self.assertEqual(sorted(set(capture.BLOCKERS) & set(capture.OTHER_COVERED)), [])

    def test_new_files_carry_the_license_notice(self):
        for path in [runtime_source('camera_native_devfam.py'), runtime_source('camera_native_devfam_vca.py'), runtime_source('camera_native_devfam_face.py'),
                     runtime_source('camera_native_devfam_misc.py'), runtime_source('camera_native_devfam_layouts.py'),
                     ROOT / 'tools' / 'devfam_functions_sdk_capture.py', Path(__file__)]:
            self.assertTrue(path.read_text(encoding='utf-8').startswith(
                '# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception'), path.name)


if __name__ == '__main__':
    unittest.main()
