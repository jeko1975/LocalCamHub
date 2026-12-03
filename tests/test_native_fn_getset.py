# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""camera_native_fn_getset against the SDK bench fixture (no DLL, no network).

test_fn_getset_sdk_fixtures.json was written by tools/fn_getset_capture.py from the original
HCNetSDK talking to a loopback fake peer with synthetic data only. The check inputs are
rebuilt here from their labels (the same functions as the capture) and the native output is
compared with the SDK digest of each.
"""
from contextlib import contextmanager
import hashlib
import json
from pathlib import Path
import struct
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1]
FIXTURE_DIR = Path(__file__).resolve().parent / 'fixtures'
sys.path.insert(0, str(ROOT / 'tools'))
from localcamhub_app.cameras.hikvision import camera_native_bulk_config as bulk  # noqa: E402
from localcamhub_app.cameras.hikvision import camera_native_fn_getset as getset  # noqa: E402
import fn_getset_capture as tool  # noqa: E402

FIXTURE = FIXTURE_DIR / 'test_fn_getset_sdk_fixtures.json'
DATA = json.loads(FIXTURE.read_text(encoding='utf-8')) if FIXTURE.is_file() else {'rows': {}}
ROWS = DATA['rows']
ACK = struct.pack('!4I', 16, 1, 1, 0)
SYNTHETIC_LOGIN = dict(tool.login_bodies())['synthetic']


def sha(data):
    return hashlib.sha256(bytes(data)).hexdigest()


class Stub:
    def command(self, number, tail=b''):
        return struct.pack('!4I', 32 + len(tail), bulk.FAMILY, 0, number) + bytes(16) + tail


class Wire:
    def __init__(self, replies):
        self.replies, self.sent = list(replies), []

    def send(self, data):
        self.sent.append(bytes(data))

    def frame(self):
        size, family, status, command = struct.unpack_from('!4I', self.replies[0])
        body = self.replies.pop(0)[16:size]
        return family, status, command, body


class Device(Stub):
    def __init__(self, *replies):
        self.replies, self.wires = list(replies), []

    @contextmanager
    def wire(self):
        wire = Wire([self.replies.pop(0)]); self.wires.append(wire)
        yield wire


class NoIO:
    def __getattr__(self, name):
        raise AssertionError('I/O before the opt-in check')


def unique_names_not_compared(spec, structure):
    """True when check_unique_names refuses ``structure`` as a case not compared with the SDK."""
    try:
        getset.check_unique_names(spec, structure)
    except ValueError:
        return True
    except getset.BulkConfigError:
        return False
    return False


def packet_equal(test, packet, captured):
    fields = tool.packet_fields(packet)
    test.assertEqual({k: fields[k] for k in ('command', 'family', 'size', 'channel_be16', 'tail')},
                     {k: captured[k] for k in ('command', 'family', 'size', 'channel_be16', 'tail')})


class Coverage(unittest.TestCase):
    def test_every_target_has_a_row_and_compared_rows_are_generated(self):
        coverage = json.loads(tool.COVERAGE.read_text(encoding='utf-8'))
        self.assertEqual(sorted(item['name'] for item in coverage), sorted(tool.TARGETS))
        for item in coverage:
            row = ROWS.get(item['name'])
            if item['status'] == 'sdk_compared':
                self.assertTrue(row and row['verified'], item['name'])
                number = row['sdk']
                self.assertTrue(number in getset.GETS or number in getset.SETS or number in getset.STD_TABLES
                                or number in (getset.LOGIN_INFO, getset.VALID_PORT), item['name'])
            else:
                self.assertTrue(item.get('blocker'), item['name'])


class CoverageAcrossFiles(unittest.TestCase):
    """A not_done entry of this session's coverage files must not be compared in another file
    (GET_IPV6_LIST / GET_WIFI_CLIENT_LIST_INFO are compared in bulk_remote.json)."""
    def test_no_own_not_done_entry_is_compared_elsewhere(self):
        import sdk_families as families
        own = ('fn_maintenance_config.json', 'fn_maintenance_getset.json')
        folder = ROOT / 'docs' / 'coverage'
        stronger = {}
        for path in folder.glob('*.json'):
            if path.name in own:
                continue
            for item in json.loads(path.read_text(encoding='utf-8')):
                if families.coverage_class(item['status']) in ('compared_sdk', 'verified_physical'):
                    stronger[(item['kind'], item['name'])] = path.name
        clashes = ['%s: not_done in %s but compared in %s' % (item['name'], name, stronger[(item['kind'], item['name'])])
                   for name in own for item in json.loads((folder / name).read_text(encoding='utf-8'))
                   if item['status'] == 'not_done' and (item['kind'], item['name']) in stronger]
        self.assertEqual(clashes, [])


class CaptureTool(unittest.TestCase):
    def setUp(self):
        import tempfile
        self.temp = tempfile.TemporaryDirectory(); self.addCleanup(self.temp.cleanup)
        self.dir = Path(self.temp.name)

    def test_login_refusal_exits_3(self):
        import argparse
        from unittest import mock
        args = argparse.Namespace(journal=str(self.dir / 'journal'), only='NET_DVR_GET_SECURITY_CFG', sdk_dir='unused', jobs=1,
                                  redo=False, redo_base=False)
        with mock.patch.object(tool, '_child', return_value={'login_unavailable': 'refused'}):
            self.assertEqual(tool.capture(args), tool.EXIT_LOGIN_UNAVAILABLE)
        self.assertEqual(tool.EXIT_LOGIN_UNAVAILABLE, 3)

    def test_incomplete_journal_exits_4_and_writes_nothing(self):
        import argparse
        from unittest import mock
        targets = [self.dir / name for name in ('layouts.py', 'fixture.json', 'coverage.json')]
        for path in targets:
            path.write_text('before', encoding='utf-8')
        (self.dir / 'journal' / 'base').mkdir(parents=True); (self.dir / 'journal' / 'refined').mkdir()
        with mock.patch.object(tool, 'LAYOUTS', targets[0]), mock.patch.object(tool, 'FIXTURE', targets[1]), \
                mock.patch.object(tool, 'COVERAGE', targets[2]):
            self.assertEqual(tool.generate(argparse.Namespace(journal=str(self.dir / 'journal'), allow_partial=False)), tool.EXIT_INCOMPLETE)
        self.assertEqual(tool.EXIT_INCOMPLETE, 4)
        self.assertEqual([path.read_text(encoding='utf-8') for path in targets], ['before'] * 3)

    def verified_row(self, name):
        return {'name': name, 'sdk': 6210, 'direction': 'GET', 'result': 'verified', 'view': [[0, 4, 'w', 4, 1]], 'view_rules': [],
                'size': {'wire_size': 156, 'header': 'u16m4', 'abi_size': 152},
                'checks': [{'input': 'seed1', 'SDK_accepted': True, 'sdk_sha256': 'a' * 64, 'native_equal': True}],
                'cond_checks': [{'input': 'random1', 'SDK_accepted': True, 'sdk_sha256': 'b' * 64, 'native_equal': True}],
                'requests_ch1': [{'command': 1, 'family': 2, 'size': 3, 'channel_be16': 0, 'tail': '00'}]}

    def test_adopted_rows_are_listed_in_the_code_and_generated(self):
        self.assertIn('NET_DVR_GET_USER_RIGHT_CFG', tool.ADOPTED)
        coverage = {row['name']: row for row in json.loads((ROOT / 'docs' / 'coverage' / 'fn_maintenance_getset.json').read_text(encoding='utf-8'))}
        for name in tool.ADOPTED:
            with self.subTest(name=name):
                self.assertIn(name, tool.TARGETS)
                self.assertEqual((ROWS[name]['kind'], ROWS[name]['shape'].get('inputs')), ('get_view', 'bulk'))
                self.assertEqual(coverage[name]['status'], 'sdk_compared')
                self.assertIn('adopted from ' + tool.ADOPTED[name], coverage[name]['evidence'])

    def test_adopt_takes_only_verified_bulk_rows(self):
        name = 'NET_DVR_GET_USER_RIGHT_CFG'
        entry = tool.adopt(name, self.verified_row(name))
        self.assertEqual((entry['kind'], entry['verified'], entry['request']['packets']), ('get_view', True, self.verified_row(name)['requests_ch1']))
        self.assertTrue(entry['adopted'].startswith('adopted from ' + tool.ADOPTED[name]))
        for change in ({'result': 'condition_serialize_mismatch'}, {'name': 'NET_DVR_GET_OTHER'}, {'requests_ch1': []},
                       {'cond_checks': [{'input': 'random1', 'native_equal': False}]}, {'checks': []}):
            with self.subTest(change=change), self.assertRaises(ValueError):
                tool.adopt(name, dict(self.verified_row(name), **change))

    def test_capture_keeps_adopted_entries_and_rebuilds_lost_ones(self):
        import argparse
        from unittest import mock
        name = 'NET_DVR_GET_USER_RIGHT_CFG'
        journal = self.dir / 'journal'
        args = argparse.Namespace(journal=str(journal), only=name, sdk_dir='unused', jobs=1, redo=True, redo_base=False)
        (journal / 'base').mkdir(parents=True); (journal / 'refined').mkdir()
        base, refined = journal / 'base' / (name + '.json'), journal / 'refined' / (name + '.json')
        no_bench = mock.patch.object(tool, '_child', side_effect=AssertionError('bench used'))
        base.write_text(json.dumps(self.verified_row(name)), encoding='utf-8')
        with no_bench:  # lost entry: rebuilt from the bulk tool's verified row, no refinement
            self.assertEqual(tool.capture(args), 0)
        kept = refined.read_text(encoding='utf-8')
        self.assertEqual(tool.adopted_lost(journal), [])
        with no_bench:  # kept as it is, also with --redo
            self.assertEqual(tool.capture(args), 0)
        self.assertEqual(refined.read_text(encoding='utf-8'), kept)
        refined.write_text(json.dumps({'name': name, 'kind': 'unchanged'}), encoding='utf-8')
        base.write_text(json.dumps(dict(self.verified_row(name), result='condition_serialize_mismatch')), encoding='utf-8')
        self.assertEqual(tool.adopted_lost(journal), [name])
        with no_bench:  # an old bulk row is not adopted
            self.assertEqual(tool.capture(args), tool.EXIT_ADOPTION)

    def test_generate_refuses_a_journal_that_lost_an_adoption(self):
        import argparse
        from unittest import mock
        journal = self.dir / 'journal'
        (journal / 'base').mkdir(parents=True); (journal / 'refined').mkdir()
        for name in tool.TARGETS:
            for part in ('base', 'refined'):
                (journal / part / (name + '.json')).write_text('{}', encoding='utf-8')
        with mock.patch.object(tool, 'write_all', side_effect=AssertionError('written')):
            self.assertEqual(tool.generate(argparse.Namespace(journal=str(journal), allow_partial=False)), tool.EXIT_ADOPTION)

    def test_write_all_replaces_all_or_nothing(self):
        first, second = self.dir / 'a.txt', self.dir / 'b.txt'
        first.write_text('old a', encoding='utf-8'); second.write_text('old b', encoding='utf-8')
        with self.assertRaises(OSError):
            tool.write_all([(first, 'new a'), (second, 'new b'), (self.dir / 'missing' / 'c.txt', 'new c')])
        self.assertEqual((first.read_text(encoding='utf-8'), second.read_text(encoding='utf-8')), ('old a', 'old b'))
        self.assertEqual(sorted(p.name for p in self.dir.iterdir()), ['a.txt', 'b.txt'])
        tool.write_all([(first, 'new a'), (second, 'new b')])
        self.assertEqual((first.read_text(encoding='utf-8'), second.read_text(encoding='utf-8')), ('new a', 'new b'))


class GetViews(unittest.TestCase):
    def test_views_equal_the_sdk_on_every_check_input(self):
        compared = 0
        for name, row in ROWS.items():
            if row['kind'] != 'get_view' or row['sdk'] not in getset.GETS:
                continue
            spec = getset.GETS[row['sdk']]
            shape = tool.GetShape(row['shape'])
            inputs = dict(tool.check_inputs(shape, spec['view']))
            with self.subTest(name=name):
                self.assertEqual(sorted(inputs), sorted(c['input'] for c in row['checks']))
                for check in row['checks']:
                    self.assertEqual(sha(getset.sdk_view(row['sdk'], inputs[check['input']], SYNTHETIC_LOGIN)), check['sdk_sha256'], check['input'])
                channel = 0 if spec.get('channel') == 'none' else 1
                packet_equal(self, getset._request(Stub(), spec, channel), row['request'])
            compared += 1
        self.assertGreaterEqual(compared, 1)

    def test_login_cells_equal_the_sdk_on_three_logins(self):
        # GET_DEVICECFG_V50: physical check 2026-11-28 (C90) found cells 165/169/236 filled by the SDK
        # and the date word at 136 widened; the camera-shaped body (identifiers replaced) is checked.
        row = ROWS['NET_DVR_GET_DEVICECFG_V50']
        self.assertEqual(getset.GETS[3801]['login_cells'], {165: 63, 169: 64, 236: 65})
        inputs = dict(tool.check_inputs(tool.GetShape(row['shape']), getset.GETS[3801]['view']))
        self.assertIn('camera_like', inputs)
        for check in row['login_checks']:
            body = bytes.fromhex(check['body'])
            self.assertTrue(check['native_equal'])
            self.assertEqual(sha(getset.sdk_view(3801, inputs[check['input']], body)), check['sdk_sha256'], (check['login'], check['input']))
        with self.assertRaises(getset.BulkConfigError):
            getset.sdk_view(3801, inputs['camera_like'])  # no login body: refused, not guessed
        year = getset.sdk_view(3801, inputs['camera_like'], SYNTHETIC_LOGIN)[138:140]
        self.assertEqual(int.from_bytes(year, 'little'), 2025)

    def test_read_over_a_scripted_reply_and_guards(self):
        number = next(n for n, s in getset.GETS.items() if s['path'] == 'dvr')
        spec = getset.GETS[number]
        body = tool.GetShape({'sdk': number, 'path': 'dvr', 'size': {'wire_size': spec['wire_size'], 'header': spec['header'],
                                                                       'abi_size': spec['abi_size']}}).body(11)
        reply = struct.pack('!4I', 16 + len(body), 1, 1, 0) + body
        device = Device(reply)
        device.login_info = SYNTHETIC_LOGIN
        self.assertEqual(getset.read(device, number, 1, _allow_secret_bytes=True), getset.sdk_view(number, body, SYNTHETIC_LOGIN))
        if bulk.secret_bearing(spec['name']):
            with self.assertRaises(getset.OptInRequired):
                getset.read(NoIO(), number)
        with self.assertRaises(getset.BulkConfigError):
            getset.sdk_view(number, body[:-1])


class ZeroViews(unittest.TestCase):
    """GETs without data (GET_CLOUDSTORAGE_CFG): the SDK writes the structure all zero for every
    accepted reply; every other status ends with the error measured for it."""
    def rows(self):
        found = [(name, row) for name, row in ROWS.items() if row['kind'] == 'get_zero' and row['sdk'] in getset.GETS]
        self.assertGreaterEqual(len(found), 1)
        return found

    def test_zero_structure_on_every_check_reply_and_length_edges(self):
        for name, row in self.rows():
            spec = getset.GETS[row['sdk']]
            inputs = dict(tool.zero_inputs(row['sdk']))
            low, high = row['lengths']
            with self.subTest(name=name):
                self.assertEqual(spec['zero_view']['lengths'], row['lengths'])
                self.assertEqual(sorted(inputs), sorted(c['input'] for c in row['checks']))
                for check in row['checks']:
                    view = getset.sdk_view(row['sdk'], inputs[check['input']])
                    self.assertEqual((view, sha(view)), (bytes(spec['abi_size']), check['sdk_sha256']), check['input'])
                for length in (low, high):
                    self.assertEqual(getset.sdk_view(row['sdk'], b'\x5a' * length), bytes(spec['abi_size']))
                with self.assertRaises(getset.BulkConfigError):  # the SDK answers 43
                    getset.sdk_view(row['sdk'], bytes(high + 1))
                packet_equal(self, getset._request(Stub(), spec, 1), row['request'])

    def test_read_maps_every_status_as_the_sdk(self):
        for name, row in self.rows():
            spec = getset.GETS[row['sdk']]
            self.assertEqual({str(k): v for k, v in spec['zero_view']['status_errors'].items()}, row['status_errors'])
            device = Device(bench_frame(1, b'\x01' * 64))
            self.assertEqual(getset.read(device, row['sdk'], _allow_secret_bytes=True), bytes(spec['abi_size']))
            self.assertEqual(getset.read(Device(bench_frame(1)), row['sdk'], _allow_secret_bytes=True), bytes(spec['abi_size']))
            for status, error in row['status_errors'].items():
                for body in (b'', b'\x07' * 16):
                    with self.subTest(name=name, status=status, body=len(body)), self.assertRaises(getset.BulkConfigError) as raised:
                        getset.read(Device(bench_frame(int(status), body)), row['sdk'], _allow_secret_bytes=True)
                    self.assertEqual((raised.exception.sdk_error, raised.exception.outcome), (error, 'acknowledged'))
            with self.assertRaises(getset.BulkConfigError) as raised:  # a status never measured: no SDK error claimed
                getset.read(Device(bench_frame(70)), row['sdk'], _allow_secret_bytes=True)
            self.assertIsNone(getattr(raised.exception, 'sdk_error', None))
            if bulk.secret_bearing(spec['name']):  # the opt-in is checked before any I/O
                with self.assertRaises(getset.OptInRequired):
                    getset.read(NoIO(), row['sdk'])


def bench_frame(status, body=b''):
    return struct.pack('!4I', 16 + len(body), bulk.FAMILY, status, 0) + body


class SetSerializations(unittest.TestCase):
    def test_tails_equal_the_sdk_on_every_check_input(self):
        compared = 0
        for name, row in ROWS.items():
            if row['kind'] != 'set_serialize' or row['sdk'] not in getset.SETS:
                continue
            spec = getset.SETS[row['sdk']]
            shape = tool.SetShape(row['shape'])
            inputs = dict(tool.set_inputs(shape, spec['serialize']) + tool.switch_inputs(shape))
            with self.subTest(name=name):
                self.assertEqual(sorted(inputs), sorted(c['input'] for c in row['checks']))
                for check in row['checks']:
                    data = inputs[check['input']]
                    cut = len(shape.cond) if spec['path'] == 'device' else 0
                    if unique_names_not_compared(spec, data[cut:]):
                        # equal 48-byte name + password fields without a NUL: the SDK compares
                        # further (not modelled), refused natively
                        with self.assertRaises(ValueError):
                            getset.wire_body(row['sdk'], data[cut:], data[:cut] if cut else None)
                        continue
                    if spec['path'] == 'device':
                        tail = getset.wire_body(row['sdk'], data[cut:], data[:cut])
                    else:
                        tail = getset.wire_body(row['sdk'], data)
                    self.assertEqual(sha(tail), check['sdk_sha256'], check['input'])
            compared += 1
        self.assertGreaterEqual(compared, 1)

    def test_write_is_guarded_and_single_attempt(self):
        number = next(iter(getset.SETS))
        spec = getset.SETS[number]
        with self.assertRaises(getset.OptInRequired):
            getset.write(NoIO(), number, 1, bytes(spec['abi_size']))
        if bulk.secret_bearing(spec['name']):
            with self.assertRaises(getset.OptInRequired):
                getset.write(NoIO(), number, 1, bytes(spec['abi_size']), _allow_write=True)


class Silent(Stub):
    """A device that must not be contacted (no reply scripted)."""
    def __init__(self, login_info):
        self.login_info = login_info

    def wire(self):
        raise AssertionError('request sent')


def login_with(byte, value):
    body = bytearray(SYNTHETIC_LOGIN); body[byte] = value
    return bytes(body)


USER_LIST_GETS = {'NET_DVR_GET_USERCFG_V40': 6187, 'NET_DVR_GET_USERCFG_V50': 6246, 'NET_DVR_GET_USERCFG_V51': 4181}
USER_LIST_SETS = {'NET_DVR_SET_USERCFG_V40': 6188, 'NET_DVR_SET_USERCFG_V50': 6247, 'NET_DVR_SET_USERCFG_V51': 4182,
                  'NET_DVR_SET_USERCFG_V30': 1007}


class UserLists(unittest.TestCase):
    """GET_USERCFG_V40/V50/V51 and the inverse SETs (round 9 bis)."""

    def test_ipv6_text_forms_measured_on_the_sdk(self):
        # SDK outputs read from the GET_USERCFG_V40 user fields (ipv6edge inputs)
        cases = {'0' * 32: '::', '0' * 31 + '1': '::1', '0' * 24 + '01020304': '::1.2.3.4', '0' * 28 + '0102': '::102',
                 '0' * 20 + 'ffff01020304': '::ffff:1.2.3.4', '0' * 20 + 'ffff00000102': '::ffff:0.0.1.2',
                 '0' * 20 + 'ffff00000000': '::ffff:0.0.0.0', '0' * 16 + 'ffff000001020304': '::ffff:0:102:304',
                 'fe80' + '0' * 16 + '5efe01020304': 'fe80::5efe:102:304', '0' * 16 + '02005efe01020304': '::200:5efe:102:304',
                 'fe80' + '0' * 12 + '02005efe00000000': 'fe80::200:5efe:0:0', '0001' + '0' * 28: '1::',
                 '00010000000100000000000100000001': '1:0:1::1:0:1', '0001000000000001000000000001' + '0001': '1::1:0:0:1:1',
                 '00010002000300040005000600070000': '1:2:3:4:5:6:7:0'}
        for raw, text in cases.items():
            self.assertEqual(getset.ipv6_text(bytes.fromhex(raw)), text, raw)

    def test_rows_generated_with_gates(self):
        for name, number in USER_LIST_GETS.items():
            self.assertEqual(ROWS[name]['kind'], 'get_view')
            self.assertEqual(getset.GETS[number]['login_gates'][0]['byte'], 78)
        for name, number in USER_LIST_SETS.items():
            self.assertEqual(ROWS[name]['kind'], 'set_inverse')
            spec = getset.SETS[number]
            self.assertEqual({(g['byte'], g['bit']) for g in spec['login_gates']}, {(86, 7)} if number == 1007 else {(78, 7), (86, 7)})
            self.assertEqual(spec['unique_names']['error'], 79)

    def test_login_gates_equal_the_sdk(self):
        for name, number in USER_LIST_GETS.items():
            row = ROWS[name]
            body = tool.GetShape(row['shape']).body(tool.CHECK_SEEDS[0])
            with self.subTest(name=name):
                self.assertEqual(len(row['login_gate_checks']), len(tool.LOGIN_VARIANTS))
                for check in row['login_gate_checks']:
                    self.assertTrue(check['expected'], check['login'])
                    login = bytes.fromhex(check['login_body'])
                    if check['gate'] is None:
                        self.assertEqual(sha(getset.sdk_view(number, body, login)), check['sdk_sha256'], check['login'])
                    elif check['gate']['error'] is not None:
                        with self.assertRaises(getset.BulkConfigError) as raised:
                            getset.read(Silent(login), number, _allow_secret_bytes=True)
                        self.assertEqual(raised.exception.sdk_error, check['error'])
                    else:
                        with self.assertRaises(getset.NotMeasured):
                            getset.read(Silent(login), number, _allow_secret_bytes=True)
                with self.assertRaises(getset.BulkConfigError):
                    getset.sdk_view(number, body)  # no login body: refused, not guessed

    def test_inverse_sets_equal_the_sdk(self):
        for name, number in USER_LIST_SETS.items():
            row = ROWS[name]
            inputs = dict(tool.user_list_set_inputs(number))
            with self.subTest(name=name):
                self.assertEqual(sorted(inputs), sorted({c['input'] for c in row['set_checks']}))
                outcomes = set()
                for check in row['set_checks']:
                    structure = inputs[check['input']]
                    outcomes.add(check['native'])
                    if check['native'] == 'tail':
                        self.assertEqual(sha(getset.wire_body(number, structure)), check['tail_sha256'], check['input'])
                    elif check['native'] == 'error':
                        with self.assertRaises(getset.BulkConfigError) as raised:
                            getset.wire_body(number, structure)
                        self.assertEqual(raised.exception.sdk_error, check['error'])
                    else:
                        with self.assertRaises(ValueError):
                            getset.wire_body(number, structure)
                self.assertEqual(outcomes, {'tail', 'error', 'refused'})
                device = Device(ACK); device.login_info = SYNTHETIC_LOGIN
                result = getset.write(device, number, 1, inputs['seed%d' % tool.CHECK_SEEDS[0]], _allow_write=True, _allow_secret_bytes=True)
                self.assertTrue(result['acknowledged'])
                packet_equal(self, device.wires[0].sent[0], row['request'])
                gates = {(g['byte'], g['bit']): g for g in getset.SETS[number]['login_gates']}
                for (byte, bit), gate in gates.items():
                    silent = Silent(login_with(byte, 1 << bit))
                    expected = getset.NotMeasured if gate['error'] is None else getset.BulkConfigError
                    with self.assertRaises(expected):
                        getset.write(silent, number, 1, inputs['seed%d' % tool.CHECK_SEEDS[0]], _allow_write=True, _allow_secret_bytes=True)
                for check in row['login_gate_checks']:
                    self.assertTrue(check['expected'], check['login'])

    def test_invert_view_refuses_structures_no_get_produces(self):
        number = 6188
        structure = bytearray(dict(tool.user_list_set_inputs(number))['seed%d' % tool.CHECK_SEEDS[0]])
        for offset, value in ((8 + 48, 2), (8 + 112, 0), (8 + 16496, ord('x'))):
            bad = bytearray(structure); bad[offset] = value
            with self.assertRaises(ValueError, msg=offset):
                getset.wire_body(number, bytes(bad))

    def test_unique_names_and_byte_86_on_the_earlier_sets(self):
        for name in ('NET_DVR_SET_USERCFG', 'NET_DVR_SET_USERCFG_EX'):
            row = ROWS[name]; number = row['sdk']; spec = getset.SETS[number]
            with self.subTest(name=name):
                self.assertTrue(all(c['native_equal'] for c in row['extra_checks']['checks']))
                self.assertEqual({c['input'] for c in row['extra_checks']['checks'] if c['native'] == 'error'},
                                 {'dup_0_1', 'dup_0_last', 'dup_password_differs', 'dup_after_nul'})
                structure = bytearray(spec['abi_size'])
                rule = spec['unique_names']
                for user in (0, 1):
                    start = rule['first'] + rule['stride'] * user
                    structure[start:start + 4] = b'abc\0'
                with self.assertRaises(getset.BulkConfigError) as raised:
                    getset.wire_body(number, bytes(structure))
                self.assertEqual(raised.exception.sdk_error, 79)
        for name, row in ROWS.items():
            if row['kind'] == 'set_serialize' and row['sdk'] in getset.SETS:
                with self.subTest(name=name):
                    extra = row['extra_checks']
                    self.assertTrue(all(c['expected'] for c in extra['login_checks'] if c['gate'] is None))
                    self.assertEqual(bool(getset.SETS[row['sdk']].get('login_gates')), bool(extra['gates']))
                    if extra['gates']:
                        with self.assertRaises(getset.NotMeasured):
                            getset.write(Silent(login_with(86, 0x80)), row['sdk'], 1, bytes(getset.SETS[row['sdk']]['abi_size']),
                                         _allow_write=True, _allow_secret_bytes=True)


class StdTables(unittest.TestCase):
    def test_requests_equal_the_sdk(self):
        for name, row in ROWS.items():
            if row['kind'] != 'std_type_table' or row['sdk'] not in getset.STD_TABLES:
                continue
            for value, line in row['lines'].items():
                packet = getset.std_typed_request(Stub(), row['sdk'], int(value))
                self.assertEqual(packet[32 + 8 + 12:].decode('latin-1'), line)
            packet_equal(self, getset.std_typed_request(Stub(), row['sdk'], row['sample']['value']), row['sample']['packet'])
            for value in row['refused']:
                with self.assertRaises(getset.BulkConfigError) as raised:
                    getset.std_typed_request(NoIO(), row['sdk'], value)
                self.assertEqual(raised.exception.sdk_error, 17)
            xml = tool.SYNTHETIC_XML
            reply = struct.pack('!4I', 16 + 12 + len(xml), 7, 1, 0) + struct.pack('<3I', 12 + len(xml), 0, 1) + xml
            self.assertTrue(row['passthrough']['xml_equal'])
            self.assertEqual(getset.read_xml_typed(Device(reply), row['sdk'], 1), xml)


class MultiDevice(Stub):
    """One scripted reply per connection (None = connection closed)."""
    def __init__(self, *replies):
        self.replies, self.sent = list(replies), []

    @contextmanager
    def wire(self):
        from localcamhub_app.cameras.hikvision import camera_native as native
        reply = self.replies.pop(0)
        wire = Wire([reply] if reply is not None else [])
        if reply is None:
            def frame():
                raise native.NativeError('closed')
            wire.frame = frame
        yield wire
        self.sent.extend(wire.sent)


def frame_of(status, body=b''):
    return struct.pack('!4I', 16 + len(body), 1, status, 0) + body


class ValidPort(unittest.TestCase):
    def test_equals_the_sdk(self):
        row = ROWS['NET_DVR_GET_CURRENT_VALID_PORT']
        self.assertTrue(row['verified'])
        m = row['measured']
        for check in m['checks']:
            self.assertEqual(getset.valid_port_view(tool.valid_port_body(int(check['input'][9:]), check['size'])).hex(), check['output'])
        net = bytes(100)
        good = tool.valid_port_body(1, 1008)
        device = MultiDevice(frame_of(1, net), frame_of(1, good))
        self.assertEqual(getset.read_valid_port(device).hex(), m['checks'][0]['output'])
        self.assertEqual([struct.unpack_from('!I', p, 12)[0] for p in device.sent], [r['command'] for r in m['requests']])
        for label in ('status13', 'status0', 'status2', 'close', 'bare_ack'):
            ok, error = m['first_reply'][label][:2]
            first = None if label == 'close' else frame_of(1) if label == 'bare_ack' else frame_of(int(label[6:]))
            with self.assertRaises(getset.BulkConfigError) as raised:
                getset.read_valid_port(MultiDevice(first, frame_of(1, good)))
            self.assertEqual((ok, raised.exception.sdk_error), (False, error), label)
            ok, error = m['second_reply'][label]
            second = None if label == 'close' else frame_of(1) if label == 'bare_ack' else frame_of(int(label[6:]))
            with self.assertRaises(getset.BulkConfigError) as raised:
                getset.read_valid_port(MultiDevice(frame_of(1, net), second))
            self.assertEqual((ok, raised.exception.sdk_error), (False, error), label)
        for value, (ok, error) in m['second_reply']['word8'].items():
            body = tool.valid_port_body(0, 1064, int(value))
            if ok:
                self.assertEqual(len(getset.valid_port_view(body)), 6)
            else:
                with self.assertRaises(getset.BulkConfigError) as raised:
                    getset.valid_port_view(body)
                self.assertEqual(raised.exception.sdk_error, error)
        for size, (ok, error) in m['second_reply']['lengths'].items():
            size = int(size)
            if size < 12:
                continue
            if ok:
                getset.valid_port_view(tool.valid_port_body(0, size))
            else:
                with self.assertRaises(getset.BulkConfigError) as raised:
                    getset.valid_port_view(tool.valid_port_body(0, size))
                self.assertEqual(raised.exception.sdk_error, error, size)
        self.assertEqual(m['out_sizes']['0'], [False, 17])
        with self.assertRaises(getset.BulkConfigError):
            getset.read_valid_port(NoIO(), 0)


class LoginInfo(unittest.TestCase):
    def test_equals_the_sdk_output(self):
        row = ROWS.get('NET_DVR_GET_DEV_LOGIN_RET_INFO')
        if not row or not row.get('logins'):
            self.skipTest('login info not captured')
        for login in row['logins']:
            body = bytes.fromhex(login['body'])
            self.assertEqual(login['requests'], [])
            for call in login['calls']:
                if call['size'] == 0:
                    self.assertEqual((call['ok'], call['error']), (False, 17))
                    with self.assertRaises(getset.BulkConfigError) as raised:
                        getset.dev_login_ret_info(body, 0)
                    self.assertEqual(raised.exception.sdk_error, 17)
                    continue
                self.assertTrue(call['ok'] and call['returned_untouched'])
                self.assertEqual(call['extent'], getset.LOGIN_INFO_SIZE)
                self.assertEqual(sha(getset.dev_login_ret_info(body, call['size'])), call['sha256'])


if __name__ == '__main__':
    unittest.main()
