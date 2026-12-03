# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Native maintenance/config/runtime functions against the SDK bench fixture (no DLL, no network).

test_fn_maintenance_sdk_fixtures.json was captured by tools/fn_maintenance_sdk_capture.py from
the original HCNetSDK talking to a loopback fake device with synthetic data only. Here the
native serializers/decoders are compared with it; transports are in-memory fakes.
"""
import argparse
from contextlib import contextmanager
import hashlib
import json
from pathlib import Path
import random
import struct
import sys
import tempfile
import unittest
from unittest import mock

from localcamhub_app.cameras.hikvision import camera_native_fn_device as device_fn
from localcamhub_app.cameras.hikvision import camera_native_fn_files as files
from localcamhub_app.cameras.hikvision import camera_native_fn_logs as logs
from localcamhub_app.cameras.hikvision import camera_native_fn_runtime as runtime_fn
from localcamhub_app.cameras.hikvision import camera_native_fn_std as std
from localcamhub_app.cameras.hikvision.camera_native_fn_common import OptInRequired
from localcamhub_app.cameras.hikvision import camera_native_runtime

FIXTURE = Path(__file__).resolve().parent / 'fixtures' / 'test_fn_maintenance_sdk_fixtures.json'
CASES = json.loads(FIXTURE.read_text(encoding='utf-8'))['cases']
ACK = struct.pack('!4I', 16, 1, 1, 0)


def sha(data):
    return hashlib.sha256(bytes(data)).hexdigest()


def same(blob, data):
    """Fixture blob (hex or {'len','sha256'}) equals ``data``."""
    data = bytes(data)
    if isinstance(blob, dict):
        return blob['len'] == len(data) and blob['sha256'] == sha(data)
    return blob == data.hex()


def frame(status, body=b'', returned=0, word=1):
    return struct.pack('!4I', 16 + len(body), word, status, returned) + body


def block(kind, payload=b''):
    return struct.pack('!2I', 8 + len(payload), kind) + payload


class ScriptedWire:
    def __init__(self, replies):
        self.data = bytearray(b''.join(replies)); self.sent = []

    def send(self, data):
        self.sent.append(bytes(data))

    def read(self, count):
        if len(self.data) < count:
            raise AssertionError('Lettura oltre la risposta preparata.')
        out = bytes(self.data[:count]); del self.data[:count]
        return out

    def block(self):
        size, kind = struct.unpack('!2I', self.read(8))
        return kind, self.read(size - 8)


class FakeDevice:
    """Session-like object: fixed synthetic session, scripted replies per connection."""
    def __init__(self, *connections):
        self.connections = [list(item) for item in connections]; self.wires = []

    def command(self, number, tail=b''):
        body = bytes([1, 0, 0, 127]) + b'\1\2\3\4' + bytes(8) + bytes(tail)
        return struct.pack('!4I', 16 + len(body), 0x63000000, 0, number) + body

    @contextmanager
    def wire(self, idle=None):
        if not self.connections:
            raise AssertionError('Connessione non prevista.')
        wire = ScriptedWire(self.connections.pop(0)); wire.idle = idle; self.wires.append(wire)
        yield wire


def fields(packet):
    size, family, _auth, command = struct.unpack_from('!4I', packet)
    return {'command': command, 'family': family, 'size': size, 'channel_be16': struct.unpack_from('!H', packet, 30)[0], 'tail': packet[32:]}


class NoIO:
    def __getattr__(self, name):
        raise AssertionError('I/O before the opt-in check')


class LogSearch(unittest.TestCase):
    def test_requests_and_local_refusals_equal_the_sdk(self):
        rows = CASES['log_requests']['rows']
        self.assertGreater(len(rows), 150)
        for row in rows:
            with self.subTest(row=row):
                try:
                    if row['api'] == 'v50':
                        kwargs = logs.find_log_cond(bytes.fromhex(row['cond']))
                        command = logs.search_command('v50', kwargs.pop('only_smart'))
                        tail = logs.search_tail(**kwargs)
                    else:
                        start = tuple(row['start']) if row['start'] else None
                        stop = tuple(row['stop']) if row['stop'] else None
                        command = logs.search_command(row['api'], row['only_smart'])
                        tail = logs.search_tail(row['mode'], row['major'], row['minor'], start, stop)
                    got = ('sent', command, tail.hex())
                except logs.LocalRefusal as error:
                    got = ('refused', error.sdk_error)
                if row['handle_ok']:
                    self.assertEqual(len(row['requests']), 1)
                    request = row['requests'][0]
                    self.assertEqual(request['family'], 0x63000000)
                    self.assertEqual(request['channel_be16'], 0)
                    expected = ('sent', request['command'], request['tail'])
                else:
                    self.assertEqual(row['requests'], [])
                    expected = ('refused', row['error'])
                self.assertEqual(got, expected)

    def test_entry_views_equal_the_sdk_outputs(self):
        replies = CASES['log_replies']
        for api, size in (('v30', 12072), ('v50', 12188), ('old', 100)):
            case = replies[api]
            search = logs.LogSearch.from_blocks(api, [(kind, bytes.fromhex(payload)) for kind, payload in case['blocks']])
            outputs = []
            while True:
                code, out = search.next()
                if code != logs.SUCCESS:
                    break
                outputs.append(out)
            self.assertEqual([logs.SUCCESS] * len(outputs) + [code], case['codes'])
            self.assertEqual(search.next()[0], case['after_end'])
            for native, sdk in zip(outputs, case['outputs'], strict=True):
                self.assertTrue(same(sdk, native + b'\xee' * 64), api)
            for entry in case['entries']:
                logs.decode_entry(api, bytes.fromhex(entry))

    def test_end_codes_equal_the_sdk(self):
        flows = CASES['log_replies']['flows']
        entry = bytes.fromhex(flows['entry'])
        word = lambda value, count=1: struct.pack('!I', value) + entry * count  # noqa: E731
        scripts = {
            'w0_one': [(25, b''), (27, word(0)), (26, b'')], 'w1_none': [(25, b''), (27, word(1, 0)), (26, b'')],
            'w1_w0': [(25, b''), (27, word(1)), (27, word(0)), (26, b'')], 'w0_w1': [(25, b''), (27, word(0)), (27, word(1)), (26, b'')],
            'w0_w0': [(25, b''), (27, word(0)), (27, word(0)), (26, b'')], 'w5_two': [(25, b''), (27, word(5, 2)), (26, b'')],
            'no_begin': [(27, word(1)), (26, b'')], 'only_end': [(26, b'')], 'begin_end': [(25, b''), (26, b'')],
            'empty_data': [(25, b''), (27, b''), (26, b'')], 'trailing_part': [(25, b''), (27, word(1) + entry[:100]), (26, b'')],
        }
        for name, blocks in scripts.items():
            with self.subTest(name=name):
                search = logs.LogSearch.from_blocks('v30', blocks)
                codes = []
                while True:
                    code, _ = search.next(); codes.append(code)
                    if code != logs.SUCCESS:
                        break
                self.assertEqual(codes, flows['cases'][name]['codes'])
                if name != 'trailing_part':  # the SDK answers 1002 forever after this one
                    self.assertEqual(search.next()[0], flows['cases'][name]['after_end'])
        for status in (13, 0, 2):
            with self.assertRaises(logs.LogError) as raised:
                logs.check_ack((1, status, 0, b''))
            self.assertEqual(raised.exception.sdk_error, flows['cases']['status%d' % status]['find_error'])

    def test_slow_device_wait_follows_the_sdk(self):
        # Physical check 2026-11-28: the native search timed out (8 s idle) on a C90 under load.
        # Bench: the SDK waited 5..30 s after the ACK and between blocks and still returned every
        # entry; an empty search ends with 1001 and no entry on both sides, without a new request.
        rows = {row['case']: row for row in CASES['log_timing']['rows']}
        for label, row in rows.items():
            with self.subTest(case=label):
                self.assertEqual(row['requests'], [logs.SEARCH_V30] + ([0x10200] if row['requests'][1:] == [0x10200] else []))
                if label in ('empty', 'begin_end'):
                    self.assertEqual((row['entries'], row['final']), (0, logs.NOT_FOUND))
                    continue
                self.assertEqual((row['entries'], row['final']), (2, logs.NO_MORE))
                if label.startswith(('after_ack_', 'between_blocks_')):
                    self.assertLessEqual(int(label.rsplit('_', 1)[1]), logs.LOG_SEARCH_IDLE)
        device = FakeDevice([ACK, block(26)])
        search = logs.search(device, 'v30', 0)
        self.assertEqual(device.wires[0].idle, logs.LOG_SEARCH_IDLE)
        self.assertEqual((search.next()[0], len(search.entries)), (logs.NOT_FOUND, 0))
        self.assertEqual(len(device.wires), 1)  # no second request

    def test_search_over_one_connection(self):
        entry = bytes.fromhex(CASES['log_replies']['flows']['entry'])
        device = FakeDevice([ACK, block(25), block(27, struct.pack('!I', 1) + entry), block(26)])
        search = logs.search(device, 'v30', 2, start=(2026, 5, 4, 10, 0, 0), stop=(2026, 5, 4, 11, 0, 0))
        self.assertEqual(search.next()[0], logs.SUCCESS); self.assertEqual(search.next()[0], logs.NO_MORE)
        sent = fields(device.wires[0].sent[0])
        self.assertEqual(sent['command'], logs.SEARCH_V30); self.assertEqual(len(sent['tail']), logs.TAIL_BYTES)

    def test_unmeasured_shapes_fail_closed(self):
        with self.assertRaises(logs.UnmeasuredReply):
            logs.LogSearch.from_blocks('v30', [(28, b'x')])
        with self.assertRaises(logs.UnmeasuredReply):
            logs.LogSearch.from_blocks('v30', [(27, b'\0\0\0\1' + bytes(100)), (26, b'')])
        with self.assertRaises(logs.UnmeasuredReply):
            logs.LogSearch.from_blocks('v30', [(25, b''), (27, b'\0\0\0\1')])
        with self.assertRaises(logs.UnmeasuredReply):
            logs.check_ack((1, 1, 0, b'body'))


class ConfigFile(unittest.TestCase):
    def test_reads_equal_the_sdk(self):
        for row in CASES['config_file']['gets']:
            with self.subTest(row=row):
                data = random.Random(row['seed']).randbytes(row['reply_len'])
                try:
                    out = files.config_from_reply((1, 1, 0, data), row['capacity'])
                    self.assertTrue(row['ok']); self.assertEqual(sha(out), row['output_prefix_sha256'])
                    if row['api'] == 'v30':
                        self.assertEqual(len(out), row['returned'])
                except files.FileTransferError as error:
                    self.assertFalse(row['ok']); self.assertEqual(error.sdk_error, row['error'])
                self.assertEqual([(r['command'], r['tail']) for r in row['requests'][-1:]], [(files.CONFIG_GET, '')])
        statuses = {row['case']: row for row in CASES['config_file']['statuses']}
        for name, status in (('status0', 0), ('status2', 2), ('status3', 3), ('status13', 13)):
            with self.assertRaises(files.FileTransferError) as raised:
                files.config_from_reply((1, status, 0, b''))
            self.assertEqual(raised.exception.sdk_error, statuses[name]['error'])
        self.assertEqual(files.config_from_reply((1, 1, 7, b'xyz')), b'xyz')
        self.assertEqual(statuses['returned7']['returned'], 3)

    def test_writes_equal_the_sdk_stream(self):
        device = FakeDevice()
        for row in CASES['config_file']['sets']:
            if 'seed' not in row:
                continue
            with self.subTest(row=row['seed']):
                data = random.Random(row['seed']).randbytes(row['length'])
                if not row['ok']:
                    with self.assertRaises(files.FileTransferError) as raised:
                        files.config_set_packets(device, data)
                    self.assertEqual(raised.exception.sdk_error, row['error']); continue
                stream = files.config_set_packets(device, data)
                request = fields(stream[:36])
                self.assertEqual((request['command'], request['tail'].hex()), (row['requests'][-1]['command'], row['requests'][-1]['tail']))
                early = [item for item in row['raw'] if item['command'] == 'before_reply'][0]['stream']
                self.assertTrue(same(early, stream[36:]))

    def test_set_is_guarded_and_single_attempt(self):
        with self.assertRaises(OptInRequired):
            files.set_config_file(NoIO(), b'abc')
        device = FakeDevice([ACK])
        self.assertTrue(files.set_config_file(device, b'abcd', _allow_destructive=True)['acknowledged'])
        device = FakeDevice([frame(13)])
        with self.assertRaises(files.FileTransferError) as raised:
            files.set_config_file(device, b'abcd', _allow_destructive=True)
        self.assertEqual(raised.exception.sdk_error, 23)


class DeviceFunctions(unittest.TestCase):
    def test_generated_views_equal_the_sdk(self):
        for name in ('work_state', 'upnp_nat', 'rtsp', 'device_status_1618'):
            view = CASES['device_views'][name]['view']
            for check in view['checks']:
                base = b'\xee' * view['out_size']
                self.assertTrue(same(check['output'], device_fn.view(name, bytes.fromhex(check['body']), base)), name)

    def test_view_requests(self):
        for name, command in (('work_state', device_fn.WORK_STATE_GET), ('upnp_nat', device_fn.UPNP_NAT_GET), ('rtsp', device_fn.RTSP_GET),
                              ('device_status_1618', device_fn.DEVICE_STATUS_GET)):
            request = CASES['device_views'][name]['requests'][0]
            self.assertEqual((request['command'], request['tail'], request['family']), (command, '', 0x63000000))

    def test_rtsp_set_equal_the_sdk(self):
        cases = CASES['device_controls']['set_rtsp']
        for row in cases['scan']:
            abi = struct.pack('<IH', row['dwSize'], 554) + bytes(range(1, 55))
            try:
                tail = device_fn.rtsp_set_tail(abi, row['length'])
                self.assertTrue(row['ok']); self.assertEqual(tail.hex(), row['requests'][0]['tail'])
            except device_fn.DeviceFunctionError as error:
                self.assertFalse(row['ok']); self.assertEqual(error.sdk_error, row['error'])
        for row in cases['patterns']:
            self.assertEqual(device_fn.rtsp_set_tail(bytes.fromhex(row['abi'])).hex(), row['requests'][0]['tail'])
            self.assertEqual(row['requests'][0]['command'], device_fn.RTSP_SET)

    def test_video_effect_tables_equal_the_sdk(self):
        table = CASES['device_views']['video_effect_get']['table']
        for byte, values in table.items():
            body = bytes((int(byte) + i) & 255 for i in range(4))
            self.assertEqual(list(device_fn.video_effect_from_reply(body)), values)
        for value, (ok, tail) in CASES['device_views']['video_effect_set']['values'].items():
            self.assertTrue(ok)
            self.assertEqual(device_fn.video_effect_set_tail(3, int(value), 0, 0, 0).hex(), tail)
        for args, ok, requests in CASES['device_views']['video_effect_set']['positions']:
            self.assertEqual(device_fn.video_effect_set_tail(1, *args).hex(), requests[0]['tail'])
        self.assertEqual(device_fn.video_effect_get_tail(2).hex(), CASES['device_views']['video_effect_get']['requests'][0]['tail'])

    def test_custom_config_equal_the_sdk(self):
        source = bytes(range(256)) * 8
        for row in CASES['device_controls']['custom_config']:
            if 'command' not in row:
                with self.assertRaises(device_fn.DeviceFunctionError) as raised:
                    device_fn.custom_config_output((1, 1, 0, b'OUTPUT-BYTES'), 4)
                self.assertEqual(raised.exception.sdk_error, row['error']); continue
            self.assertEqual(device_fn.custom_config_tail(row['command'], source[:row['length']]).hex(), row['requests'][0]['tail'])
            reply = bytes.fromhex(row['reply'])
            _size, _word, status, returned = struct.unpack_from('!4I', reply)
            try:
                out = device_fn.custom_config_output((1, status, returned, reply[16:]), 4096)
                self.assertTrue(row['ok']); self.assertEqual((out + b'\xee' * 16)[:16].hex(), row['output'])
            except device_fn.DeviceFunctionError as error:
                self.assertFalse(row['ok']); self.assertEqual(error.sdk_error, row['error'])

    def test_manual_record_equal_the_sdk(self):
        for row in CASES['device_controls']['manual_record']:
            with self.subTest(row={k: v for k, v in row.items() if k != 'requests'}):
                if 'case' in row:
                    continue
                if 'perturb' in row:
                    para = bytearray(struct.pack('<I', 72) + bytes(32) + struct.pack('<I', 1) + bytes(32) + struct.pack('<I', 0) + bytes(32))
                    para[row['perturb']] ^= 0x5A; abi = bytes(para)
                elif 'dwSize' in row:
                    abi = struct.pack('<I', row['dwSize']) + bytes(32) + struct.pack('<I', 1) + bytes(32) + bytes(36)
                else:
                    stream = struct.pack('<I', 72) + bytes.fromhex(row['stream_id']).ljust(32, b'\0') + struct.pack('<I', row['channel']) + bytes(32)
                    abi = stream + struct.pack('<I', row.get('record_type', 0)) + bytes(32) if row['api'] == 'start' else stream
                tail = device_fn.manual_record_start_tail(abi) if row['api'] == 'start' else device_fn.stream_info_wire(abi)
                request = row['requests'][0]
                self.assertEqual(request['command'], device_fn.MANUAL_RECORD_START if row['api'] == 'start' else device_fn.MANUAL_RECORD_STOP)
                self.assertEqual(tail.hex(), request['tail'])

    def test_email_progress_equal_the_sdk(self):
        rows = {row['case']: row for row in CASES['tests_and_polling']['email']}
        scripts = {'ack': b'', 'b1': block(1), 'b2': block(2), 'b5_payload': block(5, b'wxyz'), 'b1_b3': block(1) + block(3), 'b0': block(0),
                   'partial': struct.pack('!I', 7), 'frame': frame(1, struct.pack('!I', 2)), 'reply_body': b''}
        for name, data in scripts.items():
            progress = device_fn.EmailProgress(); progress.feed(data)
            self.assertEqual(progress.state, rows[name]['states'][-1][1], name)
        self.assertEqual(device_fn.EmailProgress().close(), rows['close']['states'][-1][1])
        for name, status in (('status13', 13), ('status0', 0)):
            with self.assertRaises(device_fn.DeviceFunctionError) as raised:
                device_fn.check_start_ack((1, status, 0, b''))
            self.assertEqual(raised.exception.sdk_error, rows[name]['error'])
        self.assertEqual(rows['ack']['requests'][0]['command'], device_fn.EMAIL_TEST)

    def test_flow_test_equal_the_sdk(self):
        pattern = bytes(range(1, 65))
        rows = {row['case']: row for row in CASES['tests_and_polling']['flow']}
        blocks = {'block27_28': [(27, pattern[:20])], 'block27_64': [(27, pattern[:56])], 'kind1': [(1, pattern[:20])],
                  'two': [(27, pattern[:20]), (9, pattern[20:40])], 'short16': [(27, pattern[:8])], 'header_only': [(27, b'')]}
        for name, items in blocks.items():
            self.assertEqual([device_fn.flow_info(kind, payload).hex() for kind, payload in items], rows[name]['callbacks'], name)
        for name in ('ack', 'size0', 'size99', 'perturb', 'negative_card', 'null_callback'):
            param = bytes.fromhex(rows[name].get('param', '14000000' + '01000000' + ('f4010000' if name != 'null_callback' else '01000000')))
            card, interval = struct.unpack_from('<iI', param, 4)
            self.assertEqual(device_fn.flow_test_tail(card, interval).hex(), rows[name]['requests'][0]['tail'], name)

    def test_dev_state_poll_request(self):
        row = CASES['tests_and_polling']['dev_state'][0]
        self.assertEqual(row['requests'][0]['command'], device_fn.DEV_STATE_POLL)
        self.assertEqual(struct.unpack_from('<I', bytes.fromhex(row['first_callback'][1]))[0], device_fn.WORKSTATE_V40_SIZE)
        self.assertEqual(fields(device_fn.dev_state_poll_request(FakeDevice()))['tail'], b'')

    def test_sadp_list_sizes(self):
        for row in CASES['sadp_and_activate']['sadp_list']['rows']:
            body = struct.pack('!I', row['count_word']) + bytes(row['extra']) if 'count_word' in row else bytes(row['body_len'])
            try:
                device_fn.sadp_entries(body); ok = True
            except device_fn.UnmeasuredReply:
                ok = False
            self.assertEqual(ok, row['ok'])

    def test_activation_packets_equal_the_sdk(self):
        activate = CASES['sadp_and_activate']['activate']
        key = activate['challenge'].encode()
        for row in activate['rows']:
            if row['case'] not in ('ack', 'challenge', 'challenge_long'):
                continue
            first, second = row['requests']
            self.assertEqual((first['auth_word'], first['header16_24']), (device_fn.ACTIVATE_AUTH_WORD, '0100007f00000000'))
            block_key = bytes(16) if row['case'] == 'ack' else key
            password = row['password'].encode()[:16]
            self.assertEqual(device_fn.activation_password_block(block_key, password).hex(), second['tail'])
            packet = device_fn.activation_packet('127.0.0.1', bytes.fromhex(second['tail']))
            self.assertEqual(fields(packet)['command'], second['command']); self.assertEqual(len(packet), second['size'])
            self.assertEqual(packet[16:24].hex(), second['header16_24'])
        with self.assertRaises(OptInRequired):
            device_fn.activate(NoIO(), '127.0.0.1', b'x')

    def test_writes_are_guarded_before_io(self):
        with self.assertRaises(OptInRequired):
            device_fn.set_rtsp_config(NoIO(), b'')
        with self.assertRaises(OptInRequired):
            device_fn.set_video_effect(NoIO(), 1, 1, 1, 1, 1)
        with self.assertRaises(OptInRequired):
            device_fn.custom_config(NoIO(), 1)
        with self.assertRaises(OptInRequired):
            device_fn.manual_record(NoIO(), b'')

    def test_single_attempt_senders(self):
        device = FakeDevice([frame(1, bytes([0, 25, 128, 255]))])
        self.assertEqual(device_fn.video_effect(device, 1), (1, 2, 6, 10))
        device = FakeDevice([frame(13)])
        with self.assertRaises(device_fn.DeviceFunctionError) as raised:
            device_fn.set_video_effect(device, 1, 5, 5, 5, 5, _allow_write=True)
        self.assertEqual(raised.exception.sdk_error, 23)
        self.assertEqual(len(device.wires), 1)


class Std(unittest.TestCase):
    def test_scan_requests_equal_the_sdk(self):
        table = CASES['std_scan']['table']
        compared = 0
        for command, hits in table.items():
            if 'crash' in hits:
                continue
            for api, hit in hits.items():
                for request in hit.get('requests', []):
                    if int(command) not in std.STD or api not in std.STD[int(command)][5]:
                        continue
                    xml = b'<?xml version="1.0" encoding="UTF-8"?><Synthetic version="2.0"><value>1</value></Synthetic>'
                    word, family, header, tail = std.request(api, int(command), 1, xml if api in ('set', 'control') else b'')
                    self.assertEqual((word, family, header), (request['command'], request['family'], request['channel_be16']), (command, api))
                    self.assertTrue(same(request['tail'], tail), (command, api))
                    compared += 1
        self.assertGreater(compared, 1800)

    def test_channels_equal_the_sdk(self):
        for command, lines in CASES['std_channels']['table'].items():
            if int(command) not in std.STD:
                continue
            api = 'get' if 'get' in std.STD[int(command)][5] else 'control'
            for channel, requests in lines.items():
                xml = b'<?xml version="1.0" encoding="UTF-8"?><Synthetic version="2.0"><value>1</value></Synthetic>' if api == 'control' else b''
                word, family, header, tail = std.request(api, int(command), int(channel), xml)
                self.assertEqual((word, family, header), (requests[0]['command'], requests[0]['family'], requests[0]['channel_be16']))
                self.assertTrue(same(requests[0]['tail'], tail), (command, channel))

    def test_xml_output_and_errors(self):
        xml = b'<a/>'
        reply = frame(1, struct.pack('<3I', 12 + len(xml), 0, 1) + xml)
        self.assertEqual(std.xml_output(reply, 100), xml + b'\0')
        with self.assertRaises(std.StdError) as raised:
            std.xml_output(reply, 4)
        self.assertEqual(raised.exception.sdk_error, 43)
        with self.assertRaises(std.StdError) as raised:
            std.xml_output(frame(13), 100)
        self.assertEqual(raised.exception.sdk_error, 23)
        with self.assertRaises(std.NotMeasured):
            std.request('get', 3728, 1, data_type=0)
        with self.assertRaises(OptInRequired):
            std.set(NoIO(), 3729, b'<x/>')


def script_items(script):
    """Fixture script -> ('data', bytes) / ('close',) items (sleeps dropped)."""
    items = []
    for item in script:
        if item is None:
            items.append(('close',))
        elif isinstance(item, str):
            items.append(('data', bytes.fromhex(item)))
    return items


def split_blocks(data):
    out = []
    while data:
        size, kind = struct.unpack_from('!2I', data)
        out.append((kind, data[8:size])); data = data[size:]
    return out


class ClosingWire(ScriptedWire):
    """Scripted wire whose end behaves like a closed connection (camera_native.NativeError)."""
    def read(self, count):
        from localcamhub_app.cameras.hikvision import camera_native as native
        if len(self.data) < count:
            raise native.NativeError('closed')
        return super().read(count)


class ClosingDevice(FakeDevice):
    @contextmanager
    def wire(self, idle=None):
        wire = ClosingWire(self.connections.pop(0)); wire.idle = idle; self.wires.append(wire)
        yield wire


class FormatFlow(unittest.TestCase):
    def test_format_v50_requests_equal_the_sdk(self):
        compared = 0
        for row in CASES['format_v50']['rows']:
            if row['case'] == 'null':
                with self.assertRaises(device_fn.DeviceFunctionError) as raised:
                    device_fn.format_hdd_disk(None)
                self.assertEqual(raised.exception.sdk_error, row['error'])
                continue
            disk = device_fn.format_hdd_disk(bytes.fromhex(row['structure']))
            packet = fields(device_fn.format_request(FakeDevice(), disk))
            request = row['requests'][0]
            self.assertEqual((packet['command'], packet['family'], packet['channel_be16'], packet['tail'].hex()),
                             (request['command'], request['family'], request['channel_be16'], request['tail']), row['case'])
            compared += 1
        self.assertGreater(compared, 70)

    def test_progress_equals_the_sdk(self):
        for row in CASES['format_flow']['rows']:
            if 'script' not in row:
                continue
            with self.subTest(case=row['case']):
                items = script_items(row['script'])
                start = items[0][1]
                if start != ACK:
                    status = struct.unpack_from('!I', start, 8)[0]
                    device = ClosingDevice([start])
                    with self.assertRaises(device_fn.DeviceFunctionError) as raised:
                        device_fn.format_disk(device, 0, _allow_destructive=True)
                    self.assertEqual((status, raised.exception.sdk_error), (13, row['error']))
                    continue
                progress = device_fn.FormatProgress()
                self.assertEqual(list(progress.values()), row['progress'][0][1:])
                for item in items[1:]:
                    if item[0] == 'close':
                        progress.closed()
                    else:
                        for kind, payload in split_blocks(item[1]):
                            progress.block(kind, payload)
                self.assertEqual(list(progress.values()), row['progress'][-1][1:])
                # the sender over a scripted connection ends with the same values
                stream = b''.join(item[1] for item in items if item[0] == 'data')
                result = device_fn.format_disk(ClosingDevice([stream]), 0, _allow_destructive=True)
                if any(item[0] == 'close' for item in items) or progress.finished:
                    self.assertEqual(list(result['values']), row['progress'][-1][1:])

    def test_guarded_before_io(self):
        with self.assertRaises(OptInRequired):
            device_fn.format_disk(NoIO(), 0)
        with self.assertRaises(OptInRequired):
            device_fn.format_disk_v50(NoIO(), None)


class DownloadFlow(unittest.TestCase):
    @staticmethod
    def replay(items):
        """Native download over the scripted stream: (result or error, bytes written)."""
        class Sink(bytearray):
            def write(self, data):
                self.extend(data)
        sink, seen = Sink(), [(files.DOWNLOAD_RUNNING, 0)]
        stream = b''.join(item[1] for item in items if item[0] == 'data')
        try:
            result = files.download(ClosingDevice([stream]), 1, sink, on_progress=seen.append)
        except files.FileTransferError as error:
            return error, bytes(sink)
        if result['outcome'] == 'closed' and not any(item[0] == 'close' for item in items):
            # the bench kept the connection open: the SDK was still waiting (last value seen)
            result = dict(result, state=seen[-1][0], progress=seen[-1][1])
        return result, bytes(sink)

    def test_states_and_file_equal_the_sdk(self):
        data = CASES['download_flow']
        stricter = set()
        for row in data['rows']:
            if 'script' not in row:
                continue
            with self.subTest(case=row['case']):
                result, written = self.replay(script_items(row['script']))
                if not row['handle_ok']:
                    self.assertIsInstance(result, files.FileTransferError)
                    self.assertEqual(result.sdk_error, row['error'])
                    continue
                if isinstance(result, files.UnmeasuredReply):
                    stricter.add(row['case'])  # empty start reply: the SDK crashes on data after it
                    continue
                self.assertEqual([result['state'], result['progress']], row['states'][-1])
                self.assertEqual({'len': len(written), 'sha256': sha(written)}, row['file'])
        self.assertEqual(stricter, {'ack_then_kind19'})

    def test_download_control_contract_equals_the_sdk(self):
        rows = CASES['handle_probes']['control']
        for row in rows:
            if row.get('bad_handle'):
                self.assertEqual((row['ok'], row['error']), (False, files.SDK_ORDER_ERROR))
                continue
            self.assertEqual(row['requests'], [])
            value = struct.pack('<I', row['value'])[:row['length']]
            if row['ok']:
                self.assertTrue(files.download_control(row['kind'], value))
            else:
                with self.assertRaises(files.FileTransferError) as raised:
                    files.download_control(row['kind'], value)
                self.assertEqual(raised.exception.sdk_error, row['error'])

    def test_every_type_follows_the_same_flow(self):
        data = CASES.get('download_type_flows')
        if not data:
            self.skipTest('download_type_flows not captured')
        payload = bytes((index * 13 + 7) & 255 for index in range(3000))
        self.assertEqual(sha(payload), data['data_sha256'])
        for row in data['rows']:
            with self.subTest(type=row['type'], end=row['end']):
                self.assertTrue(row['handle_ok'])
                packet = fields(files.download_request(FakeDevice(), row['type'], 7))
                self.assertEqual((packet['command'], packet['tail'].hex()), (row['requests'][0]['command'], row['requests'][0]['tail']))
                if row['type'] in files.DOWNLOAD_FLOW_UNMEASURED:
                    self.assertIsNone(row['file'])  # the SDK wrote nothing: another data form
                    with self.assertRaises(files.NotMeasured):
                        files.DownloadProgress(len(payload), row['type'])
                    continue
                progress = files.DownloadProgress(len(payload), row['type'])
                for start in range(0, len(payload), 1024):
                    progress.block(20, payload[start:start + 1024])
                progress.block(row['end'])
                self.assertEqual(list(progress.values()), row['states'][-1])
                self.assertEqual(row['file'], {'len': len(payload), 'sha256': sha(payload)})
        with self.assertRaises(files.UnmeasuredReply):
            files.DownloadProgress(10, 2).block(25)


def marker(size, seed=1):
    return bytes(((index * 7 + seed) & 0xFF) or 0x5A for index in range(size))


class DevState(unittest.TestCase):
    def test_workstate_map_equals_the_sdk(self):
        data = CASES['dev_state']
        for check in data['map']['checks']:
            self.assertTrue(same(check['output'], device_fn.work_state_v40(bytes.fromhex(check['body']))))
        for size, row in data['sizes'].items():
            with self.subTest(size=size):
                if int(size) > device_fn.WORKSTATE_BODY_MAX:
                    with self.assertRaises(device_fn.UnmeasuredReply):
                        device_fn.work_state_v40(marker(int(size)))
                else:
                    self.assertEqual(sha(device_fn.work_state_v40(marker(int(size)))), row['output'])
        self.assertEqual(data['status13'], [None])
        self.assertIsNone(device_fn.dev_state_from_reply((0, 13, 0, b'')))

    def test_poll_and_poller(self):
        device = FakeDevice([frame(1, b'\1\2\3\4')], [frame(13)])
        first = device_fn.poll_dev_state(device)
        self.assertEqual(len(first), device_fn.WORKSTATE_V40_BYTES)
        self.assertEqual(fields(device.wires[0].sent[0])['command'], device_fn.DEV_STATE_POLL)
        self.assertIsNone(device_fn.poll_dev_state(device))
        seen = []
        poller = device_fn.DevStatePoller([FakeDevice([frame(13)])], lambda d, s: seen.append(s), 0)
        poller.poll_once(); poller.start(); self.assertTrue(poller.stop())
        self.assertEqual(seen, [None])


class Sadp(unittest.TestCase):
    def test_list_map_equals_the_sdk(self):
        data = CASES['sadp_maps']
        base = b'\xee' * device_fn.SADP_LIST_BYTES
        for check in data['list']['checks']:
            out = device_fn.sadp_info_list(struct.pack('!I', 1) + bytes.fromhex(check['body']), base)
            self.assertTrue(same(check['output'], out[:12 + 956]))
        two = data['list_two']
        body = struct.pack('!I', 2) + b''.join(bytes.fromhex(item) for item in two['entries'])
        self.assertTrue(same(two['output'], device_fn.sadp_info_list(body, base)[:12 + 2 * 956]))
        with self.assertRaises(device_fn.UnmeasuredReply):
            device_fn.sadp_info_list(struct.pack('!I', 257) + bytes(257 * 256))

    def test_update_tail_equals_the_sdk(self):
        data = CASES['sadp_maps']
        for check in data['update']['checks']:
            self.assertTrue(same(check['output'], device_fn.sadp_update_tail(b'', bytes.fromhex(check['body']))))
        for row in data['update_password']:
            secret = bytes(65 + i % 26 for i in range(row['length']))
            tail = device_fn.sadp_update_tail(secret, bytes(1024))
            self.assertEqual(tail[:136].hex(), row['tail_head'])
            self.assertEqual(not any(tail[136:]), row['rest_zero'])
        combined = data['update_combined']
        self.assertEqual(device_fn.sadp_update_tail(bytes.fromhex(combined['first']), bytes.fromhex(combined['second'])).hex(), combined['tail'])
        request = data['update_request']
        packet = fields(FakeDevice().command(device_fn.SADP_UPDATE, device_fn.sadp_update_tail(b'', bytes(1024))))
        self.assertEqual((packet['command'], packet['size'], packet['family']), (request['command'], request['size'], request['family']))

    def test_update_is_guarded_and_single_attempt(self):
        with self.assertRaises(OptInRequired):
            device_fn.update_sadp_info(NoIO(), b'x', bytes(1024))
        device = FakeDevice([ACK])
        self.assertTrue(device_fn.update_sadp_info(device, b'pw', bytes(1024), _allow_destructive=True)['acknowledged'])
        with self.assertRaises(device_fn.UnmeasuredReply):
            device_fn.update_sadp_info(FakeDevice([frame(13)]), b'pw', bytes(1024), _allow_destructive=True)

    def test_list_read(self):
        device = FakeDevice([frame(1, struct.pack('!I', 1) + bytes(range(256)))])
        out = device_fn.sadp_info_list_read(device)
        self.assertEqual(struct.unpack_from('<IH', out), (device_fn.SADP_LIST_BYTES, 1))


class RemoteControl(unittest.TestCase):
    def test_requests_equal_the_sdk(self):
        from localcamhub_app.cameras.hikvision.camera_native_fn_layouts import REMOTE_CONTROL
        rows = {row['command']: row for row in CASES['remote_control_maps']['rows']}
        compared = 0
        for command, entry in REMOTE_CONTROL.items():
            row = rows[command]
            with self.subTest(command=command):
                if entry == 'local':
                    self.assertIsNone(device_fn.remote_control_packet(NoIO(), command))
                    self.assertIsNone(row.get('request'))
                    continue
                for check in row['map']['checks']:
                    packet = fields(device_fn.remote_control_packet(FakeDevice(), command, bytes.fromhex(check['body'])))
                    request = row['request']
                    self.assertEqual((packet['command'], packet['family'], packet['channel_be16'], packet['tail'].hex()),
                                     (request['command'], check['family'], check['channel_be16'], check['tail']))
                    compared += 1
                for label, (ok, error) in row['replies'].items():
                    if label == 'body':
                        continue  # a status-1 reply with a body is refused as unmeasured (stricter than the SDK)
                    reply = None if label == 'close' else (0, int(label[len('status'):]), 0, b'')
                    if ok:
                        self.assertTrue(device_fn.remote_control_result(command, reply)['acknowledged'])
                        continue
                    with self.assertRaises(device_fn.DeviceFunctionError) as raised:
                        device_fn.remote_control_result(command, reply)
                    self.assertEqual(raised.exception.sdk_error, error)
                self.assertTrue(device_fn.remote_control_result(command, (0, 1, 0, b''))['acknowledged'])
        self.assertGreater(compared, 60)
        scanned = set(rows)
        self.assertLessEqual(set(REMOTE_CONTROL), scanned)

    def test_unmeasured_commands_and_guard(self):
        with self.assertRaises(OptInRequired):
            device_fn.remote_control(NoIO(), 1750, b'')
        with self.assertRaises(device_fn.DeviceFunctionError) as raised:
            device_fn.remote_control_packet(FakeDevice(), 1)
        self.assertEqual(raised.exception.sdk_error, 17)
        from localcamhub_app.cameras.hikvision.camera_native_fn_layouts import REMOTE_CONTROL
        fixed = [c for c, e in REMOTE_CONTROL.items() if e != 'local' and e['dwsize']]
        for command in fixed:
            with self.assertRaises(device_fn.DeviceFunctionError) as raised:
                device_fn.remote_control_packet(FakeDevice(), command, bytes(REMOTE_CONTROL[command]['length']))
            self.assertEqual(raised.exception.sdk_error, 6)

    def test_sender_single_attempt(self):
        device = FakeDevice([ACK])
        self.assertTrue(device_fn.remote_control(device, 1750, struct.pack('<I', 1024), _allow_destructive=True)['acknowledged'])
        self.assertEqual(len(device.wires), 1)
        with self.assertRaises(device_fn.DeviceFunctionError) as raised:
            device_fn.remote_control(ClosingDevice([b'']), 1750, struct.pack('<I', 1024), _allow_destructive=True)
        self.assertEqual((raised.exception.outcome, raised.exception.sdk_error), ('uncertain', 9))


class AlarmSubscribe(unittest.TestCase):
    def test_requests_and_error_equal_the_sdk(self):
        compared = 0
        for row in CASES['alarm_subscribe']['rows']:
            request = row['armed_connection_request']
            if row['byte102'] & device_fn.ALARM_SUBSCRIBE_CAPABILITY[1] == 0:
                self.assertEqual((request, row['error']), (None, 23))
                continue
            if request is None:
                self.assertEqual((row['api'], row['error']), ('set_len70', 43))
                continue
            packet = fields(device_fn.alarm_subscribe_request(FakeDevice(), 'GET' if row['api'] == 'get' else 'PUT'))
            self.assertEqual((packet['command'], packet['family'], packet['channel_be16'], packet['tail'].hex()),
                             (request['command'], request['family'], request['channel_be16'], request['tail']))
            compared += 1
            if row['reply'] == 'payload_status_marker':
                # the payload sent carried the subscription XML after these 12 bytes: only its length (>= 28) matters
                payload = struct.pack('!3I', 0x11111111, 0x22222222, 0x33333333) + bytes(64)
                self.assertEqual(device_fn.alarm_subscribe_error(166, payload), row['error'])
        self.assertGreater(compared, 5)
        with self.assertRaises(device_fn.NotMeasuredDevice):
            device_fn.alarm_subscribe_error(166, struct.pack('!3I', 0, 0, 1))


class StdWrites(unittest.TestCase):
    """write_result(): every device refusal becomes StdError, never a success."""
    def test_refusals_raise_with_the_measured_sdk_codes(self):
        self.assertEqual(std.write_result(ACK)['payload'], b'')
        for status, code in std.WRITE_STATUS_ERRORS.items():
            with self.subTest(status=status), self.assertRaises(std.StdError) as raised:
                std.write_result(frame(status))
            self.assertEqual((raised.exception.sdk_error, raised.exception.outcome), (code, 'acknowledged'))
        with self.assertRaises(std.StdError) as raised:
            std.write_result(frame(1, b'\x05\0\0\0' + bytes(8)))
        self.assertEqual(raised.exception.sdk_error, std.SDK_BAD_DESCRIPTOR)
        with self.assertRaises(std.StdError) as raised:
            std.write_result(frame(7))
        self.assertEqual(raised.exception.outcome, 'uncertain')
        with self.assertRaises(std.StdError) as raised:
            std.write_result(ACK[:10])
        self.assertEqual((raised.exception.sdk_error, raised.exception.outcome), (std.SDK_CLOSED, 'uncertain'))

    def test_response_status_payloads(self):
        def tunnel(xml):
            return frame(1, struct.pack('<3I', 12 + len(xml), 0, 1) + xml)
        ok = b'<ResponseStatus version="2.0"><statusCode>1</statusCode></ResponseStatus>'
        self.assertEqual(std.write_result(tunnel(ok))['payload'], ok)
        with self.assertRaises(std.StdError) as raised:
            std.write_result(tunnel(b'<ResponseStatus version="2.0"><statusCode>4</statusCode></ResponseStatus>'))
        self.assertEqual(raised.exception.outcome, 'acknowledged')
        with self.assertRaises(std.StdError) as raised:
            std.write_result(tunnel(b'<ResponseStatus version="2.0"></ResponseStatus>'))
        self.assertEqual(raised.exception.outcome, 'uncertain')
        self.assertEqual(std.write_result(tunnel(b'hello'))['payload'], b'hello')

    def test_fixture_replies_never_succeed_where_the_sdk_failed(self):
        rows = CASES.get('std_write_replies', {}).get('rows')
        if not rows:
            self.skipTest('std_write_replies not captured')
        for row in rows:
            if row['reply_hex'] is None:
                continue
            with self.subTest(api=row['api'], reply=row['reply']):
                try:
                    std.write_result(bytes.fromhex(row['reply_hex']))
                except std.StdError as error:
                    if not row['ok'] and error.outcome == 'acknowledged' and error.sdk_error is not None:
                        self.assertEqual(error.sdk_error, row['error'])
                else:
                    self.assertTrue(row['ok'], "il nativo accetta una risposta che l'SDK rifiuta")

    def test_closed_connection_is_uncertain(self):
        from localcamhub_app.cameras.hikvision import camera_native as native

        class Wire:
            def send(self, data):
                pass

            def read(self, count):
                raise native.NativeError('closed')

        class Closing(FakeDevice):
            @contextmanager
            def wire(self):
                yield Wire()
        with self.assertRaises(std.StdError) as raised:
            std.set(Closing(), 3729, b'<x/>', _allow_write=True)
        self.assertEqual((raised.exception.outcome, raised.exception.sdk_error), ('uncertain', std.SDK_CLOSED))


class CaptureTool(unittest.TestCase):
    """tools/fn_maintenance_sdk_capture.capture(): the fixture is replaced atomically or not at all."""
    @staticmethod
    def tool():
        tools = str(Path(__file__).resolve().parents[1] / 'tools')
        if tools not in sys.path:
            sys.path.insert(0, tools)
        import fn_maintenance_sdk_capture as tool  # pure driver: the SDK is loaded only in workers
        return tool

    def run_capture(self, results, previous):
        tool = self.tool()
        with tempfile.TemporaryDirectory() as temp:
            out = Path(temp) / 'fixture.json'
            out.write_text(previous, encoding='utf-8')
            (Path(temp) / 'HCNetSDK.dll').write_bytes(b'synthetic')

            def fake_run(command, **_kwargs):
                code, payload = results[command[command.index('--worker') + 1]]
                if payload is not None:
                    Path(command[command.index('--out') + 1]).write_text(json.dumps(payload), encoding='utf-8')
                return mock.Mock(returncode=code, stderr='')
            args = argparse.Namespace(only=','.join(results), out=str(out), sdk_dir=temp, journal=None, scan_from=0, scan_to=0)
            with mock.patch.object(tool.subprocess, 'run', fake_run), mock.patch('builtins.print'):
                code = tool.capture(args)
            return code, out.read_text(encoding='utf-8'), sorted(p.name for p in Path(temp).iterdir())

    def test_login_refusal_leaves_the_fixture_and_exits_2(self):
        previous = json.dumps({'cases': {'format_v50': {'old': True}}})
        code, text, _names = self.run_capture({'format_v50': (2, {'not_captured': 'login refused'})}, previous)
        self.assertEqual((code, text), (2, previous))
        code, text, names = self.run_capture({'format_v50': (0, {'new': 1}), 'dev_state': (3, None)}, previous)
        self.assertEqual((code, text), (2, previous))
        self.assertNotIn('fixture.json.partial', names)

    def test_success_replaces_only_listed_cases(self):
        previous = json.dumps({'cases': {'format_v50': {'old': True}, 'files': {'kept': 1}}})
        code, text, names = self.run_capture({'format_v50': (0, {'new': 1})}, previous)
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(text)['cases'], {'files': {'kept': 1}, 'format_v50': {'new': 1}})
        self.assertNotIn('fixture.json.partial', names)


class Transfers(unittest.TestCase):
    def test_upload_and_download_requests_equal_the_sdk(self):
        data = CASES['files']
        for row in data['upload_types']:
            if row['type'] not in files.UPLOAD_TYPES:
                continue
            packet = files.upload_request(FakeDevice(), row['type'], b'up.bin', 3000, 1)
            request = row['requests'][0]
            self.assertEqual((fields(packet)['command'], fields(packet)['tail'].hex()), (request['command'], request['tail']), row['type'])
        for row in data['download_types']:
            if row['type'] not in files.DOWNLOAD_TYPES:
                continue
            packet = files.download_request(FakeDevice(), row['type'], 7)
            request = row['requests'][0]
            self.assertEqual((fields(packet)['command'], fields(packet)['tail'].hex()), (request['command'], request['tail']), row['type'])
        for row in data['upload_names']:
            packet = files.upload_request(FakeDevice(), row['type'], row['file_name'].encode(), 10 if row['file_name'] != 'up.bin' else 3000, 1)
            self.assertEqual(fields(packet)['tail'].hex(), row['requests'][0]['tail'])

    def test_upload_stream_and_states_equal_the_sdk(self):
        data = random.Random(CASES['files']['upload_seed']).randbytes(CASES['files']['upload_length'])
        for row in CASES['files']['upload_streams']:
            stream = [item for item in row['raw'] if item['command'] != 'before_reply'][0]['stream']
            self.assertTrue(same(stream, files.upload_stream(data)))
            kind = {'ack': None, 'b1': 1, 'b2': 2, 'b1_payload': 1}[row['case']]
            self.assertEqual(list(files.upload_state(kind)), row['states'][-1])

    def test_upgrade_stream_sequence_and_states_equal_the_sdk(self):
        firmware = random.Random(CASES['upgrade']['firmware_seed']).randbytes(CASES['upgrade']['firmware_length'])
        for row in CASES['upgrade']['rows']:
            if row['api'] == 'Upgrade_V40' and row.get('type') == 1 and 'end_block_kind' in row:
                stream = [item for item in row['raw'] if item['command'] != 'before_reply'][0]['stream']
                self.assertTrue(same(stream, files.upgrade_stream(firmware)))
                self.assertEqual([(r['command'], r['tail']) for r in row['requests']],
                                 [(c, t.hex()) for c, t in files.upgrade_sequence(1)])
                state, progress = files.upgrade_state(row['end_block_kind'])
                self.assertEqual(row['states'][-1][:2], [state, progress])
            if row.get('case') == 'legacy_fallback':
                self.assertEqual([(r['command'], r['tail']) for r in row['requests']], [(c, t.hex()) for c, t in files.upgrade_sequence(0)])

    def test_upgrade_v50_equal_the_sdk(self):
        data = CASES['upgrade_v50']
        firmware = random.Random(data['firmware_seed']).randbytes(data['firmware_length'])
        for row in data['rows']:
            if row.get('api') != 'v50':
                continue
            with self.subTest(type=row['type'], offset=row['name_offset']):
                if not row['handle_ok']:
                    self.assertEqual(row['error'], 17)  # wrong name offset or type >= 2
                    if row['name_offset'] == 8:
                        with self.assertRaises(files.FileTransferError) as raised:
                            files.upgrade_v50(FakeDevice(), row['type'], firmware, _allow_destructive=True)
                        self.assertEqual(raised.exception.sdk_error, 17)
                    continue
                self.assertEqual(row['name_offset'], 8)
                self.assertEqual([(r['command'], r['tail']) for r in row['requests']], [(c, t.hex()) for c, t in files.upgrade_sequence(row['type'])])
                stream = [item for item in row['raw'] if item['command'] != 'before_reply'][0]['stream']
                self.assertTrue(same(stream, files.upgrade_stream(firmware)))
                self.assertEqual(row['states'], list(files.upgrade_state(1)))
        with self.assertRaises(OptInRequired):
            files.upgrade_v50(NoIO(), 1, firmware)
        device = FakeDevice([ACK], [ACK, block(1)])
        self.assertEqual(files.upgrade_v50(device, 1, firmware, _allow_destructive=True)['state'], 1)

    def test_upgrade_newer_form_first_chunk(self):
        data = CASES['upgrade_newer']
        firmware = random.Random(data['firmware_seed']).randbytes(data['firmware_length'])
        self.assertEqual(data['expected_chunks'][0]['sha256'], sha(struct.pack('!I', 1028) + firmware[40:1064]))
        chunks = [item[0] for row in data['newer_form'] for item in row['dialog'] if item and isinstance(item[0], dict)]
        self.assertTrue(chunks)
        self.assertTrue(all(chunk['sha256'] == data['expected_chunks'][0]['sha256'] for chunk in chunks))
        self.assertTrue(all(row['states'] == [2, 0] for row in data['newer_form']))  # never progressed: form not complete

    def test_upload_send_and_result_equal_the_sdk(self):
        data = CASES['upload_send']
        payload = random.Random(data['payload_seed']).randbytes(data['payload_length'])
        file_data = random.Random('upload').randbytes(3000)
        measured = set()
        for row in data['types']:
            stream = row['raw'][0]['stream'] if row.get('raw') else None
            if row['sends'] == [[True, None]] and stream is not None and same(stream, files.upload_send_frame(payload) + files.upload_stream(file_data)):
                measured.add(row['type'])
        self.assertEqual(measured, set(files.UPLOAD_SEND_TYPES))
        for row in data['perturb_type7']:
            self.assertTrue(same(row['row']['raw'][0]['stream'], files.upload_send_frame(payload) + files.upload_stream(file_data)))
        for row, n in zip(data['lengths_type7'], (0, 1, 100, 1000)):
            self.assertTrue(same(row['raw'][0]['stream'], files.upload_send_frame(payload[:n]) + files.upload_stream(file_data)))
        two = data['two_sends_type7']['raw'][0]['stream']
        self.assertTrue(same(two, files.upload_send_frame(payload) + files.upload_send_frame(payload[:500]) + files.upload_stream(file_data)))
        for key in ('result_sizes', 'result_after_b2', 'result_no_end'):
            for row in data[key]['results']:
                with self.subTest(key=key, size=row['size']):
                    if row['ok']:
                        out = bytes.fromhex(row['out']) if isinstance(row['out'], str) else None
                        native = files.upload_result(row['size'])
                        if out is not None:
                            self.assertEqual(out[:len(native)], native)
                            self.assertEqual(out[len(native):], b'\xee' * (len(out) - len(native)))
                    else:
                        with self.assertRaises(files.FileTransferError) as raised:
                            files.upload_result(row['size'])
                        self.assertEqual(raised.exception.sdk_error, row['error'])
        device = FakeDevice([ACK, block(1)])
        self.assertEqual(files.upload_with_sends(device, 7, b'up.bin', b'file', [b'abc'], _allow_destructive=True)['state'], 1)
        self.assertEqual(device.wires[0].sent[1], files.upload_send_frame(b'abc') + files.upload_stream(b'file'))
        with self.assertRaises(OptInRequired):
            files.upload_with_sends(NoIO(), 7, b'up.bin', b'', [])

    def test_legacy_upload_equal_the_sdk(self):
        data = CASES['upload_legacy']
        for label, results in data['local'].items():
            for upload_type, (ok, error, commands) in results.items():
                with self.subTest(content=label, type=upload_type):
                    if commands:
                        packet = fields(files.legacy_upload_request(FakeDevice(), int(upload_type)))
                        self.assertEqual(([packet['command']], packet['tail']), (commands, b''))
                    else:
                        with self.assertRaises(files.FileTransferError) as raised:
                            files.legacy_upload_request(FakeDevice(), int(upload_type))
                        self.assertEqual(raised.exception.sdk_error, error)
        replies = {'ack_b1': [ACK, block(1)], 'ack_b2': [ACK, block(2)], 'ack_b1_payload': [ACK, block(1, b'RESULT')],
                   'status13': [frame(13)], 'status0': [frame(0)], 'close': [b'']}
        for row in data['type25']:
            if row['case'] not in replies:
                continue
            with self.subTest(case=row['case']):
                device = ClosingDevice(replies[row['case']])
                if row['handle_ok']:
                    self.assertEqual(files.legacy_upload(device, _allow_destructive=True)['state'], row['state'][0])
                else:
                    with self.assertRaises(files.FileTransferError) as raised:
                        files.legacy_upload(device, _allow_destructive=True)
                    self.assertEqual(raised.exception.sdk_error, row['error'])
        with self.assertRaises(OptInRequired):
            files.legacy_upload(NoIO())

    def test_start_upgrade_equal_the_sdk(self):
        data = CASES['start_upgrade']
        self.assertEqual([row['size'] for row in data['sizes'] if row['handle_ok']], [56])
        self.assertEqual(data['null'], [-1, 17])
        for check in data['map']['checks']:
            body = bytearray(bytes.fromhex(check['body'])); body[0:4] = struct.pack('<I', 56)  # the capture forces dwSize
            self.assertTrue(same(check['output'], files.start_upgrade_tail(bytes(body))))
        request = data['request'][0]
        packet = fields(FakeDevice().command(files.START_UPGRADE, files.start_upgrade_tail(struct.pack('<I', 56) + bytes(52))))
        self.assertEqual((packet['command'], packet['family'], packet['tail'].hex()), (request['command'], request['family'], request['tail']))
        for label, row in data['replies'].items():
            if label == 'after_ack':
                continue
            reply = {'status13': [frame(13)], 'status0': [frame(0)], 'status2': [frame(2)], 'status23': [frame(23)], 'body': [frame(1, bytes(8))], 'close': [b'']}[label]
            device = ClosingDevice(reply)
            if row['handle_ok']:
                self.assertTrue(files.start_upgrade(device, struct.pack('<I', 56) + bytes(52), _allow_destructive=True)['acknowledged'])
            else:
                with self.assertRaises(files.FileTransferError) as raised:
                    files.start_upgrade(device, struct.pack('<I', 56) + bytes(52), _allow_destructive=True)
                if label != 'close':
                    self.assertEqual(raised.exception.sdk_error, row['error'])
                else:
                    self.assertEqual(raised.exception.outcome, 'uncertain')
        with self.assertRaises(OptInRequired):
            files.start_upgrade(NoIO(), b'')
        with self.assertRaises(files.FileTransferError) as raised:
            files.start_upgrade_tail(struct.pack('<I', 60) + bytes(56))
        self.assertEqual(raised.exception.sdk_error, 6)
        for row in data['stop_upgrade']['rows']:
            body = bytes.fromhex(row['body'])
            if row['case'] == 'size0':
                with self.assertRaises(files.FileTransferError):
                    files.stop_upgrade_tail(body)
            if row['case'] in ('word4_zero', 'words_marker'):  # a zero DWORD at 4 is sent too (its 17 was the previous call's)
                tails = [q['tail'] for q in row['requests']]
                self.assertIn(files.stop_upgrade_tail(body).hex(), tails)

    def test_upgrade_paths_on_fakes(self):
        with self.assertRaises(OptInRequired):
            files.upgrade(NoIO(), b'fw')
        device = FakeDevice([ACK], [ACK, block(1)])
        self.assertEqual(files.upgrade(device, b'firmware', 1, _allow_destructive=True)['state'], 1)
        self.assertEqual(device.wires[1].sent[1], files.upgrade_stream(b'firmware'))
        device = FakeDevice([ACK], [ACK])
        with self.assertRaises(files.NotMeasured):
            files.upgrade(device, b'firmware', 0, _allow_destructive=True)
        self.assertEqual(len(device.wires), 2)


class Runtime(unittest.TestCase):
    def test_local_functions_equal_the_sdk(self):
        rows = {row['name']: row for row in CASES['local']['rows']}
        runtime = camera_native_runtime.Runtime(); runtime.init()
        extras = runtime_fn.RuntimeExtras(runtime)
        runtime._fail(12)
        self.assertEqual(list(extras.get_last_error_model_code()), rows['GetLastErrorModelCode']['return'])
        self.assertEqual(runtime.get_last_error(), rows['GetLastErrorModelCode']['error_after'])
        for name, call in (('SetLogPrintAction(0, 0, 0, 0, 0)', lambda: extras.set_log_print_action(0, 0, 0)),
                           ('SetShowMode(0)', lambda: extras.set_show_mode(0)), ('SetShowMode(2)', lambda: extras.set_show_mode(2)),
                           ('SetShowMode(99)', lambda: extras.set_show_mode(99)), ('SetDVRMessage(0,null)', lambda: extras.set_dvr_message(0)),
                           ('ReleaseSDKMemPool(null)', lambda: extras.release_sdk_mem_pool(None)), ('LoadAllCom', extras.load_all_com),
                           ('LoadAdditionalLib(0,null)', lambda: extras.load_additional_lib(0, None)),
                           ('SetSimAbilityPath(null,null)', lambda: extras.set_sim_ability_path(None, None)),
                           ('SetSimAbilityPath(missing)', lambda: extras.set_sim_ability_path('a.xml', 'b')),
                           ('SetSDKSecretKey(-1,null)', lambda: extras.set_sdk_secret_key(-1, None)),
                           ('SetDevXmlLen(0)', lambda: extras.set_dev_xml_len(0)), ('SetDevXmlLen(4294967295)', lambda: extras.set_dev_xml_len(0xFFFFFFFF))):
            with self.subTest(name=name):
                runtime._fail(12)
                self.assertEqual(int(call()), rows[name]['return'])
                self.assertEqual(runtime.get_last_error(), rows[name]['error_after'])
        self.assertEqual(rows['IsSupport']['return'], runtime_fn.IS_SUPPORT_MEASURED_SDK)
        # CommandDevice: FALSE and the last error left as it was, for every measured row (scan included)
        for row in CASES['device_controls']['command_device']:
            with self.subTest(row=row.get('case', row.get('command'))):
                self.assertFalse(row.get('ok', False))
                self.assertEqual(row['requests'], [])
                primed = row.get('primed', 12)
                runtime._fail(primed)
                self.assertIs(extras.command_device(5, row.get('command', 1), b'', row.get('length', 0), None, row.get('length', 0)), False)
                self.assertEqual(runtime.get_last_error(), primed)
                if 'outcomes' in row:
                    self.assertEqual(row['outcomes'], {'False/%d' % primed: 65536})
                else:
                    self.assertEqual(row['error'], primed)
        # before Init / after Cleanup: the SDK's own value and last error, reproduced
        runtime.cleanup(); runtime._fail(12)
        self.assertEqual(extras.is_support(), rows['IsSupport_after_cleanup']['return'])
        self.assertEqual(runtime.get_last_error(), rows['IsSupport_after_cleanup']['error_after'])

    def test_settings_with_a_login_equal_the_sdk(self):
        data = CASES['runtime_settings']
        runtime = camera_native_runtime.Runtime(); runtime.init(); runtime.register_session(5)
        extras = runtime_fn.RuntimeExtras(runtime)
        for row in data['dev_xml_len']:
            runtime._fail(12)
            if 'user' in row:
                self.assertEqual(bool(extras.set_dev_xml_len(row['user'], 1024)), row['ok'])
                self.assertEqual(runtime.get_last_error(), row['error_after'])
                continue
            self.assertTrue(extras.set_dev_xml_len(5, row['length']))
            self.assertEqual(runtime.get_last_error(), row['error_after'])  # unchanged (12)
            for api, (ok, error, requests) in row['std'].items():
                with self.subTest(length=row['length'], api=api):
                    if ok:
                        std.check_dev_xml_len(extras.dev_xml_len(5))
                    else:
                        self.assertEqual(requests, 0)
                        with self.assertRaises(std.StdError) as raised:
                            std.check_dev_xml_len(extras.dev_xml_len(5))
                        self.assertEqual(raised.exception.sdk_error, error)
        with self.assertRaises(std.StdError):
            std.get(NoIO(), 3728, dev_xml_len=0)
        for row in data['secret_key']['rows']:
            runtime._fail(12)
            key = None if row['key_length'] is None else b'k' * row['key_length']
            self.assertEqual(bool(extras.set_sdk_secret_key(row['type'], key)), row['ok'], row)
            self.assertEqual(runtime.get_last_error(), row['error_after'], row)
        self.assertEqual(data['secret_key']['requests'], 0)
        self.assertEqual(data['is_support'], [runtime_fn.IS_SUPPORT_MEASURED_SDK, 0])


def file_contents():
    """Same contents as tools/fn_maintenance_sdk_capture.file_contents (rebuilt here)."""
    out = {'random5000': random.Random('file-transfer').randbytes(5000), 'incrementing3000': bytes(k & 255 for k in range(3000)),
           'zeros100': bytes(100), 'empty': b''}
    out.update({'incrementing%d' % n: bytes(k & 255 for k in range(n)) for n in (16, 22, 23, 25, 27, 28, 44)})
    return out


def file_script(items, data):
    """Symbolic device script of case file_transfer -> (bytes, closed by the device)."""
    out, closed = bytearray(), False
    for item in items:
        tag = item[0]
        if tag == 'frame':
            out += frame(item[1], bytes.fromhex(item[2]), returned=item[3])
        elif tag == 'ack':
            out += ACK
        elif tag == 'data':
            for start in range(item[1], item[2], item[3]):
                out += block(20, data[start:min(start + item[3], item[2])])
        elif tag == 'block':
            out += block(item[1], bytes.fromhex(item[2]))
        elif tag == 'close':
            closed = True
            break
    return bytes(out), closed


class FileTransferFunctions(unittest.TestCase):
    """StartDownloadFile / StartUploadFile and their progress/state/stop (case file_transfer)."""
    data = CASES['file_transfer']

    class Sink(bytearray):
        def write(self, chunk):
            self.extend(chunk)

    def test_structure_checks_equal_the_sdk(self):
        for row in self.data['local']:
            with self.subTest(row=row):
                upload = row['fn'] == 'upload'
                structure = files.file_structure(row.get('mode', 1), 3, b'' if row.get('path') == 'empty' else b'C:\\x.bin',
                                                 size=row.get('dwSize', files.FILE_STRUCT_SIZE), check=row.get('check', 1))
                if row['error'] == files.SDK_PARAMETER_ERROR:
                    with self.assertRaises(files.FileTransferError) as raised:
                        files.parse_file_structure(structure, upload)
                    self.assertEqual(raised.exception.sdk_error, 17)
                    self.assertEqual(row['requests'], 0)
                    continue
                mode, number, _extra, path = files.parse_file_structure(structure, upload)
                self.assertEqual(number, 3)
                if row['error'] == files.SDK_FILE_ERROR:
                    # the SDK could not create (download) or read (upload) the local file: 35
                    self.assertEqual((mode, row['requests']), (1, 0))
                else:
                    self.assertEqual((row['error'], row['requests']), (None, 1))

    def test_request_tails_equal_the_sdk(self):
        for row in self.data['tails']['download']:
            packet = fields(FakeDevice().command(files.FILE_DOWNLOAD, files.file_download_tail(row['number'])))
            self.assertEqual((packet['command'], packet['family'], packet['tail'].hex()),
                             (row['request']['command'], row['request']['family'], row['request']['tail']))
        contents = file_contents()
        for row in self.data['tails']['upload']:
            with self.subTest(content=row['content'], number=row['number']):
                content = contents[row['content']]
                self.assertEqual((len(content), sha(content)), (row['length'], row['sha256']))
                packet = fields(FakeDevice().command(files.FILE_UPLOAD, files.file_upload_tail(row['number'], row['extra'], content)))
                self.assertEqual((packet['command'], packet['family'], packet['tail'].hex()),
                                 (row['request']['command'], row['request']['family'], row['request']['tail']))

    def replay_download(self, row):
        data = random.Random(self.data['data_seed']).randbytes(self.data['data_len'])
        stream, closed = file_script(row['script'], data)
        sink, seen = self.Sink(), []
        try:
            transfer = files.start_download_file(ClosingDevice([stream]), 3, sink)
        except files.FileTransferError as error:
            return error, None, sink
        seen.append([transfer.progress(), transfer.state()])
        result = transfer.run(on_progress=lambda values: seen.append([values[1], values[0]]))
        if result['end'] == 'closed' and not closed:
            values = seen[-1]  # the bench kept the connection open: the SDK was still waiting
        else:
            values = [result['progress'], result['state']]
        return None, values, sink

    def test_download_replies_and_flows_equal_the_sdk(self):
        self.assertEqual(sha(random.Random(self.data['data_seed']).randbytes(self.data['data_len'])), self.data['data_sha256'])
        rows = dict(self.data['download_replies'], **self.data['download_flows'])
        for label, row in rows.items():
            with self.subTest(case=label):
                error, values, sink = self.replay_download(row)
                if not row['ok']:
                    self.assertIsInstance(error, files.FileTransferError)
                    self.assertEqual(error.sdk_error, row['error'])
                    continue
                self.assertIsNone(error)
                self.assertEqual(values, row['values'])
                self.assertEqual({'len': len(sink), 'sha256': sha(sink)}, row['file'])
                self.assertEqual(row['stop'], [True, 0])
                self.assertEqual(row['after_stop'], [-1, files.SDK_ORDER_ERROR, -1, files.SDK_ORDER_ERROR, False, files.SDK_ORDER_ERROR])
        for row in self.data['download_mode2'].values():
            self.assertTrue(row['ok'])
            self.assertIsNone(row['file'])  # the SDK wrote no local file: destination not found
        with self.assertRaises(files.NotMeasured):
            files.start_download_file(NoIO(), 3, self.Sink(), mode=files.FILE_MODE_NO_FILE)

    def test_progress_arithmetic_is_the_sdk_32_bit_form(self):
        for label, row in self.data['download_big'].items():
            self.assertEqual(row['file_len'], row['received'], label)
            self.assertEqual(files.file_progress(row['received'], row['total']), row['values'][0], label)
        row = self.data['upload_big']
        sent = row['received'] - 4 * row['requests']
        self.assertEqual(row['received'], row['requests'] * (4 + files.FILE_CHUNK))
        self.assertEqual(files.file_progress(sent, row['size']), row['values'][0])
        self.assertNotEqual(row['values'][0], sent * 100 // row['size'])  # not the unbounded form

    def test_upload_replies_and_flows_equal_the_sdk(self):
        contents = file_contents()
        for label, row in self.data['upload_replies'].items():
            with self.subTest(reply=label):
                stream, _closed = file_script(row['script'], b'')
                try:
                    files.start_upload_file(ClosingDevice([stream]), 3, contents['random5000'], _allow_destructive=True)
                except files.FileTransferError as error:
                    self.assertFalse(row['ok'])
                    self.assertEqual(error.sdk_error, row['error'])
                else:
                    self.assertTrue(row['ok'])
                    self.assertEqual(row['values'], [0, files.FILE_RUNNING])
        flows = dict(self.data['upload_flows'], close_handle=self.data['upload_close_handle'])
        for label, row in flows.items():
            with self.subTest(flow=label):
                content = contents[row['content']]
                stream, _closed = file_script(row['script'], b'')
                device = ClosingDevice([ACK + stream])
                transfer = files.start_upload_file(device, 3, content, _allow_destructive=True)
                self.assertEqual([transfer.progress(), transfer.state()], [0, files.FILE_RUNNING])
                result = transfer.run()
                sent = b''.join(device.wires[0].sent[1:])
                self.assertEqual([len(chunk) for chunk in device.wires[0].sent[1:]], row['chunks'])
                self.assertEqual({'len': len(sent), 'sha256': sha(sent)}, row['stream'])
                self.assertEqual([result['progress'], result['state']], row['final'])
                self.assertEqual([step[0] for step in row['steps'] if step[0]], row['chunks'])
        self.assertEqual(self.data['upload_close_handle']['stop'], [False, files.SDK_ORDER_ERROR])

    def test_handle_queries_and_stop_equal_the_sdk(self):
        transfer = files.start_download_file(FakeDevice([frame(1)]), 3, self.Sink())
        self.assertEqual([transfer.progress(), transfer.state()], [0, files.FILE_RUNNING])
        self.assertTrue(transfer.stop())
        self.assertEqual((transfer.progress(), transfer.last_error), (-1, files.SDK_ORDER_ERROR))
        self.assertEqual((transfer.state(), transfer.last_error), (-1, files.SDK_ORDER_ERROR))
        self.assertEqual((transfer.stop(), transfer.last_error), (False, files.SDK_ORDER_ERROR))
        bad = self.data['bad_handle']
        for name in ('GetDownloadFileProgress', 'GetDownloadFileState', 'GetUploadFileProgress', 'GetUploadFileState'):
            self.assertEqual(bad[name], [-1, files.SDK_ORDER_ERROR])
        for name in ('StopDownloadFile', 'StopUploadFile', 'CloseUploadHandle'):
            self.assertEqual(bad[name], [0, files.SDK_ORDER_ERROR])
        with self.assertRaises(files.FileTransferError) as raised:
            transfer.run()
        self.assertEqual(raised.exception.sdk_error, files.SDK_ORDER_ERROR)

    def test_stop_contract_equals_the_sdk(self):
        rows = CASES['stop_contracts']['rows']
        for name, start in (('StopDownloadFile', lambda d: files.start_download_file(d, 3, self.Sink())),
                            ('StopUploadFile', lambda d: files.start_upload_file(d, 3, b'x' * 10, _allow_destructive=True))):
            row = rows[name]
            self.assertTrue(row['handle_ok'] and row['connection_held_until_call'])
            self.assertEqual(row['bytes_after_start'], 0)  # nothing is sent on stop
            transfer = start(FakeDevice([frame(1)]))
            self.assertEqual([transfer.stop(), transfer.last_error], row['first'])
            self.assertEqual([transfer.stop(), transfer.last_error], row['second'])
            self.assertEqual(row['bad_handle'], [False, files.SDK_ORDER_ERROR])

    def test_upload_is_guarded_and_unmeasured_blocks_stop_the_flow(self):
        with self.assertRaises(OptInRequired):
            files.start_upload_file(NoIO(), 3, b'data')
        device = ClosingDevice([ACK + block(3) + block(3, bytes(12)) + block(3)])
        result = files.start_upload_file(device, 3, b'x' * 3000, _allow_destructive=True).run()
        self.assertEqual((result['state'], result['end'], len(device.wires[0].sent)), (files.FILE_RUNNING, 'unmeasured_block_kind_3', 2))
        with self.assertRaises(files.FileTransferError):
            files.start_download_file(NoIO(), 3, object())


if __name__ == '__main__':
    unittest.main()
