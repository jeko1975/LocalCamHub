# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Long-connection (StartRemoteConfig) GET layouts against the original-SDK capture fixture.

The fixture was recorded by tools/bulk_remote_capture.py from HCNetSDK V6.1.9.4 on a
loopback fake peer with synthetic data (callback mode). These tests never load the DLL and
never contact a camera.
"""
import hashlib
import json
from pathlib import Path
import random
import struct
import unittest
from localcamhub_app.cameras.hikvision import camera_native as native
from localcamhub_app.cameras.hikvision import camera_native_bulk_config as bulk
from localcamhub_app.cameras.hikvision import camera_native_bulk_remote as remote
import native_control_test_support as support
from runtime_test_support import RUNTIME_SOURCES

ROOT = Path(__file__).resolve().parents[1]
FIXTURE_DIR = Path(__file__).resolve().parent / 'fixtures'
DATA = json.loads((FIXTURE_DIR / 'test_bulk_remote_sdk_fixtures.json').read_text(encoding='utf-8'))
ROWS = DATA['rows']
VERIFIED = {row['sdk']: row for row in ROWS.values() if row['result'] == 'verified'}
COVERAGE = json.loads((ROOT / 'docs' / 'coverage' / 'bulk_remote.json').read_text(encoding='utf-8'))


class Stub:
    def command(self, number, tail=b''):
        return struct.pack('!4I', 32 + len(tail), 0x63000000, 0, number) + bytes(16) + tail


def reply_inputs(row, spec):
    """'reply' delivery: the check bodies of the capture, rebuilt (same generator as
    tools/bulk_remote_capture.reply_check_input)."""
    size = spec['item_size']
    number = ROWS[row['twin']]['sdk'] if row.get('twin') else row['sdk']  # a twin replays its twin's bodies
    bodies = {'ones': b'\xff' * size, 'zero': bytes(size)}
    for seed in (1, 2, 3):
        body = bytearray(random.Random('remotecheck:%d:%d' % (number, seed)).randbytes(size))
        flags = random.Random('remoteflags:%d:%d' % (number, seed))
        for _start, _length, kind, origin, count in spec['view']:
            if kind == 'flist1':
                for k in range(count):
                    body[origin + k] = 1 if flags.random() < .5 else 0
        bodies['seed%d' % seed] = bytes(body)
    if row.get('twin'):
        bodies.update({'short%d' % n: bodies['seed1'][:n] for n in (0, 1, 7, 100)})
        bodies['longest'] = bodies['seed2'] + bytes(row['max_body'] - size)
    return bodies


def check_items(row, spec):
    """The item inputs of the capture checks, rebuilt (same generator as the capture)."""
    if spec.get('delivery') == 'reply':
        return reply_inputs(row, spec)
    fixed = [(k, v) for k, v in row.get('item_fixed', [])]
    length = spec['item_size']
    items = {'seed%d' % seed: bulk._fixed(random.Random('remotecheck:%d:%d' % (row['sdk'], seed)).randbytes(length), fixed)
             for seed in (1, 2, 3)}
    items['ones'] = bulk._fixed(b'\xff' * length, fixed)
    other = bytearray(items['seed1'])
    for k, table in spec['validated'].items():
        base = bytes.fromhex(dict((int(o), v) for o, v in fixed)[k])[0]
        accepted = [v for v in range(256) if table[v] == '1' and v != base]
        if accepted:
            other[k] = accepted[len(accepted) // 2]
    items['validated_other'] = bytes(other)
    return items


def blocks(*items, end=True):
    out = struct.pack('!4I', 16, 1, 1, 0)
    for item in items:
        payload = struct.pack('!I', 1) + item
        out += struct.pack('!2I', 8 + len(payload), remote.DATA) + payload
    if end:
        out += struct.pack('!2I', 12, remote.SUCCESS) + bytes(4)
    return out


class Fixture(unittest.TestCase):
    def test_capture_was_synthetic_and_loopback_only(self):
        self.assertTrue(DATA['loopback_peer_only']); self.assertTrue(DATA['synthetic_only']); self.assertTrue(DATA['no_camera_contacted'])
        self.assertTrue(VERIFIED)

    def test_layouts_are_exactly_the_verified_rows(self):
        self.assertEqual(set(remote.REMOTES), set(VERIFIED))
        for number, row in VERIFIED.items():
            spec = remote.REMOTES[number]
            self.assertEqual((spec['name'], spec['wire'], spec['family'], spec['item_size'], spec['struct_size']),
                             (row['name'], row['wire'], row['family'], row['item_size'], row['struct_size']))
            self.assertEqual(hashlib.sha256(json.dumps(spec['view']).encode()).hexdigest(), row['view_sha256'])
            self.assertFalse([s for s in spec['view'] if s[2] == 'x'])


class SdkComparison(unittest.TestCase):
    def test_item_views_reproduce_the_sdk_structures(self):
        for number, row in VERIFIED.items():
            spec = remote.REMOTES[number]; items = check_items(row, spec)
            for item in row['checks']:
                with self.subTest(command=row['name'], input=item['input']):
                    view = remote.reply_view if spec.get('delivery') == 'reply' else remote.item_view
                    self.assertEqual(bulk.digest(view(spec, items[item['input']])), item['sdk_sha256'])

    def test_twin_reads_like_its_reply_twin(self):
        rows = [(n, r) for n, r in VERIFIED.items() if r.get('twin')]
        self.assertTrue(rows)
        for number, row in rows:
            spec, twin = remote.REMOTES[number], remote.REMOTES[ROWS[row['twin']]['sdk']]
            self.assertTrue(row['request_equal_to_twin'])
            self.assertEqual((spec['wire'], spec['view'], spec['struct_size']), (twin['wire'], twin['view'], twin['struct_size']))
            self.assertTrue(all(not e['ok'] and e['requests'] == 0 for e in row['out_size_edges'].values()))
            self.assertEqual(row['beyond_max_body'], [[True, 43], [True, 43]])
            self.assertEqual(row['status13_item_status'], 23)
            self.assertEqual(spec['max_body'], row['max_body'])
            self.assertTrue(all(item['native_equal'] for item in row['checks']))
            with self.assertRaises(bulk.BulkConfigError):
                remote.reply_view(spec, bytes(spec['max_body'] + 1))

    def test_reply_bodies_reproduce_the_sdk_at_every_measured_length(self):
        rows = [(n, r) for n, r in VERIFIED.items() if r.get('delivery') == 'reply' and not r.get('twin')]
        self.assertTrue(rows)
        for number, row in rows:
            spec = remote.REMOTES[number]; seed1 = reply_inputs(row, spec)['seed1']
            self.assertEqual(spec['max_body'], row['max_body'])
            self.assertEqual(row['status13_events'], [[0, struct.pack('<I', 1003).hex()]])
            for item in row['short_checks']:
                with self.subTest(command=row['name'], length=item['length']):
                    self.assertTrue(item['native_equal'])
                    self.assertEqual(bulk.digest(remote.reply_view(spec, seed1[:item['length']])), item['sdk_sha256'])
            # A longer body is read up to item_size only (measured with random tails).
            self.assertEqual(remote.reply_view(spec, seed1 + b'\xa5' * 64), remote.reply_view(spec, seed1))
            with self.assertRaises(bulk.BulkConfigError):
                remote.reply_view(spec, bytes(spec['max_body'] + 1))

    def test_start_requests_reproduce_the_sdk(self):
        for number, row in VERIFIED.items():
            spec = remote.REMOTES[number]
            if spec['in_size'] < 4:
                self.assertEqual(remote.start_tail(spec, None).hex(), row['start_tail'])
                continue
            fixed = [(k, v) for k, v in row['start_fixed']]
            for item in row['start_checks']:
                with self.subTest(command=row['name'], input=item['input']):
                    start = bulk.synthetic_input(number, item['input'], spec['in_size'], fixed)
                    self.assertEqual(bulk.digest(remote.start_tail(spec, start)), item['sdk_sha256'])
            packet = remote.start_request(Stub(), spec)
            self.assertEqual((struct.unpack_from('!I', packet, 4)[0], struct.unpack_from('!I', packet, 12)[0],
                              struct.unpack_from('!H', packet, 30)[0]), (spec['family'], spec['wire'], spec['header_channel']))


class NoIO:
    def __getattr__(self, name):
        raise AssertionError('device touched')


class Policy(unittest.TestCase):
    def test_secret_bearing_reads_need_the_opt_in_before_io(self):
        for number, spec in remote.REMOTES.items():
            if bulk.secret_bearing(spec['name']):
                with self.subTest(number=number), self.assertRaises(bulk.OptInRequired):
                    remote.read_list(NoIO(), number)
        with self.assertRaises(bulk.NotMeasured):
            remote.read_list(NoIO(), 999999)

    def test_items_outside_the_measured_shape_fail_closed(self):
        number, spec = sorted(remote.REMOTES.items())[0]
        for item in (b'', bytes(spec['item_size'] - 1), bytes(spec['item_size'] + 1)):
            with self.assertRaises(bulk.BulkConfigError):
                remote.item_view(spec, item)
        for offset, table in spec['validated'].items():
            rejected = [v for v in range(256) if table[v] == '0']
            if rejected:
                item = bytearray(check_items(VERIFIED[number], spec)['seed1']); item[offset] = rejected[0]
                with self.assertRaises(bulk.BulkConfigError):
                    remote.item_view(spec, bytes(item))
        with self.assertRaises(bulk.BulkConfigError):
            remote.items_of(spec, struct.pack('!I', 2) + bytes(spec['item_size']))
        with self.assertRaises(ValueError):
            if spec['in_size'] >= 4:
                remote.start_tail(spec, bytes(spec['in_size'] + 1))
            else:
                remote.start_tail(spec, b'x')

    def test_getnext_rows_keep_the_measured_count_edge(self):
        for number, row in VERIFIED.items():
            spec = remote.REMOTES[number]
            self.assertEqual(spec.get('delivery', 'callback'), row.get('delivery', 'callback'))
            if spec.get('delivery') != 'getnext' or not spec.get('max_count'):
                continue
            with self.subTest(command=row['name']):
                self.assertEqual(row['max_count_measured'], {'3': True, '5': True, '128': True, '129': False})
                self.assertEqual(spec['item_stride'], row['item_stride'])
                item = check_items(row, spec)['seed1']
                record = item + bytes(range(256)) * (spec['item_stride'] // 256 + 1)
                record = record[:spec['item_stride']]
                views = remote.items_of(spec, struct.pack('!I', 128) + record * 128)
                self.assertEqual(views, [remote.item_view(spec, item)] * 128)
                for payload in (struct.pack('!I', 129) + record * 129, struct.pack('!I', 2) + record * 2 + b'\0',
                                struct.pack('!I', 2) + item * 2):
                    with self.assertRaises(bulk.BulkConfigError):
                        remote.items_of(spec, payload)


def plain():
    for number, spec in sorted(remote.REMOTES.items()):
        if not bulk.secret_bearing(spec['name']) and spec.get('delivery') != 'reply':
            return number, spec
    raise unittest.SkipTest('no non-secret long connection measured')


class LongCamera(support.FakeCamera):
    def __init__(self, wire, reply, **options):
        super().__init__(**options); self.long_wire, self.long_reply = wire, reply

    def _command(self, family, auth, command, body):
        if command == self.long_wire:
            with self.lock:
                self.log.append((command, body[16:], True))
            return self.long_reply
        return super()._command(family, auth, command, body)


class Loopback(unittest.TestCase):
    def read(self, reply, **options):
        number, spec = plain()
        with support.no_vendor_sdk(), LongCamera(spec['wire'], reply) as camera:
            device = native.Session(support.ROW).login()
            try:
                return remote.read_list(device, number, **options), camera, spec
            finally:
                device.close()

    def test_list_on_loopback_returns_the_sdk_structures(self):
        number, spec = plain(); items = check_items(VERIFIED[number], spec)
        value, camera, spec = self.read(blocks(items['seed1'], items['seed2']))
        self.assertEqual(value, [remote.item_view(spec, items['seed1']), remote.item_view(spec, items['seed2'])])
        self.assertEqual(sum(1 for entry in camera.log if entry[0] == spec['wire']), 1)
        self.assertEqual(camera.bad_auth, 0)

    def test_empty_list_and_failures(self):
        self.assertEqual(self.read(blocks())[0], [])
        number, spec = plain()
        for reply in (struct.pack('!4I', 16, 1, 1, 0) + struct.pack('!2I', 8, remote.FAILED),
                      struct.pack('!4I', 16, 1, 1, 0) + struct.pack('!2I', 8, 27),
                      struct.pack('!4I', 16, 1, 13, 0),
                      struct.pack('!4I', 16, 1, 1, 0) + struct.pack('!2I', 12, remote.SUCCESS) + struct.pack('!I', 1)):
            with self.subTest(reply=reply[16:].hex()), self.assertRaises(bulk.BulkConfigError):
                self.read(reply)


class ReplyLoopback(unittest.TestCase):
    def read(self, reply):
        number, spec = next((n, s) for n, s in sorted(remote.REMOTES.items()) if s.get('delivery') == 'reply')
        with support.no_vendor_sdk(), LongCamera(spec['wire'], reply) as camera:
            device = native.Session(support.ROW).login()
            try:
                return remote.read_list(device, number), camera, spec, number
            finally:
                device.close()

    def test_structure_in_the_start_reply(self):
        number, spec = next((n, s) for n, s in sorted(remote.REMOTES.items()) if s.get('delivery') == 'reply')
        body = reply_inputs(VERIFIED[number], spec)['seed2']
        value, camera, spec, number = self.read(struct.pack('!4I', 16 + len(body), 1, 1, 0) + body)
        self.assertEqual(value, [remote.reply_view(spec, body)])
        self.assertEqual(len(value[0]), spec['struct_size'])
        self.assertEqual(sum(1 for entry in camera.log if entry[0] == spec['wire']), 1)
        self.assertEqual(self.read(struct.pack('!4I', 16, 1, 1, 0))[0], [remote.reply_view(spec, b'')])
        with self.assertRaises(bulk.BulkConfigError):
            self.read(struct.pack('!4I', 16, 1, 13, 0))


class Coverage(unittest.TestCase):
    def test_statuses_follow_the_fixture(self):
        by_name = {entry['name']: entry for entry in COVERAGE}
        self.assertEqual(set(by_name), set(ROWS))
        for name, row in ROWS.items():
            self.assertEqual(by_name[name]['status'], 'sdk_compared' if row['result'] == 'verified' else 'not_done')

    def test_module_is_not_used_by_production(self):
        # The camera_native_fn_* modules (outside the server routes, like this one) may import
        # it; what matters is that no module reached from the server entry points does.
        import test_server_sdk_surface as surface
        self.assertNotIn('camera_native_bulk_remote', surface.reachable())
        for path in RUNTIME_SOURCES:
            if path.name.startswith(('test_', 'camera_native_bulk', 'camera_native_fn_')) or path.name == 'native_control_test_support.py':
                continue
            self.assertNotIn('camera_native_bulk_remote', path.read_text(encoding='utf-8', errors='ignore'), path.name)


if __name__ == '__main__':
    unittest.main()
