# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Generated bulk GET/SET/STD layouts against the original-SDK capture fixture.

The fixture was recorded by tools/bulk_config_capture.py from HCNetSDK V6.1.9.4 on a
loopback fake peer with synthetic data. These tests never load the DLL and never
contact a camera: they regenerate the same synthetic inputs and compare the native
outputs with the SDK's (sha256) and the native requests with the captured ones (tail,
size, command, family, header bytes 30:32).
"""
import hashlib
import json
from pathlib import Path
import struct
import unittest
from localcamhub_app.cameras.hikvision import camera_native as native
from localcamhub_app.cameras.hikvision import camera_native_bulk_config as bulk
import native_control_test_support as support
from runtime_test_support import runtime_source

ROOT = Path(__file__).resolve().parents[1]
FIXTURE_DIR = Path(__file__).resolve().parent / 'fixtures'
FIXTURE = FIXTURE_DIR / 'test_bulk_config_sdk_fixtures.json'
COVERAGE = ROOT / 'docs' / 'coverage' / 'bulk_config.json'
DATA = json.loads(FIXTURE.read_text(encoding='utf-8'))
ROWS = DATA['rows']
# Identifiers SDK-compared outside this tool: name -> section of test_rest_functions_sdk_fixtures.json
COMPARED_ELSEWHERE = {'NET_DVR_GET_STREAM_ATTACHINFO_CFG': 'stream_attach_info',
                      'NET_DVR_SET_START_VIDEOAUDIO': 'start_video_audio'}  # test_native_stream_cfg.py
REST_SECTIONS = json.loads((FIXTURE_DIR / 'test_rest_functions_sdk_fixtures.json').read_text(encoding='utf-8'))['sections']
# Rows handed to the maintenance session and compared by its capture: they count as compared
# here when docs/coverage/fn_maintenance_getset.json compares them with the same module.
COMPARED_BY_MAINTENANCE = {'NET_DVR_GET_CLOUDSTORAGE_CFG': 'camera_native_fn_getset'}
MAINTENANCE_COVERAGE = {entry['name']: entry for entry in json.loads(
    (ROOT / 'docs' / 'coverage' / 'fn_maintenance_getset.json').read_text(encoding='utf-8'))}
VERIFIED_GETS = {row['sdk']: row for row in ROWS.values() if row['direction'] == 'GET' and row['result'] == 'verified'}
VERIFIED_SETS = {row['sdk']: row for row in ROWS.values() if row['direction'] == 'SET' and row['result'] == 'verified'}
VERIFIED_STDS = {row['sdk']: row for row in ROWS.values() if row['result'] == 'verified_xml_mode'}
XML = DATA['synthetic_xml'].encode('utf-8')


class Stub:
    """Only the header framing of camera_native.Session.command (no session secrets)."""
    def command(self, number, tail=b''):
        return struct.pack('!4I', 32 + len(tail), 0x63000000, 0, number) + bytes(16) + tail


def compared(packet):
    tail = packet[32:]
    return {'size': len(packet), 'family': struct.unpack_from('!I', packet, 4)[0], 'command': struct.unpack_from('!I', packet, 12)[0],
            'channel_be16': struct.unpack_from('!H', packet, 30)[0], 'tail_len': len(tail), 'tail_sha256': hashlib.sha256(tail).hexdigest()}


def expected(request):
    return {key: request[key] for key in ('size', 'family', 'command', 'channel_be16', 'tail_len', 'tail_sha256')}


def fixed(row):
    return [tuple(item) for item in row.get('fixed', [])]


def get_body(row, label):
    size, header = row['size']['wire_size'], row['size']['header']
    extra = [tuple(item) for item in row.get('validated_fixed', [])]
    if label == 'validated_other':
        return bulk.validated_other(get_body(row, 'seed1'), row['validated'], extra)
    if label == 'ones':
        prefix = bulk.header_bytes(header, size)
        return bulk._fixed(prefix + b'\xff' * (size - len(prefix)), extra)
    if label.startswith('unionarm:'):
        gate, value, seed = map(int, label.split(':')[1:])
        fixed = [(0, bulk.header_bytes(header, size).hex())] if header != 'none' else []
        return bulk.union_arm_body(gate, value, seed, size, fixed + extra)
    return bulk._fixed(bulk.synthetic_body(row['sdk'], int(label[4:]), size, header), extra)


def get_view(get_row, seed):
    size = get_row['size']
    return bulk.sdk_view(get_row['sdk'], bulk.synthetic_body(get_row['sdk'], seed, size['wire_size'], size['header']))


def get_row_for(row):
    return ROWS.get(row['name'].replace('_SET_', '_GET_', 1))


def set_input(row, label):
    """The structure (device path: condition + structure) the capture fed to the SDK."""
    if label == 'sdk_view_of_zero_get':
        get_row = get_row_for(row); size, header = get_row['size']['wire_size'], get_row['size']['header']
        body = bulk._fixed(bytes(size), [(0, bulk.header_bytes(header, size).hex())] if header != 'none' else [])
        view = bulk.apply(bulk.GETS[get_row['sdk']]['view'], body, get_row['size']['abi_size'], bulk.GETS[get_row['sdk']].get('view_rules', ()))
        return struct.pack('<I', len(view)) + view[4:] if row.get('views_with_dwsize') else view
    if label.startswith('sdk_view_of_synthetic_get_seed'):
        seed = int(label.rsplit('seed', 1)[1]); view = get_view(get_row_for(row), seed)
        if row.get('views_with_dwsize'):
            view = struct.pack('<I', len(view)) + view[4:]
        if row['path'] == 'device':
            return bulk.synthetic_input(row['sdk'], 'random%d' % seed, row['cond_size'], bulk.condition_fixed(row['cond_size'])) + view
        return view
    size = row['abi_size'] + (row['cond_size'] if row['path'] == 'device' else 0)
    if label == 'validated_other':
        extra = [item for item in fixed(row) if str(item[0]) in row['validated']]
        return bulk.validated_other(bulk.synthetic_input(row['sdk'], 'random1', size, fixed(row)), row['validated'], extra)
    if label.startswith('sentinel:'):
        _tag, offset, base = label.split(':', 2)
        return bulk.sentinel_input(row['sdk'], base, size, fixed(row), (int(offset),))
    return bulk.synthetic_input(row['sdk'], label, size, fixed(row))


def native_set(row, source):
    if row['path'] == 'device':
        return bulk.wire_body(row['sdk'], source[row['cond_size']:], source[:row['cond_size']])
    return bulk.wire_body(row['sdk'], source)


def first_structure(row):
    if row.get('verified_get_input'):
        view = get_view(get_row_for(row), 0)
        return struct.pack('<I', len(view)) + view[4:] if row.get('views_with_dwsize') else view
    if row['abi_size'] < 4:
        return bytes(row['abi_size'])  # 1..3-byte extents: no dwSize word (as the capture sent them)
    return struct.pack('<I', row['abi_size']) + bytes(row['abi_size'] - 4)


class Fixture(unittest.TestCase):
    def test_capture_was_synthetic_and_loopback_only(self):
        self.assertTrue(DATA['loopback_peer_only']); self.assertTrue(DATA['synthetic_only']); self.assertTrue(DATA['no_camera_contacted'])
        self.assertTrue(VERIFIED_GETS); self.assertTrue(VERIFIED_SETS)

    def test_generated_layouts_are_exactly_the_verified_rows(self):
        self.assertEqual(set(bulk.GETS), set(VERIFIED_GETS)); self.assertEqual(set(bulk.SETS), set(VERIFIED_SETS))
        self.assertEqual(set(bulk.STDS), set(VERIFIED_STDS))
        for number, row in VERIFIED_GETS.items():
            spec = bulk.GETS[number]
            self.assertEqual((spec['name'], spec['path'], spec['wire'], spec['family'], spec['wire_size'], spec['header'], spec['abi_size']),
                             (row['name'], row['path'], row['wire'], row['family'], row['size']['wire_size'], row['size']['header'], row['size']['abi_size']))
            self.assertEqual(hashlib.sha256(json.dumps([list(s) for s in spec['view']]).encode()).hexdigest(), row['view_sha256'])
        for number, row in VERIFIED_SETS.items():
            spec = bulk.SETS[number]
            self.assertEqual((spec['name'], spec['path'], spec['wire'], spec['family'], spec['abi_size'], spec['body_size']),
                             (row['name'], row['path'], row['wire'], row['family'], row['abi_size'], row['body_size']))
            self.assertEqual(hashlib.sha256(json.dumps([list(s) for s in spec['serialize']]).encode()).hexdigest(), row['serialize_sha256'])
        for number, row in VERIFIED_STDS.items():
            spec = bulk.STDS[number]
            self.assertEqual((spec['name'], spec['direction'], spec['wire'], spec['template']),
                             (row['name'], row['direction'], row['xml_mode']['wire'], row['xml_mode']['template']))

    def test_no_unmapped_cell_in_generated_layouts(self):
        for table, key in ((bulk.GETS, 'view'), (bulk.SETS, 'serialize')):
            for number, spec in table.items():
                with self.subTest(number=number):
                    self.assertFalse([s for s in spec[key] if s[2] == 'x'])


class SdkComparison(unittest.TestCase):
    def test_get_views_reproduce_the_sdk_outputs(self):
        for number, row in VERIFIED_GETS.items():
            for item in row['checks']:
                with self.subTest(command=row['name'], input=item['input']):
                    if item.get('native_refused'):
                        # Outside the measured domain (GET_JPEG_CAPTURE_CFG_V40: lists past the
                        # structure, where the SDK writes past the caller's buffer): refused.
                        with self.assertRaises(ValueError):
                            bulk.sdk_view(number, get_body(row, item['input']))
                        continue
                    self.assertEqual(bulk.digest(bulk.sdk_view(number, get_body(row, item['input']))), item['sdk_sha256'])

    def test_set_serializations_reproduce_the_sdk_outputs(self):
        for number, row in VERIFIED_SETS.items():
            for item in row['checks']:
                with self.subTest(command=row['name'], input=item['input']):
                    source = set_input(row, item['input'])
                    if item.get('native_refused'):
                        with self.assertRaises(ValueError):
                            native_set(row, source)
                    else:
                        self.assertEqual(bulk.digest(native_set(row, source)), item['sdk_sha256'])

    def test_device_conditions_reproduce_the_sdk_tails(self):
        for number, row in VERIFIED_GETS.items():
            if row['path'] != 'device':
                continue
            spec = bulk.GETS[number]
            if row.get('cond_size') == 0:
                # Empty condition: one constant tail, the one captured twice.
                self.assertEqual(bulk.request(Stub(), spec)[32:].hex(), spec['tail_const'])
                continue
            for item in row['cond_checks']:
                with self.subTest(command=row['name'], input=item['input']):
                    cond = bulk.synthetic_input(number, item['input'], row['cond_size'], bulk.condition_fixed(row['cond_size']))
                    self.assertEqual(bulk.digest(bulk.request(Stub(), spec, cond=cond)[32:]), item['sdk_sha256'])

    def test_get_requests_match_the_sdk_requests(self):
        for number, row in VERIFIED_GETS.items():
            spec = bulk.GETS[number]
            for channel, key in ((1, 'requests_ch1'), (2, 'requests_ch2')):
                with self.subTest(command=row['name'], channel=channel):
                    self.assertEqual(compared(bulk.request(Stub(), spec, channel)), expected(row[key][0]))

    def test_set_requests_match_the_sdk_requests(self):
        for number, row in VERIFIED_SETS.items():
            spec = bulk.SETS[number]; abi = first_structure(row)
            for channel in (1, 2):
                with self.subTest(command=row['name'], channel=channel):
                    if spec.get('parts'):
                        packets = bulk.part_requests(Stub(), spec, channel, bulk.wire_body(number, abi))
                        captured = row['first_structure'][str(channel)]['requests']
                        self.assertEqual([compared(q) for q in packets], [expected(c) for c in captured])
                        continue
                    if row['path'] == 'device':
                        cond = bulk.default_condition(row['cond_size'], channel)
                        packet = bulk.request(Stub(), spec, channel, bulk.wire_body(number, abi, cond), cond=cond)
                    else:
                        packet = bulk.request(Stub(), spec, channel, bulk.wire_body(number, abi))
                    self.assertEqual(compared(packet), expected(row['first_structure'][str(channel)]['requests'][0]))

    def test_std_requests_match_the_sdk_requests(self):
        for number, row in VERIFIED_STDS.items():
            spec = bulk.STDS[number]
            for channel in (1, 2, 13):
                with self.subTest(command=row['name'], channel=channel):
                    packet = bulk.std_request(Stub(), spec, channel, XML if spec['direction'] == 'SET' else b'')
                    self.assertEqual(compared(packet), expected(row['xml_mode']['requests_ch%d' % channel][0]))


class NoIO:
    def __getattr__(self, name):
        raise AssertionError('device touched')


class Policy(unittest.TestCase):
    def test_secret_bearing_reads_need_explicit_opt_in_before_io(self):
        for number, spec in bulk.GETS.items():
            if bulk.secret_bearing(spec['name']):
                with self.subTest(number=number), self.assertRaises(bulk.OptInRequired):
                    bulk.read(NoIO(), number)
        for number, spec in bulk.STDS.items():
            if spec['direction'] == 'GET' and bulk.secret_bearing(spec['name']):
                with self.subTest(number=number), self.assertRaises(bulk.OptInRequired):
                    bulk.read_xml(NoIO(), number)
        with self.assertRaises(bulk.NotMeasured):
            bulk.read(NoIO(), 999999)
        with self.assertRaises(bulk.NotMeasured):
            bulk.read_xml(NoIO(), 999999)

    def test_every_write_needs_the_write_opt_in_before_anything_else(self):
        for value in (False, 1, None, 'yes'):
            for number in list(bulk.SETS) + [999999]:
                with self.subTest(number=number, value=value), self.assertRaises(bulk.OptInRequired):
                    bulk.write(NoIO(), number, 1, b'', _allow_write=value)
            for number in [n for n, s in bulk.STDS.items() if s['direction'] == 'SET'] + [999999]:
                with self.subTest(number=number, value=value), self.assertRaises(bulk.OptInRequired):
                    bulk.write_xml(NoIO(), number, 1, b'', _allow_write=value)

    def test_secret_bearing_writes_also_need_the_secret_opt_in(self):
        for number, spec in bulk.SETS.items():
            if bulk.secret_bearing(spec['name']):
                with self.subTest(number=number), self.assertRaises(bulk.OptInRequired):
                    bulk.write(NoIO(), number, 1, b'', _allow_write=True)

    def test_reply_shape_and_structure_size_fail_closed(self):
        number, spec = next(iter(sorted(bulk.GETS.items())))
        for body in (b'', bytes(spec['wire_size'] - 1), bytes(spec['wire_size'] + 1)):
            with self.assertRaises(bulk.BulkConfigError):
                bulk.sdk_view(number, body)
        number, spec = next(iter(sorted(bulk.SETS.items())))
        with self.assertRaises(ValueError):
            bulk.wire_body(number, bytes(spec['abi_size'] + 1))

    def test_float_fields_refuse_values_outside_the_compared_domain(self):
        segments = [(0, 2, 'f16r', 0, 1000)]
        for value in (float('nan'), float('inf'), -1.0, 70.0):
            with self.subTest(value=value), self.assertRaises(ValueError):
                bulk.apply(segments, struct.pack('<f', value), 2)
        self.assertEqual(bulk.apply(segments, struct.pack('<f', 0.0155), 2), struct.pack('!H', 16))  # single precision
        self.assertEqual(bulk.apply([(0, 2, 'f16t', 0, 1000)], struct.pack('<f', 0.0155), 2), struct.pack('!H', 15))


# SetDVRConfig(NET_DVR_SET_FTPCFG) on the loopback bench: IPv4 text at structure offset 8,
# four wire bytes at 8 (octets reversed). Measured on 2026-11-27, synthetic values only.
MEASURED_IPV4_TEXT = {
    b'1.2.3.4': '04030201', b'9.8.7.6': '06070809', b'': '00000000', b'255.255.255.255': 'ffffffff',
    b'1.2.3': '00000000', b'1': '00000000', b'0x0a.1.1.1': '00000000', b'010.1.1.1': '0101010a',
    b'256.1.1.1': '00000000', b' 1.2.3.4': '04030201', b'1.2.3.4 ': '04030201', b'1.2.3.4x': '04030201',
    b'1.2.3.4.5': '04030201', b'a.b.c.d': '00000000', b'1..2.3': '00000000', b'01.02.03.04': '04030201',
    b'-1.2.3.4': '00000000', b'+1.2.3.4': '04030201', b'1.2.3.4\t': '04030201', b'192.168.1.200': 'c801a8c0',
    b'1.2.3.-4': '00000000', b'::1': '00000000', b'0x7f.1': '00000000', b'1.2.3.4abcdefgh': '04030201',
    b'\x81\x82': '00000000',
}


class MeasuredConversions(unittest.TestCase):
    """Value-dependent conversions learned by the second capture pass."""
    def test_ipv4_text_matches_the_bench_measurements(self):
        for text, wire in MEASURED_IPV4_TEXT.items():
            with self.subTest(text=text):
                field = (text + bytes(16))[:16]
                self.assertEqual(bulk.apply([(0, 4, 'a4', 0, 1)], field, 4).hex(), wire)

    def test_ipv4_text_outside_the_compared_domain_is_refused(self):
        for field in (b'1.2.3.4111111111', b'1.2.3.45678901234', b'1.2.3.4555555555\0'):
            with self.subTest(field=field), self.assertRaises(ValueError):
                bulk.apply([(0, 4, 'a4', 0, 1)], field[:16], 4)
        # Decided inside the field although there is no NUL: no number can start here.
        self.assertEqual(bulk.apply([(0, 4, 'a4', 0, 1)], b'\x81' * 16, 4), bytes(4))

    def test_ipv6_text(self):
        field = (b'1:2:3:4:5:6:7:8' + bytes(128))[:128]
        self.assertEqual(bulk.apply([(0, 16, 'a6', 0, 0)], field, 16).hex(), '00010002000300040005000600070008')
        self.assertEqual(bulk.apply([(0, 16, 'a6', 0, 0)], b'\xff' * 128, 16), bytes(16))
        for text in (b'9.8.7.6', b'::ffff:1.2.3.4', b'1::2::3'):
            with self.subTest(text=text), self.assertRaises(ValueError):
                bulk.apply([(0, 16, 'a6', 0, 0)], (text + bytes(128))[:128], 16)

    def test_strings_bits_and_tables(self):
        self.assertEqual(bulk.apply([(0, 6, 'z', 0, 1)], b'ab\0cde', 6), b'ab\0\0\0\0')
        source = bytes((2, 3, 1, 0))
        self.assertEqual(bulk.apply([(0, 1, 'or', 0x80, 1)] + [(0, 1, 'bl', k, k) for k in range(4)], source, 1), bytes((0x86,)))
        self.assertEqual(bulk.apply([(0, 1, 'or', 0, 1)] + [(0, 1, 'b1', k, k) for k in range(4)], source, 1), bytes((0x04,)))
        self.assertEqual(bulk.apply([(0, 1, 'or', 0, 1)] + [(0, 1, 'pack', k, k) for k in range(4)], source, 1), bytes((0x07,)))
        table = bytes(range(256)).replace(b'\x06', b'\x09', 1).hex()
        self.assertEqual(bulk.apply([(0, 1, 't', 0, table)], b'\x06', 1), b'\x09')

    def test_single_precision_float_views(self):
        self.assertEqual(bulk.apply([(0, 4, 'g32', 0, 1000)], b'\xff' * 4, 4).hex(), '6f12834a')

    def test_two_branch_float_conversion_matches_the_bench_thresholds(self):
        # SetDVRConfig(NET_DVR_SET_REFERENCE_REGION), first float32 (bisection on the bit
        # pattern) for which the SDK sent W + 1 instead of W. Measured 2026-11-27.
        for whole, first in MEASURED_FLOAT_THRESHOLDS.items():
            bits = struct.unpack('<I', struct.pack('<f', first))[0]
            below = struct.unpack('<f', struct.pack('<I', bits - 1))[0]
            at = struct.unpack('<f', struct.pack('<I', bits))[0]
            with self.subTest(whole=whole):
                self.assertEqual(bulk.apply([(0, 2, 'f16k', 0, 1000)], struct.pack('<f', at), 2), struct.pack('!H', whole + 1))
                self.assertEqual(bulk.apply([(0, 2, 'f16k', 0, 1000)], struct.pack('<f', below), 2), struct.pack('!H', whole))
        for value in (float('nan'), -0.5, 65.536):  # the SDK wraps 65.536 to 0: never compared
            with self.subTest(value=value), self.assertRaises(ValueError):
                bulk.apply([(0, 2, 'f16k', 0, 1000)], struct.pack('<f', value), 2)

    def test_bitmap_channel_lists(self):
        # Measured on GET_ALARMINCFG_V40 / GET_EXCEPTIONCFG_V40: wire byte 0x81 -> bit
        # indices 0 and 7 ('blist', LE32 count first), channel numbers 1 and 8 ('blist1');
        # 'blistn' has no count word; free entries are 0xFFFFFFFF.
        source = bytes([0, 0x81, 0x02])
        ff = 0xffffffff
        self.assertEqual(bulk.apply([(0, 4 + 4 * 16, 'blist', 1, 16)], source, 68), struct.pack('<17I', 3, 0, 7, 9, *[ff] * 13))
        self.assertEqual(bulk.apply([(0, 4 + 4 * 16, 'blist1', 1, 16)], source, 68), struct.pack('<17I', 3, 1, 8, 10, *[ff] * 13))
        self.assertEqual(bulk.apply([(4, 4 * 16, 'blistn', 1, 16)], source, 68), bytes(4) + struct.pack('<16I', 0, 7, 9, *[ff] * 13))
        self.assertEqual(bulk.apply([(0, 4 * 16, 'blistn1', 1, 8)], source, 64), struct.pack('<16I', 1, 8, *[ff] * 14))
        with self.assertRaises(ValueError):  # more set bits than entries: never compared
            bulk.apply([(0, 8, 'blistn', 1, 16)], source, 8)

    def test_truncating_bitmap_lists(self):
        # Measured on GET_RULECFG_V42: 96 bits, 64 entries; with every bit set the SDK lists the
        # first 64 channel numbers and writes the capacity as the count.
        source = bytes([0]) + bytes([0xff]) * 12
        out = bulk.apply([(0, 4 + 4 * 64, 'blistt1', 1, 96)], source, 260)
        self.assertEqual(out, struct.pack('<65I', 64, *range(1, 65)))
        # Within the capacity it behaves like 'blist1'.
        small = bytes([0, 0x81]) + bytes(11)
        self.assertEqual(bulk.apply([(0, 260, 'blistt1', 1, 96)], small, 260),
                         bulk.apply([(0, 260, 'blist1', 1, 96)], small, 260))
        self.assertNotIn('blistt1', bulk.INVERTIBLE)  # truncation loses bits: no SET inverse

    def test_framed_reply_headers(self):
        # BE16 = length - 4 (GET_ROI_DETECT_NUM 664 -> 660), BE16 = length - 2 (thirteenth pass).
        self.assertEqual(bulk.header_bytes('u16m4', 664), struct.pack('>H', 660))
        self.assertEqual(bulk.header_bytes('u16m2', 102), struct.pack('>H', 100))
        self.assertIn('u16m4', bulk.HEADERS); self.assertIn('u16m2', bulk.HEADERS)

    def test_affine_float_views(self):
        # Measured on GET_CAMERA_SETUPCFG (1200 random words): float32 of the unsigned BE32
        # / 1000 - 360 in double precision; a zero word reads -360.0.
        segment = (0, 4, 'f32a', 0, [1000, -360.0])
        self.assertEqual(bulk.apply([segment], bytes(4), 4), struct.pack('<f', -360.0))
        self.assertEqual(bulk.apply([segment], struct.pack('>I', 1), 4), struct.pack('<f', 1 / 1000 - 360))
        self.assertEqual(bulk.apply([segment], b'\xff' * 4, 4), struct.pack('<f', 0xffffffff / 1000 - 360))

    def test_milli32_set_floats(self):
        # SET_CAMERA_SETUPCFG on the bench (rule of camera_native_fn_getset.milli32): offset 360,
        # 0 -> 360000, below -360 signed, NaN -> 0, the rounding digit taken from x * 10000.
        self.assertEqual(bulk.milli32(0.0, 360), 360000)
        self.assertEqual(bulk.milli32(-361.0, 360), 0xfffffc18)
        self.assertEqual(bulk.milli32(-1000.0, 360), 0xfff63c00)
        self.assertEqual(bulk.milli32(float('nan'), 360), 0)
        self.assertEqual(bulk.milli32(713619.5625, 360), 713979585)
        self.assertEqual(bulk.milli32(4284121.5), 4284121601)
        self.assertEqual(bulk.milli32(0.0155), 16)
        out = bulk.apply([(0, 4, 'm32a', 0, 360.0)], struct.pack('<f', 0.0), 4)
        self.assertEqual(out, struct.pack('>I', 360000))

    def test_clamped_points_and_rectangles(self):
        # Measured on SET_PICCFG (704 x 576 frame), 100 random cases with no exception.
        frame = [704, 576]
        point = lambda x, y: bulk.apply([(0, 4, 'pt16', 0, frame)], struct.pack('<HH', x, y), 4)
        self.assertEqual(point(705, 577), struct.pack('>HH', 704, 576))
        self.assertEqual(point(1000, 100), struct.pack('>HH', 704, 100))
        self.assertEqual(point(703, 575), struct.pack('>HH', 703, 575))
        rect = lambda *v: struct.unpack('>4H', bulk.apply([(0, 8, 'rc16', 0, frame)], struct.pack('<4H', *v), 8))
        self.assertEqual(rect(100, 100, 700, 570), (100, 100, 604, 476))
        self.assertEqual(rect(600, 500, 200, 200), (600, 500, 104, 76))
        self.assertEqual(rect(65535, 65535, 5, 5), (704, 576, 0, 0))
        self.assertEqual(rect(10, 20, 694, 556), (10, 20, 694, 556))

    def test_index_list_bitmap(self):
        # Measured on SET_PICCFG_V40: LE32 indices up to the first 0xFFFFFFFF set their bit
        # (lowest bit first); the zero structure is index 0 everywhere -> bit 0.
        seg = [(0, 2, 'ilist', 0, [4, 16, 16])]

        def bits(words, gate=0):
            source = bytearray(struct.pack('<4I', *words) + bytes(4)); source[16] = gate
            return bulk.apply(seg, bytes(source), 2)
        self.assertEqual(bits([0, 0, 0, 0]), b'\x01\x00')
        self.assertEqual(bits([1, 3, 0xFFFFFFFF, 2]), b'\x0a\x00')
        self.assertEqual(bits([9, 15, 16, 0xFFFFFFFE]), b'\x00\x82')
        self.assertEqual(bits([0xFFFFFFFF, 1, 2, 3]), b'\x00\x00')
        self.assertEqual(bits([1, 2, 3, 4], gate=3), b'\x00\x00')
        with self.assertRaises(ValueError):
            bits([1, 2, 3, 4], gate=1)  # the SDK refused gate 1 (error 17)
        # SET_JPEG_CAPTURE_CFG_V40: index 1 = bit 0; 0 and indices past the width are skipped.
        first = [(0, 2, 'ilist', 0, [4, 16, None, 1])]
        self.assertEqual(bulk.apply(first, struct.pack('<4I', 1, 0, 16, 17), 2), b'\x01\x80')
        self.assertEqual(bulk.apply(first, struct.pack('<4I', 3, 0xFFFFFFFF, 1, 2), 2), b'\x04\x00')

    def test_or_shifted_entries(self):
        # Measured on SET_USERCFG: BE32 = OR of LE32 entries shifted by their bit (values
        # above 1 spill into the next bits, as on the SDK).
        seg = [(0, 4, 'orsh', 0, [[0, 0], [4, 1], [8, 2]])]
        word = lambda *v: struct.unpack('>I', bulk.apply(seg, struct.pack('<3I', *v), 4))[0]
        self.assertEqual(word(1, 2, 0), 5)
        self.assertEqual(word(2, 3, 0), 6)
        self.assertEqual(word(1, 0, 3), 13)
        self.assertEqual(word(0x80000000, 1, 0), 0x80000002)
        self.assertEqual(word(0, 0x80000000, 0), 0)

    def test_xor_fields(self):
        # Measured on SET_USER_RIGHT_CFG: the user field goes on the wire XOR 73 8B 55 44.
        seg = [(0, 6, 'xor', 2, '738b5544738b')]
        self.assertEqual(bulk.apply(seg, b'\x00\x00admin\x00', 6), bytes(a ^ b for a, b in zip(b'admin\x00', bytes.fromhex('738b5544738b'))))
        self.assertEqual(bulk.apply(seg, bytes(8), 6), bytes.fromhex('738b5544738b'))

    def test_cumulative_lists(self):
        # Measured on GET_JPEG_CAPTURE_CFG_V40: each list starts at its region shifted by the
        # indices written before it in its group; regions are filled with 0xFF first.
        seg = [(0, 48, 'cumlists', 0, [3, 16, 12, 8, 1, [0, 2]])]
        words = lambda out: list(struct.unpack('<12I', out))
        out = bulk.apply(seg, bytes([0b101, 0b10, 0b1]), 48)
        self.assertEqual(words(out), [1, 3, 0xFFFFFFFF, 0, 0xFFFFFFFF, 0xFFFFFFFF, 2, 0,
                                      1, 0xFFFFFFFF, 0xFFFFFFFF, 0])
        self.assertEqual(words(bulk.apply(seg, bytes(3), 48)), [0xFFFFFFFF, 0xFFFFFFFF, 0xFFFFFFFF, 0, 0xFFFFFFFF, 0xFFFFFFFF, 0xFFFFFFFF, 0,
                                                               0xFFFFFFFF, 0xFFFFFFFF, 0xFFFFFFFF, 0])
        with self.assertRaises(ValueError):  # the SDK writes past the structure here
            bulk.apply([(0, 16, 'cumlists', 0, [2, 8, 8, 8, 1, [0]])], bytes([0xFF, 0xFF]), 16)

    def test_count_gated_records(self):
        # Measured on GET_PLAYLIST: record i is written only when count byte 6 is above i,
        # and its validated byte is checked only then.
        source = bytes([0, 0, 0, 0, 0, 0, 2, 0]) + bytes([7, 8, 9])
        segments = [(0, 3, 'w', 8, 1), (0, 1, 'cgate', 6, 0), (1, 1, 'cgate', 6, 1), (2, 1, 'cgate', 6, 2)]
        self.assertEqual(bulk.apply(segments, source, 3), bytes([7, 8, 0]))
        spec = {'validated': {10: '0' + '1' * 255}, 'validated_gate': {10: (6, 2)}}
        bulk.check_validated(spec, source[:10] + b'\0')  # record 2 beyond the count: not checked
        with self.assertRaises(bulk.BulkConfigError):
            bulk.check_validated(spec, source[:6] + b'\3' + source[7:10] + b'\0')

    def test_byte_flag_lists(self):
        # Measured on GET_WORK_STATUS_V50: each flag byte equal to 1 lists its index + 1 as
        # LE32, ascending; other values are ignored; free entries are 0xFFFFFFFF.
        source = bytes([9, 1, 0, 2, 1, 0xff, 1])
        out = bulk.apply([(0, 24, 'flist1', 1, 6)], source, 24)
        self.assertEqual(out, struct.pack('<6I', 1, 4, 6, *[0xffffffff] * 3))
        with self.assertRaises(ValueError):  # more flags than entries: never compared
            bulk.apply([(0, 8, 'flist1', 1, 6)], source, 8)

    def test_flag_pair_lists(self):
        # Measured on GET_ALARMINCFG_V40: only flag bytes equal to 1 count (2, 0x80, 0xFF are
        # ignored); pair = (index + 1, byte of the second array), then 0xFFFFFFFF pairs.
        source = bytes([1, 2, 1, 0xff]) + bytes([0x5a, 9, 0x07, 3])
        ff = 0xffffffff
        out = bulk.apply([(0, 4 + 8 * 4, 'fpair', 0, [4, 4])], source, 36)
        self.assertEqual(out, struct.pack('<9I', 2, 1, 0x5a, 3, 0x07, ff, ff, ff, ff))
        with self.assertRaises(ValueError):
            bulk.apply([(0, 4 + 8, 'fpair', 0, [4, 4])], source, 12)

    def test_ipv6_text_as_the_sdk_writes_it(self):
        # test_bulk_config_ipv6_fixtures.json: the SDK's text for edge-case addresses (bench).
        data = json.loads((FIXTURE_DIR / 'test_bulk_config_ipv6_fixtures.json').read_text(encoding='utf-8'))
        self.assertTrue(data['loopback_peer_only'] and data['synthetic_only'] and data['no_camera_contacted'])
        for raw, text in data['texts'].items():
            with self.subTest(raw=raw):
                self.assertEqual(bulk.ipv6_text(bytes.fromhex(raw)), text)
        self.assertEqual(bulk.ipv6_text(bytes(12) + bytes((1, 2, 3, 4))), '::1.2.3.4')  # ipaddress: ::102:304

    def test_login_byte86_bit7_gates_the_transformed_sets(self):
        data = json.loads((FIXTURE_DIR / 'test_bulk_config_login_gate_fixtures.json').read_text(encoding='utf-8'))
        changed = {row['name'] for row in data['rows'].values() if row['changed']} | {'NET_DVR_SET_SNMPCFG_V30'}
        gated = {spec['name'] for spec in list(bulk.SETS.values()) + [s for s in bulk.STDS.values() if s['direction'] == 'SET']
                 if spec.get('login_gate')}
        present = {spec['name'] for spec in list(bulk.SETS.values()) + list(bulk.STDS.values())}
        self.assertEqual(gated, changed & present)
        number = next(n for n, spec in sorted(bulk.SETS.items()) if spec.get('login_gate') and not bulk.secret_bearing(spec['name']))
        spec = bulk.SETS[number]
        abi = struct.pack('<I', spec['abi_size']) + bytes(spec['abi_size'] - 4)

        class Device(NoIO):
            def __init__(self, info):
                object.__setattr__(self, 'login_info', info)

            def __getattr__(self, name):
                raise AssertionError('device touched')
        flagged = bytearray(100); flagged[86] = 0x80
        for info, error in ((bytes(flagged), bulk.NotMeasured), (b'', bulk.BulkConfigError), (bytes(80), bulk.BulkConfigError)):
            with self.subTest(info=len(info)), self.assertRaises(error):
                bulk.write(Device(info), number, 1, abi, _allow_write=True, _allow_secret_bytes=True)

    def test_login_byte64_bit3_gates_get_aid_rulecfg_v41(self):
        # Maintenance report (18d0ef8), checked on the bench: with bit 3 of byte 64 of the login
        # reply GET_AID_RULECFG_V41 sends 0x115035 instead of its measured command.
        gated = {spec['name']: spec['login_gate'] for spec in bulk.GETS.values() if spec.get('login_gate')}
        self.assertEqual(gated, {'NET_DVR_GET_AID_RULECFG_V41': {'byte': 64, 'bit': 3}})
        number = next(n for n, spec in bulk.GETS.items() if spec['name'] == 'NET_DVR_GET_AID_RULECFG_V41')

        class Device(NoIO):
            def __init__(self, info):
                object.__setattr__(self, 'login_info', info)

            def __getattr__(self, name):
                raise AssertionError('device touched')
        flagged = bytearray(100); flagged[64] = 0x08
        for info, error in ((bytes(flagged), bulk.NotMeasured), (b'', bulk.BulkConfigError), (bytes(60), bulk.BulkConfigError)):
            with self.subTest(info=len(info)), self.assertRaises(error):
                bulk.read(Device(info), number)

    def test_login_variant_gets_need_their_login_bit(self):
        # Fourteenth pass: GET_ALARMIN_PARAM_V50 measured only under a login whose reply has bit 7 of
        # byte 95 (another request); without it nothing is sent.
        needing = {spec['name']: spec['login_require'] for spec in bulk.GETS.values() if spec.get('login_require')}
        self.assertEqual(needing, {'NET_DVR_GET_ALARMIN_PARAM_V50': {'byte': 95, 'bit': 7}})
        number = next(n for n, spec in bulk.GETS.items() if spec['name'] == 'NET_DVR_GET_ALARMIN_PARAM_V50')

        class Device(NoIO):
            def __init__(self, info):
                object.__setattr__(self, 'login_info', info)

            def __getattr__(self, name):
                raise AssertionError('device touched')
        for info, error in ((bytes(100), bulk.NotMeasured), (b'', bulk.BulkConfigError), (bytes(90), bulk.BulkConfigError)):
            with self.subTest(info=len(info)), self.assertRaises(error):
                bulk.read(Device(info), number)

    def test_inverse_of_a_get_view(self):
        # SET measured as the inverse of its GET (SET_ALARMINCFG_V40): copies written back,
        # list -> bitmap, pairs -> flag 1 and second byte, the other bytes the SDK's constants.
        view = [(0, 4, 'w', 0, 1), (4, 4 + 4 * 16, 'blist', 4, 16), (72, 4 + 8 * 4, 'fpair', 6, [4, 10])]
        wire = bytes([9, 8, 7, 6, 0x81, 0x02, 1, 0, 1, 0, 5, 0, 7, 0])
        abi = bulk.apply(view, wire, 108)
        self.assertEqual(bulk.invert_view(view, abi, len(wire), bytes(len(wire)).hex()), wire)
        bad = bytearray(abi); struct.pack_into('<2I', bad, 4, 1, 99)  # bit 99 outside a 16-bit map
        with self.assertRaises(ValueError):
            bulk.invert_view(view, bytes(bad), len(wire), bytes(len(wire)).hex())
        with self.assertRaises(ValueError):
            bulk.invert_view([(0, 4, 'f16', 0, 10)], abi, len(wire), bytes(len(wire)).hex())

    def test_condition_decimal_slots(self):
        # Measured on GET_ALARMIN_PARAM_LIST(_V50): '%04u' per LE32 word, values 0..9999 only.
        spec = {'cond_size': 12, 'decimal': [['d0', 4, 2]], 'template': 'GET /x?id={d0}', 'header_channel': 'none',
                'wire': 0x117000, 'family': 0x63000000}
        cond = struct.pack('<3I', 12, 7, 9999)
        self.assertEqual(bulk.decimal_values(spec, cond), {'d0': '00079999'})
        self.assertIn(b'GET /x?id=00079999', bulk.std_request(Stub(), spec, 1, cond=cond))
        for bad in (struct.pack('<3I', 12, 10000, 0), struct.pack('<3I', 11, 0, 0), b'\0' * 11):
            with self.subTest(cond=bad.hex()), self.assertRaises(ValueError):
                bulk.decimal_values(spec, bad)

    def test_condition_text_slots(self):
        charset = ''.join('1' if 0x21 <= v < 0x7f else '0' for v in range(256))
        spec = {'cond_size': 12, 'slots': [['s0', 4, 8]], 'charset': charset, 'template': 'GET /x/{s0}\r\n', 'body_template': '',
                'wire': 0x117000, 'family': 0x63000000, 'header_channel': 'none'}
        size = struct.pack('<I', 12)
        self.assertEqual(bulk.slot_values(spec, size + b'ab1\0\0\0\0\0'), {'s0': 'ab1'})
        packet = bulk.std_request(Stub(), spec, 1, cond=size + b'ab1\0\0\0\0\0')
        self.assertIn(b'GET /x/ab1\r\n', packet)
        for cond in (size + b'abcdefgh', size + b'a b\0\0\0\0\0', b'short', bytes(4) + b'ab1\0\0\0\0\0'):
            with self.subTest(cond=cond), self.assertRaises(ValueError):
                bulk.slot_values(spec, cond)

    def test_zero_status_word_prefix(self):
        # GET_PRESET_NAME: only a first DWORD of zero was accepted by the SDK.
        self.assertEqual(bulk.header_bytes('z32', 26628), bytes(4))
        self.assertEqual(bulk.synthetic_body(3383, 1, 64, 'z32')[:4], bytes(4))

    def test_word_floats_truncate_in_single_precision(self):
        # NET_DVR_SET_ALARMIN_PARAM BE32 / 10: 6553.69971f * 10 rounds to 65537.0f.
        self.assertEqual(bulk.apply([(0, 4, 'f32t', 0, 10)], struct.pack('<f', 6553.69971), 4), struct.pack('!I', 65537))
        self.assertEqual(bulk.apply([(0, 4, 'f32t', 0, 10)], struct.pack('<f', 0.4), 4), struct.pack('!I', 4))

    def test_sequential_bit_words_and_or_tables(self):
        segments = [(0, 4, 'sbd', 0, 0), (0, 4, 'sbd', 1, 1), (0, 4, 'sbd', 2, 2)]
        self.assertEqual(bulk.apply(segments, bytes((3, 0, 1)), 4), struct.pack('!I', 7))
        segments = [(0, 4, 'sba', 0, 0), (0, 4, 'sba', 1, 1), (0, 4, 'sba', 2, 2)]
        self.assertEqual(bulk.apply(segments, bytes((3, 0, 1)), 4), struct.pack('!I', 5))
        table = bytes(0x10 if value else 0 for value in range(256)).hex()
        self.assertEqual(bulk.apply([(0, 1, 'or', 1, 1), (0, 1, 'tor', 0, table)], b'\x05', 1), b'\x11')
        self.assertEqual(bulk.apply([(0, 1, 'or', 1, 1), (0, 1, 'tor', 0, table)], b'\x00', 1), b'\x01')


MEASURED_FLOAT_THRESHOLDS = {
    3: 0.00349999988, 10: 0.0104999999, 1000: 1.00049996, 2047: 2.04750013, 4000: 4.0005002, 6000: 6.0005002,
    6500: 6.5005002, 6552: 6.55250025, 6553: 6.5539999, 6554: 6.55499983, 7000: 7.00099993, 8000: 8.0010004,
    8191: 8.19200039, 8192: 8.19299984, 16000: 16.0010014, 32730: 32.7310028,
}


STRUCT_ROWS = {row['sdk']: row for row in DATA.get('std_struct_rows', {}).values() if row['result'] == 'verified'}


class StdStructureMode(unittest.TestCase):
    """SetSTDConfig byDataType 0: native XML rendering against the captured SDK XML."""
    def test_generated_entries_are_exactly_the_verified_rows(self):
        self.assertEqual(set(bulk.STD_STRUCTS), set(STRUCT_ROWS))
        for number, row in STRUCT_ROWS.items():
            spec = bulk.STD_STRUCTS[number]
            self.assertEqual((spec['name'], spec['wire'], spec['template'], spec['size']), (row['name'], row['wire'], row['template'], row['in_size']))

    def test_xml_reproduces_the_sdk(self):
        for number, row in STRUCT_ROWS.items():
            spec = bulk.STD_STRUCTS[number]; inputs = dict(bulk.std_struct_inputs(number, spec))
            for item in row['checks']:
                with self.subTest(command=row['name'], input=item['input']):
                    if item.get('native_refused'):
                        with self.assertRaises(ValueError):
                            bulk.std_struct_xml(spec, inputs[item['input']])
                    else:
                        self.assertTrue(item['equal'])
                        self.assertEqual(bulk.digest(bulk.std_struct_xml(spec, inputs[item['input']])), item['sdk_sha256'])

    def test_requests_match_the_sdk(self):
        for number, row in STRUCT_ROWS.items():
            spec = bulk.STD_STRUCTS[number]; zero = dict(bulk.std_struct_inputs(number, spec))['zero']
            for channel in (1, 2, 13):
                with self.subTest(command=row['name'], channel=channel):
                    packet = bulk.std_request(Stub(), spec, channel, bulk.std_struct_xml(spec, zero))
                    self.assertEqual(compared(packet), expected(row['requests'][str(channel)][0]))

    def test_write_struct_gates_come_first(self):
        with self.assertRaises(bulk.OptInRequired):
            bulk.write_struct(NoIO(), 0, 1, b'')
        for number, spec in bulk.STD_STRUCTS.items():
            if any(marker in spec['name'] for marker in bulk.MOTION_MARKERS):
                with self.subTest(command=spec['name']), self.assertRaises(bulk.OptInRequired):
                    bulk.write_struct(NoIO(), number, 1, b'', _allow_write=True)

    def test_bytes_outside_the_measured_fields_are_refused(self):
        for number, spec in bulk.STD_STRUCTS.items():
            data = bytearray(dict(bulk.std_struct_inputs(number, spec))['zero'])
            used = set(range(4))
            for field in spec['fields']:
                if 'offset' in field:
                    used |= set(range(field['offset'], field['offset'] + (4 if field['kind'] == 'float' else field.get('width', 1))))
            free = [k for k in range(len(data)) if k not in used]
            if free:
                data[free[0]] = 1
                with self.subTest(command=spec['name']), self.assertRaises(ValueError):
                    bulk.std_struct_xml(spec, bytes(data))


class CountWordLists(unittest.TestCase):
    """dwCount 0xFFFFFFFF lists in the count-word form (login bit 5 of byte 65)."""
    ROWS_CW = {row['sdk']: row for row in ROWS.values() if row['result'] == 'verified_count_words'}

    def test_layouts_are_exactly_the_verified_rows(self):
        self.assertTrue(self.ROWS_CW)
        self.assertEqual(set(bulk.ALL_LISTS), set(self.ROWS_CW))
        for number, row in self.ROWS_CW.items():
            spec, form = bulk.ALL_LISTS[number], row['count_word_form']
            self.assertEqual((spec['wire'], spec['tail_const'], spec['capacity'], spec['abi_size'], spec['login_require']),
                             (form['wire'], form['tail_const'], form['capacity'], form['abi_size'], form['login_require']))
            self.assertEqual(spec['abi_size'], 4 + 4 * spec['capacity'])

    def test_check_bodies_reproduce_the_sdk(self):
        for number, row in self.ROWS_CW.items():
            form = row['count_word_form']
            self.assertEqual([c['input'] for c in form['checks']], list(bulk.COUNT_WORD_LABELS))
            for item in form['checks']:
                body = bulk.count_word_input(number, item['input'], form['capacity'])
                with self.subTest(command=row['name'], input=item['input']):
                    self.assertTrue(item['native_equal'])
                    if item['SDK_accepted']:
                        self.assertEqual(bulk.digest(bulk.count_words(body, form['capacity'])), item['sdk_sha256'])
                    else:
                        with self.assertRaises(bulk.BulkConfigError) as caught:
                            bulk.count_words(body, form['capacity'])
                        self.assertEqual(caught.exception.sdk_error, item['sdk_error'])
            self.assertEqual(form['statuses'], {'13': 23, '2': 2, '0': 9})

    def test_terminated_list_cuts_the_body_at_the_first_sentinel(self):
        number, spec = next((n, s) for n, s in bulk.SETS.items() if s.get('tlist'))
        t = spec['tlist']; cond = spec['cond_size']
        full = bulk.default_condition(cond, 1) + struct.pack('<I', spec['abi_size']) + bytes(spec['abi_size'] - 4)
        whole = bulk.wire_body(number, full[cond:], full[:cond])
        self.assertEqual(len(whole), t['entries_at'] + 4 * t['max'])
        self.assertEqual(struct.unpack_from('!I', whole, t['count_at'])[0], t['max'])
        for index in (0, 3, t['max'] - 1):
            source = bytearray(full)
            struct.pack_into('<I', source, t['origin'] + 4 * index, 0xFFFFFFFF)
            struct.pack_into('<I', source, t['origin'] + 4 * (index + 1) if index + 1 < t['max'] else t['origin'], 0xFFFFFFFF)
            body = bulk.wire_body(number, bytes(source[cond:]), bytes(source[:cond]))
            first = 0 if index + 1 >= t['max'] else index
            with self.subTest(index=index):
                self.assertEqual(len(body), t['entries_at'] + 4 * first)
                self.assertEqual(struct.unpack_from('!I', body, t['count_at'])[0], first)
                self.assertEqual(body[:t['count_at']], whole[:t['count_at']])

    def test_login_bit_is_checked_before_any_io(self):
        number, spec = sorted(bulk.ALL_LISTS.items())[0]

        class Device(NoIO):
            def __init__(self, info):
                object.__setattr__(self, 'login_info', info)

            def __getattr__(self, name):
                raise AssertionError('device touched')
        for info, error in ((bytes(100), bulk.NotMeasured), (b'', bulk.BulkConfigError), (bytes(60), bulk.BulkConfigError)):
            with self.subTest(info=len(info)), self.assertRaises(error):
                bulk.read_all_list(Device(info), number)
        with self.assertRaises(bulk.NotMeasured):
            bulk.read_all_list(Device(bytes(100)), 999999)

    def test_read_on_loopback(self):
        number, spec = sorted(bulk.ALL_LISTS.items())[0]
        body = bulk.count_word_input(number, 'n3', spec['capacity'])
        with support.no_vendor_sdk(), support.FakeCamera(blobs={spec['wire']: body}) as camera:
            device = native.Session(support.ROW).login()
            try:
                info = bytearray(device.login_info.ljust(100, b'\0')); info[spec['login_require']['byte']] |= 1 << spec['login_require']['bit']
                device.login_info = bytes(info)
                value = bulk.read_all_list(device, number)
            finally:
                device.close()
        self.assertEqual(value, bulk.count_words(body, spec['capacity']))
        sent = [entry for entry in camera.log if entry[0] == spec['wire']]
        self.assertEqual(len(sent), 1)
        self.assertEqual(sent[0][1], bytes.fromhex(spec['tail_const']))
        self.assertEqual(camera.bad_auth, 0)


def plain(table, path):
    for number, spec in sorted(table.items()):
        if not bulk.secret_bearing(spec['name']) and spec['path'] == path and spec.get('channel', 'none') in ('none', 'header') \
                and not spec.get('login_gate') and not spec.get('login_require'):  # gated rows need the login body (own tests)
            return number, spec
    raise unittest.SkipTest('no plain verified entry for %s' % path)


class Loopback(unittest.TestCase):
    def test_read_on_loopback_returns_the_sdk_view(self):
        for path in ('dvr', 'device'):
            with self.subTest(path=path):
                number, spec = plain(bulk.GETS, path)
                body = bulk.synthetic_body(number, 1, spec['wire_size'], spec['header'])
                with support.no_vendor_sdk(), support.FakeCamera(blobs={spec['wire']: body}) as camera:
                    device = native.Session(support.ROW).login()
                    try:
                        value = bulk.read(device, number)
                    finally:
                        device.close()
                self.assertEqual(value, bulk.sdk_view(number, body)); self.assertEqual(camera.bad_auth, 0)
                self.assertEqual(sum(1 for entry in camera.log if entry[0] == spec['wire']), 1)

    def test_read_rejection_is_not_hidden(self):
        number, spec = plain(bulk.GETS, 'dvr')
        with support.no_vendor_sdk(), support.FakeCamera(status={spec['wire']: 13}):
            device = native.Session(support.ROW).login()
            try:
                with self.assertRaises(bulk.BulkConfigError) as caught:
                    bulk.read(device, number)
            finally:
                device.close()
        self.assertEqual(caught.exception.sdk_error, spec.get('status13_error'))

    def test_write_on_loopback_single_attempt(self):
        number, spec = plain(bulk.SETS, 'dvr')
        abi = struct.pack('<I', spec['abi_size']) + bytes(spec['abi_size'] - 4)
        try:
            bulk.wire_body(number, abi)
        except ValueError:
            raise unittest.SkipTest('zero structure outside the compared domain')
        for status, accepted in ((1, True), (0, False)):
            with self.subTest(status=status), support.no_vendor_sdk(), support.FakeCamera(status={spec['wire']: status}) as camera:
                device = native.Session(support.ROW).login()
                try:
                    if accepted:
                        self.assertTrue(bulk.write(device, number, 1, abi, _allow_write=True)['acknowledged'])
                    else:
                        with self.assertRaises(bulk.CommandUncertain):
                            bulk.write(device, number, 1, abi, _allow_write=True)
                finally:
                    device.close()
                self.assertEqual(sum(1 for entry in camera.log if entry[0] == spec['wire']), 1)

    def test_write_in_parts_on_loopback(self):
        # SET_CCDPARAMCFG_EX (measured): three requests; the first two may answer 13 and
        # are passed over, any other refusal stops the write.
        number, spec = next(((n, s) for n, s in sorted(bulk.SETS.items()) if s.get('parts')), (None, None))
        if number is None:
            raise unittest.SkipTest('no SET sent in parts')
        abi = first_structure(VERIFIED_SETS[number])
        wires = [part['wire'] for part in spec['parts']]
        cases = (({}, True, 3), ({wires[0]: 13}, True, 3), ({wires[-1]: 13}, False, 3), ({wires[1]: 0}, False, 2))
        for status, accepted, sent in cases:
            replies = {wire: 1 for wire in wires}; replies.update(status)
            with self.subTest(status=status), support.no_vendor_sdk(), support.FakeCamera(status=replies) as camera:
                device = native.Session(support.ROW).login()
                try:
                    if accepted:
                        self.assertEqual(bulk.write(device, number, 1, abi, _allow_write=True)['parts'], 3)
                    else:
                        with self.assertRaises(bulk.CommandUncertain):
                            bulk.write(device, number, 1, abi, _allow_write=True)
                finally:
                    device.close()
                self.assertEqual(sum(1 for entry in camera.log if entry[0] in wires), sent)

    def test_std_xml_read_and_write_on_loopback(self):
        gets = [(n, s) for n, s in sorted(bulk.STDS.items()) if s['direction'] == 'GET' and not bulk.secret_bearing(s['name'])]
        sets = [(n, s) for n, s in sorted(bulk.STDS.items()) if s['direction'] == 'SET' and not bulk.secret_bearing(s['name'])]
        if not gets or not sets:
            raise unittest.SkipTest('no plain STD entry')
        number, spec = gets[0]
        body = struct.pack('<3I', 12 + len(XML), 0, 1) + XML
        with support.no_vendor_sdk(), support.FakeCamera(blobs={spec['wire']: body}) as camera:
            device = native.Session(support.ROW).login()
            try:
                self.assertEqual(bulk.read_xml(device, number, 1), XML)
            finally:
                device.close()
        sent = [entry for entry in camera.log if entry[0] == spec['wire']]
        self.assertEqual(len(sent), 1)
        self.assertEqual(sent[0][1], bulk.std_request(Stub(), spec, 1)[32:])
        number, spec = sets[0]
        with support.no_vendor_sdk(), support.FakeCamera(status={spec['wire']: 1}) as camera:
            device = native.Session(support.ROW).login()
            try:
                self.assertTrue(bulk.write_xml(device, number, 1, XML, _allow_write=True)['acknowledged'])
            finally:
                device.close()
        self.assertEqual(sum(1 for entry in camera.log if entry[0] == spec['wire']), 1)

    def test_physical_read_defects_2026_11_28(self):
        # Three defects found by the read-only physical check (C90 / C6N): the camera
        # answered and the SDK accepted, the native reader refused. The camera bytes of
        # these replies were not kept by the check (only their size and status), so the
        # bodies below have the measured shape with synthetic content.
        by_name = {spec['name']: number for number, spec in bulk.GETS.items()}
        stds = {spec['name']: number for number, spec in bulk.STDS.items()}
        # 1. GET_SECURITYMODE: the camera sent 24 bytes; the SDK accepts 1..24 and reads the
        # structure from 24 (first DWORD nonzero, a zero one is refused with error 6).
        number = by_name['NET_DVR_GET_SECURITYMODE']; spec = bulk.GETS[number]
        self.assertEqual((spec['wire_size'], spec.get('header_rule')), (24, 'lead_nonzero'))
        body = bulk.synthetic_body(number, 1, 24, 'none')
        body = (b'\x01' + body[1:]) if not any(body[:4]) else body
        self.assertEqual(len(bulk.sdk_view(number, body)), spec['abi_size'])
        for bad in (bytes(4) + body[4:], body[:1]):
            with self.assertRaises(bulk.BulkConfigError):
                bulk.sdk_view(number, bad)
        # 2. GET_ALARMSOUNDMODE: 24 bytes whose first word is not the length; the SDK takes
        # any nonzero word with the same structure and refuses 0.
        number = by_name['NET_DVR_GET_ALARMSOUNDMODE']; spec = bulk.GETS[number]
        self.assertEqual((spec['wire_size'], spec['header'], spec.get('header_rule')), (24, 'u32', 'nonzero'))
        proper = bulk.synthetic_body(number, 1, 24, 'u32')
        for word in (1, 0x5a5a5a5a, 0xffffffff, 0x80000000):
            self.assertEqual(bulk.sdk_view(number, struct.pack('!I', word) + proper[4:]), bulk.sdk_view(number, proper))
        with self.assertRaises(bulk.BulkConfigError):
            bulk.sdk_view(number, bytes(4) + proper[4:])
        # 4. Status 14 with an empty body: the SDK returns error 11 (camera and bench).
        self.assertEqual(bulk.STATUS_ERRORS[14], 11)
        for name in ('NET_DVR_GET_CLOUD_URL_CAP', 'NET_DVR_GET_CLOUD_CFG_CAP'):
            spec = bulk.STDS[stds[name]]
            with self.subTest(name=name), support.no_vendor_sdk(), support.FakeCamera(status={spec['wire']: 14}):
                device = native.Session(support.ROW).login()
                try:
                    with self.assertRaises(bulk.BulkConfigError) as caught:
                        bulk.read_xml(device, stds[name], 1, _allow_secret_bytes=True)
                finally:
                    device.close()
                self.assertEqual((caught.exception.sdk_error, caught.exception.outcome), (11, 'acknowledged'))
        number, spec = plain(bulk.GETS, 'dvr')
        with support.no_vendor_sdk(), support.FakeCamera(status={spec['wire']: 14}):
            device = native.Session(support.ROW).login()
            try:
                with self.assertRaises(bulk.BulkConfigError) as caught:
                    bulk.read(device, number)
            finally:
                device.close()
        self.assertEqual(caught.exception.sdk_error, 11)

    def test_header_rules_follow_the_bench(self):
        # Every measured size-word rule replays its bench checks: same structure for the
        # words the SDK accepted with the same structure, refusal for the refused ones.
        checked = 0
        for row in ROWS.values():
            rule = row.get('header_rule')
            if row.get('result') != 'verified' or rule not in ('nonzero', 'lead_nonzero') or row['sdk'] not in bulk.GETS:
                continue
            number = row['sdk']; spec = bulk.GETS[number]; proper = get_body(row, 'seed1')
            if rule == 'lead_nonzero' and not any(proper[:4]):
                continue
            reference = bulk.sdk_view(number, proper)
            for head, accepted, same in row['header_checks']:
                head = bytes.fromhex(head)
                body = head + proper[len(head):]
                with self.subTest(command=row['name'], head=head.hex()):
                    if accepted and same:
                        self.assertEqual(bulk.sdk_view(number, body), reference)
                    elif not accepted:
                        with self.assertRaises(bulk.BulkConfigError):
                            bulk.sdk_view(number, body)
            checked += 1
        self.assertGreater(checked, 10)

    def test_std_xml_write_refusals_give_the_sdk_errors(self):
        # status2_error / status13_error: SetSTDConfig's error on the bench for an empty
        # reply with status 2 / 13. The native writer must raise the same SDK error.
        rows = {row['sdk']: row for row in ROWS.values() if row.get('result') == 'verified_xml_mode' and row['direction'] == 'SET'}
        for number, spec in bulk.STDS.items():
            if spec['direction'] == 'SET':
                mode = rows[number]['xml_mode']
                self.assertEqual((spec.get('status2_error'), spec.get('status13_error')), (mode['status2_error'], mode['status13_error']))
        sets = [(n, s) for n, s in sorted(bulk.STDS.items()) if s['direction'] == 'SET' and not bulk.secret_bearing(s['name'])]
        if not sets:
            raise unittest.SkipTest('no plain STD SET')
        number, spec = sets[0]
        for status, key in ((2, 'status2_error'), (13, 'status13_error')):
            with self.subTest(status=status), support.no_vendor_sdk(), support.FakeCamera(status={spec['wire']: status}) as camera:
                device = native.Session(support.ROW).login()
                try:
                    with self.assertRaises(bulk.BulkConfigError) as caught:
                        bulk.write_xml(device, number, 1, XML, _allow_write=True)
                finally:
                    device.close()
                self.assertNotIsInstance(caught.exception, bulk.CommandUncertain)
                self.assertEqual((caught.exception.sdk_error, caught.exception.outcome), (rows[number]['xml_mode'][key], 'acknowledged'))
                self.assertEqual(sum(1 for entry in camera.log if entry[0] == spec['wire']), 1)
        with support.no_vendor_sdk(), support.FakeCamera(status={spec['wire']: 0}):
            device = native.Session(support.ROW).login()
            try:
                with self.assertRaises(bulk.CommandUncertain):  # status 0 was not measured
                    bulk.write_xml(device, number, 1, XML, _allow_write=True)
            finally:
                device.close()

    def test_std_xml_descriptor_fails_closed(self):
        from contextlib import contextmanager
        number = next((n for n, s in sorted(bulk.STDS.items()) if s['direction'] == 'GET'), None)
        if number is None:
            raise unittest.SkipTest('no STD GET')

        class Device(Stub):
            def __init__(self, reply):
                self.reply = reply

            @contextmanager
            def wire(self):
                reply = self.reply

                class Wire:
                    def send(self, packet):
                        pass

                    def frame(self):
                        return reply
                yield Wire()
        for body in (XML, bytes(12) + XML, struct.pack('<3I', 12 + len(XML), 0, 0) + XML, b''):
            with self.subTest(body=body[:12]), self.assertRaises(bulk.BulkConfigError):
                bulk.read_xml(Device((0, 1, 0, body)), number, 1, _allow_secret_bytes=True)


class Coverage(unittest.TestCase):
    def test_coverage_statuses_follow_the_fixture(self):
        entries = json.loads(COVERAGE.read_text(encoding='utf-8'))
        allowed = {'implemented_loopback', 'sdk_compared', 'client_side_python_equivalent', 'not_applicable_available_devices', 'not_done'}
        for entry in entries:
            with self.subTest(name=entry['name']):
                self.assertIn(entry['status'], allowed); self.assertEqual(entry['kind'], 'command')
                row = ROWS.get(entry['name'])
                verified = row is not None and row['result'] in ('verified', 'verified_xml_mode', 'verified_count_words')
                if entry['name'] in COMPARED_ELSEWHERE:  # compared by another capture section (its own test checks it)
                    verified = COMPARED_ELSEWHERE[entry['name']] in REST_SECTIONS
                if entry['name'] in COMPARED_BY_MAINTENANCE:
                    other = MAINTENANCE_COVERAGE.get(entry['name'], {})
                    verified = other.get('status') == 'sdk_compared' and other.get('module') == entry['module'] == COMPARED_BY_MAINTENANCE[entry['name']]
                self.assertEqual(entry['status'] == 'sdk_compared', verified)
                if entry['status'] == 'not_done':
                    self.assertTrue(entry.get('blocker'))

    def test_module_is_not_used_by_production(self):
        for name in ('camera_control.py', 'camera_routes.py', 'video_server.py', 'camera_native.py', 'camera_native_settings.py'):
            path = runtime_source(name)
            with self.subTest(file=name):
                self.assertNotIn('camera_native_bulk_config', path.read_text(encoding='utf-8'))


if __name__ == '__main__':
    unittest.main()
