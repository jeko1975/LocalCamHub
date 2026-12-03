# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Generic native config engine on loopback fakes: GET/SET framing, ACK classes,
unknown commands, write gates, no retry. Never a camera, never the vendor DLL.

When test_config_sdk_wire_map.json (tools/config_sdk_capture.py) is present, every
table row is also compared with the requests the original SDK sent on the bench.
"""
import ast
import json
from pathlib import Path
import struct
import subprocess
import sys
import time
import unittest
from unittest.mock import patch

from localcamhub_app.cameras.hikvision import camera_native as native
from localcamhub_app.cameras.hikvision import camera_native_config as config
from native_control_test_support import ROW, FakeCamera, frame
from runtime_test_support import imports_in, runtime_source

HERE = Path(__file__).resolve().parents[1]
FIXTURE_DIR = Path(__file__).resolve().parent / 'fixtures'
WIRE_MAP = FIXTURE_DIR / 'test_config_sdk_wire_map.json'
POSITIVE = struct.pack('!4I', 16, 1, 1, 0)
# camera_native_recordcfg_set.encode_payload copies reserved bytes that the original SDK
# zeroes (day byte 3 of each 4-byte day header, bytes 5..7 of each 8-byte slot, last byte).
GROUP_SERIALIZERS = {'picture': 'camera_native_piccfg_set', 'recording': 'camera_native_recordcfg_set',
                     'encoding': 'camera_native_compresscfg_set', 'image': 'camera_native_ccdparamcfg_set',
                     'audio_input': 'camera_native_audio_input_set', 'speaker': 'camera_native_audioout_volume_set'}
KNOWN_SERIALIZER_DIVERGENCES = {(1005, 'ch1_pattern'): sorted([11 + 4 * d for d in range(7)] +
    [41 + 8 * s + k for s in range(56) for k in range(3)] + [507])}


class ConfigCamera(FakeCamera):
    """FakeCamera (authenticated login + auth word check) with scripted replies.

    `replies[wire]` is bytes, 'close', 'stall', a callable(body) or a list of bytes /
    float pauses sent in order. Every authenticated packet is kept in `packets`.
    """
    def __init__(self, replies=None, **kwargs):
        super().__init__(**kwargs)
        self.replies = dict(replies or {}); self.packets = []

    def _serve(self, sock):
        sock.settimeout(10)
        try:
            while True:
                packet = self._packet(sock)
                if packet is None:
                    return
                family, auth, command, body = packet
                if command in self.replies:
                    # authentication check of the parent, without its reply
                    ident = body[4:8]
                    from localcamhub_app.cameras.hikvision.camera_native_auth import auth_word
                    from native_control_test_support import CHALLENGE
                    with self.lock:
                        seed = self.sessions.get(ident)
                        valid = seed is not None and self.auth_ok(ident, seed, command, auth)
                        self.log.append((command, body[16:], valid))
                        if valid:
                            self.packets.append(struct.pack('!4I', 16 + len(body), family, auth, command) + body)
                    if not valid:
                        sock.sendall(frame(1, 0)); continue
                    value = self.replies[command]
                    reply = value(body) if callable(value) else value
                else:
                    reply = self._login(body) if command == 0x10000 else FakeCamera._command(self, family, auth, command, body)
                for chunk in (reply if isinstance(reply, list) else [reply]):
                    if chunk == 'close':
                        return
                    if chunk == 'stall':
                        self.released.wait(15); return
                    if isinstance(chunk, (int, float)):
                        time.sleep(chunk); continue
                    sock.sendall(chunk)
        except OSError:
            return

    def sent(self, command):
        with self.lock:
            return [p for p in self.packets if struct.unpack_from('!I', p, 12)[0] == command]


def session():
    return native.Session(dict(ROW)).login()


def entry(direction, sdk):
    return config.COMMANDS[(direction, sdk)]


def payload(size, word=None):
    data = bytearray(size)
    for index in range(size):
        data[index] = (index * 5 + 3) & 0xFF
    if word == 'be32':
        struct.pack_into('!I', data, 0, size)
    elif word == 'be16':
        struct.pack_into('!H', data, 0, size)
    return bytes(data)


def get_reply(command, word=None):
    e = entry('GET', command)
    return frame(0x77, 1, payload(e.sizes[0], e.size_word if word is None else word))


class TableTests(unittest.TestCase):
    def test_every_entry_is_evidenced_and_consistent(self):
        self.assertGreater(len(config.COMMANDS), 20)
        for (direction, sdk), e in config.COMMANDS.items():
            with self.subTest(direction=direction, sdk=sdk):
                self.assertEqual((e.direction, e.sdk), (direction, sdk))
                self.assertTrue(e.evidence)
                self.assertEqual(e.family & 0xFFFF0000, config.CONTROL_FAMILY)
                self.assertIn(e.tail, (config.TAIL_NONE, config.TAIL_CHANNEL))
                self.assertTrue(e.name.startswith('NET_DVR_' + direction + '_') or e.name.lower().startswith('net_dvr_' + direction.lower()))
                if direction == 'SET':
                    self.assertTrue(e.sizes, 'a SET needs its wire payload size')
                    self.assertEqual(e.destructive, sdk not in config.NON_DESTRUCTIVE_SETS)
                    self.assertFalse(e.sensitive)

    def test_known_destructive_and_sensitive_classification(self):
        self.assertTrue(entry('SET', 225).destructive)  # NTP
        for sdk in (1000, 1006, 307):
            self.assertTrue(entry('GET', sdk).sensitive)
        for sdk in (1002, 1040, 3237):
            self.assertFalse(entry('GET', sdk).sensitive)

    def test_unknown_commands_and_directions_are_refused(self):
        for args in ((999999, 'GET'), (999999, 'SET'), ('1040', 'GET'), (1040, 'get'), (True, 'GET')):
            with self.subTest(args=args), self.assertRaises(config.UnknownCommand):
                config.lookup(*args)


class RequestFramingTests(unittest.TestCase):
    HEADER = bytes(range(32))

    def test_frame_request_keeps_auth_and_session_and_sets_measured_fields(self):
        e = entry('GET', 1040)
        packet = config.frame_request(self.HEADER, e, 2)
        self.assertEqual(struct.unpack_from('!4I', packet), (36, e.family, struct.unpack_from('!I', self.HEADER, 8)[0], 0x110040))
        self.assertEqual(packet[16:30], self.HEADER[16:30])
        self.assertEqual(struct.unpack_from('!H', packet, 30)[0], 2 if e.header_channel else struct.unpack_from('!H', self.HEADER, 30)[0])
        self.assertEqual(packet[32:], struct.pack('!I', 2))

    def test_SET1068_has_no_channel_dword_and_header_ffff_for_minus_one(self):
        e = entry('SET', 1068)
        packet = config.frame_request(self.HEADER, e, -1, bytes(152))
        self.assertEqual(len(packet), 184); self.assertEqual(packet[30:32], b'\xff\xff'); self.assertEqual(packet[32:], bytes(152))

    def test_channel_policies(self):
        for sdk, bad in ((1040, (65, -2, True, None, '1')), (1067, (65, None, True))):
            for channel in bad:
                with self.subTest(sdk=sdk, channel=channel), self.assertRaises(config.InputPolicyError):
                    config.frame_request(self.HEADER, entry('GET', sdk), channel)
        with self.assertRaises(config.InputPolicyError):
            config.frame_request(self.HEADER, entry('SET', 1041), 0, bytes(116))
        for header in (bytes(31), bytearray(32), None):
            with self.assertRaises(config.InputPolicyError):
                config.frame_request(header, entry('GET', 1040), 1)

    def test_requests_match_earlier_original_SDK_SET_fixtures(self):
        """Framing plus the per-command pure serializers against the SDK fixture bytes.

        Header bytes 8:12 (auth) and 24:30 (client MAC) are not compared: see sdk_oracle.
        """
        from localcamhub_app.cameras.hikvision import camera_native_ccdparamcfg_set as ccd
        from localcamhub_app.cameras.hikvision import camera_native_compresscfg_set as compress
        from localcamhub_app.cameras.hikvision import camera_native_audioout_volume_set as speaker
        from localcamhub_app.cameras.hikvision import camera_native_audio_input_set as audio_in
        from localcamhub_app.cameras.hikvision import camera_native_piccfg_set as picture
        files = {1068: ('test_ccdparamcfg_sdk_contract_fixtures.json', ccd.encode_payload),
                 1041: ('test_compresscfg_sdk_contract_fixtures.json', compress.encode_payload),
                 3238: ('test_audioout_sdk_contract_fixtures.json', lambda raw, cap: speaker.encode_payload(raw, capacity=cap)),
                 3202: ('test_audioinput_sdk_contract_fixtures.json', lambda raw, cap: audio_in.encode_payload(raw)),
                 1003: ('test_piccfg_sdk_contract_fixtures.json', picture.encode_payload)}
        checked = 0
        for sdk, (name, encode) in files.items():
            cases = json.loads((FIXTURE_DIR / name).read_text(encoding='utf-8'))['cases']
            for case in cases:
                request = case.get('request')
                if not request or 'input_hex' not in case or 'tail_hex' not in request:
                    continue
                channel = case.get('channel', 1)
                try:
                    wire = encode(bytes.fromhex(case['input_hex']), case.get('capacity', len(bytes.fromhex(case['input_hex']))))
                except ValueError:
                    continue
                if channel is None or channel < 1 and entry('SET', sdk).tail == config.TAIL_CHANNEL:
                    continue
                packet = config.frame_request(self.HEADER, entry('SET', sdk), channel, wire)
                with self.subTest(sdk=sdk, case=case.get('name', case.get('case'))):
                    self.assertEqual(packet[32:].hex(), request['tail_hex'])
                    self.assertEqual(len(packet), request['request_bytes'])
                    self.assertEqual(hex(struct.unpack_from('!I', packet, 12)[0]), request['command'])
                    self.assertEqual('0x%08x' % struct.unpack_from('!I', packet, 4)[0], request['family'])
                    expected = request.get('header_channel_BE16', request.get('header_channel'))
                    self.assertEqual(struct.unpack_from('!H', packet, 30)[0], expected)
                    checked += 1
        self.assertGreater(checked, 30)


class GetTests(unittest.TestCase):
    def test_get_returns_raw_wire_payload_and_header_fields(self):
        reply = get_reply(1040)
        with ConfigCamera({0x110040: reply}) as camera:
            device = session()
            try:
                result = config.get(device, 1040, 2)
            finally:
                device.close()
        sent = camera.sent(0x110040)
        self.assertEqual(len(sent), 1)
        self.assertEqual(sent[0][32:], struct.pack('!I', 2))
        self.assertEqual(struct.unpack_from('!I', sent[0], 4)[0], entry('GET', 1040).family)
        self.assertEqual(result.payload, reply[16:]); self.assertEqual((result.status, result.returned, result.size_word), (1, 0, len(reply)))
        self.assertEqual(result.word2, 0x77); self.assertEqual(result.wire_command, 0x110040)

    def test_measured_unsupported_and_unmeasured_shapes_fail_closed(self):
        size = entry('GET', 1040).sizes[0]
        cases = {'status13': (frame(1, 13), config.Unsupported),
                 'status0': (frame(1, 0), config.UnmeasuredReply),
                 'status2_payload': (frame(1, 2, payload(size, 'be32')), config.UnmeasuredReply),
                 'returned_nonzero': (struct.pack('!4I', 16 + size, 1, 1, 9) + payload(size, 'be32'), config.UnmeasuredReply),
                 'wrong_size': (frame(1, 1, payload(size + 1, 'be32')), config.UnmeasuredReply),
                 'empty_positive': (POSITIVE, config.UnmeasuredReply),
                 'size_word_zero': (struct.pack('!4I', 0, 1, 1, 0), config.UnmeasuredReply)}
        if entry('GET', 1040).size_word:
            cases['bad_size_word'] = (frame(1, 1, payload(size, None)), config.UnmeasuredReply)
        for label, (reply, error) in cases.items():
            with self.subTest(label=label), ConfigCamera({0x110040: reply}) as camera:
                device = session()
                try:
                    with self.assertRaises(error) as caught:
                        config.get(device, 1040, 1)
                finally:
                    device.close()
                self.assertEqual(len(camera.sent(0x110040)), 1, 'never retried')
                self.assertIsInstance(caught.exception.reply, config.ConfigReply)

    def test_sensitive_unmeasured_and_unknown_gets_send_nothing(self):
        with ConfigCamera({}) as camera:
            device = session(); before = camera.connections
            try:
                with self.assertRaises(config.SensitiveReadBlocked):
                    config.get(device, 1000)
                with self.assertRaises(config.UnknownCommand):
                    config.get(device, 999999, 1)
                unmeasured = [k[1] for k, e in config.COMMANDS.items() if k[0] == 'GET' and not e.sizes and not e.sensitive]
                if unmeasured:
                    with self.assertRaises(config.ReplyNotMeasured):
                        config.get(device, unmeasured[0], 1)
                with self.assertRaises(config.InputPolicyError):
                    config.get(device, 1040, 99)
                self.assertEqual(camera.connections, before)
            finally:
                device.close()

    def test_sensitive_get_with_private_argument(self):
        e = entry('GET', 1000)
        if not e.sizes:
            self.skipTest('no measured reply size')
        reply = frame(3, 1, payload(e.sizes[0], e.size_word))
        with ConfigCamera({e.wire: reply}):
            device = session()
            try:
                self.assertEqual(config.get(device, 1000, None, _allow_sensitive=True).payload, reply[16:])
            finally:
                device.close()

    def test_batch_get_status_list_and_stop_after_network_error(self):
        size = entry('GET', 1040).sizes[0]
        good = get_reply(1040)
        def answer(body):
            channel = struct.unpack_from('!I', body, 16)[0]
            return {1: good, 2: frame(1, 13), 3: frame(1, 1, payload(size + 2, 'be32')), 4: 'close'}.get(channel, good)
        with ConfigCamera({0x110040: answer}) as camera:
            device = session()
            try:
                result = config.get_device_config(device, 1040, [1, 2, 3, 4, 5])
            finally:
                device.close()
        self.assertEqual(result['status_list'], ['ok', 'unsupported', 'unmeasured_reply', 'network_error', 'not_attempted'])
        self.assertTrue(result['ok']); self.assertEqual(result['items'][0].payload, good[16:])
        self.assertEqual(len(camera.sent(0x110040)), 4)
        with self.assertRaises(config.InputPolicyError):
            config.get_device_config(None, 1040, [])
        with self.assertRaises(config.InputPolicyError):
            config.get_device_config(None, 1040, list(range(1, 66)))


class SetTests(unittest.TestCase):
    def wire(self, sdk=1041):
        return payload(entry('SET', sdk).sizes[0])

    def run_set(self, reply, sdk=1041, channel=1, timeout=2, **kwargs):
        e = entry('SET', sdk)
        with ConfigCamera({e.wire: reply}) as camera:
            device = session()
            try:
                try:
                    return config.set(device, sdk, channel, self.wire(sdk), ack_timeout=timeout, _allow_write=True, **kwargs), camera
                except config.ConfigError as error:
                    error.camera = camera
                    raise
            finally:
                device.close()

    def test_write_gate_is_checked_before_any_argument(self):
        class Trap:
            def __getattribute__(self, name):
                raise AssertionError('argument inspected')
        for value in (False, 1, 'yes', None):
            with self.assertRaises(config.WriteBlocked):
                config.set(Trap(), Trap(), Trap(), Trap(), _allow_write=value)
            with self.assertRaises(config.WriteBlocked):
                config.set_device_config(Trap(), Trap(), Trap(), _allow_write=value)

    def test_destructive_set_needs_its_own_argument_and_sends_nothing(self):
        with ConfigCamera({}) as camera:
            device = session(); before = camera.connections
            try:
                with self.assertRaises(config.DestructiveBlocked):
                    config.set(device, 225, None, payload(80), _allow_write=True)
                with self.assertRaises(config.UnknownCommand):
                    config.set(device, 999999, 1, b'', _allow_write=True)
                with self.assertRaises(config.InputPolicyError):
                    config.set(device, 1041, 1, payload(117), _allow_write=True)
                with self.assertRaises(config.InputPolicyError):
                    config.set(device, 1041, 1, self.wire(), ack_timeout=0, _allow_write=True)
                self.assertEqual(camera.connections, before)
            finally:
                device.close()

    def test_destructive_set_with_both_arguments_on_loopback_only(self):
        e = entry('SET', 225)
        with ConfigCamera({e.wire: POSITIVE}) as camera:
            device = session()
            try:
                outcome = config.set(device, 225, None, payload(e.sizes[0]), _allow_write=True, _allow_destructive=True)
            finally:
                device.close()
        self.assertEqual(outcome['ack']['class'], 'positive'); self.assertEqual(len(camera.sent(e.wire)), 1)

    def test_positive_ACK_and_request_bytes(self):
        outcome, camera = self.run_set(POSITIVE, channel=3)
        self.assertEqual(outcome['ack']['class'], 'positive'); self.assertFalse(outcome['physical_effect_verified'])
        sent = camera.sent(0x110041)
        self.assertEqual(len(sent), 1)
        self.assertEqual(sent[0][32:], struct.pack('!I', 3) + self.wire())
        self.assertEqual(struct.unpack_from('!H', sent[0], 30)[0], 3)
        # second DWORD is opaque
        self.assertEqual(self.run_set(struct.pack('!4I', 16, 0xdeadbeef, 1, 0))[0]['ack']['class'], 'positive')

    def test_measured_rejections(self):
        for status, code in ((0, 9), (2, 2)):
            with self.subTest(status=status), self.assertRaises(config.WriteRejected) as caught:
                self.run_set(struct.pack('!4I', 16, 1, status, 0))
            self.assertEqual(caught.exception.outcome['ack']['observed_SDK_error'], code)
            self.assertEqual(len(caught.exception.camera.sent(0x110041)), 1)

    def test_unmeasured_or_incomplete_ACKs_are_uncertain_and_never_retried(self):
        cases = {'status3': struct.pack('!4I', 16, 0, 3, 0), 'size_word_0': struct.pack('!4I', 0, 1, 1, 0),
                 'fourth_dword': struct.pack('!4I', 16, 1, 1, 99), 'payload': struct.pack('!4I', 17, 1, 1, 99) + b'\x7f',
                 'payload_returned0': struct.pack('!4I', 24, 0, 1, 0) + bytes(8),
                 'truncated_eof': [struct.pack('!4I', 24, 0, 1, 0) + bytes(4), 'close'], 'eof': 'close',
                 'timeout': [3.0, POSITIVE]}
        for label, reply in cases.items():
            with self.subTest(label=label), self.assertRaises(config.WriteUncertain) as caught:
                self.run_set(reply, timeout=1)
            self.assertTrue(caught.exception.outcome['sent'])
            self.assertEqual(len(caught.exception.camera.sent(0x110041)), 1)

    def test_connection_failure_before_send_is_not_sent(self):
        with ConfigCamera({}) as camera:
            device = session()
            try:
                with patch.object(native.socket, 'create_connection', side_effect=OSError('down')):
                    with self.assertRaises(config.WriteNotSent):
                        config.set(device, 1041, 1, self.wire(), _allow_write=True)
            finally:
                device.close()
            self.assertEqual(camera.sent(0x110041), [])

    def test_ack_classifier_against_every_SDK_fixture(self):
        """positive -> the SDK returned TRUE; rejected -> FALSE with the same error."""
        checked = 0
        for path in sorted(FIXTURE_DIR.glob('test_*_sdk_contract_fixtures.json')):
            for case in json.loads(path.read_text(encoding='utf-8')).get('cases', []):
                received = case.get('received_hex', case.get('received_synthetic_fixture_hex'))
                if received is None and isinstance(case.get('peer_sent_event'), dict):
                    received = case['peer_sent_event'].get('sent_hex')
                if received is None or not case.get('request'):
                    continue
                completion = case.get('completion') or (case.get('peer_sent_event') or {}).get('delivery', 'frame')
                result = config.classify_ack(bytes.fromhex(received), 'frame' if completion == 'frame' else 'eof')
                with self.subTest(file=path.name, case=case.get('name', case.get('case'))):
                    if result['class'] == 'positive':
                        self.assertIs(case['SDK_bool'], True)
                    elif result['class'] == 'rejected':
                        self.assertIs(case['SDK_bool'], False)
                        self.assertEqual(result['observed_SDK_error'], case['SDK_error_if_false'])
                checked += 1
        self.assertGreater(checked, 30)

    def test_batch_set_stops_at_first_non_positive_and_validates_first(self):
        replies = iter([POSITIVE, struct.pack('!4I', 16, 0, 3, 0), POSITIVE])
        with ConfigCamera({0x110041: lambda body: next(replies)}) as camera:
            device = session()
            try:
                with self.assertRaises(config.InputPolicyError):
                    config.set_device_config(device, 1041, [(1, self.wire()), (2, b'short')], _allow_write=True)
                self.assertEqual(camera.sent(0x110041), [])
                result = config.set_device_config(device, 1041, [(1, self.wire()), (2, self.wire()), (3, self.wire())],
                                                  ack_timeout=2, _allow_write=True)
            finally:
                device.close()
        self.assertEqual(result['status_list'], ['ok', 'uncertain', 'not_sent'])
        self.assertEqual(len(camera.sent(0x110041)), 2)


class SdkWireMapTests(unittest.TestCase):
    """Consumes tools/config_sdk_capture.py output when present."""
    def setUp(self):
        if not WIRE_MAP.is_file():
            self.skipTest('test_config_sdk_wire_map.json not captured')
        self.data = json.loads(WIRE_MAP.read_text(encoding='utf-8'))
        sys.path.insert(0, str(HERE / 'tools'))
        try:
            import config_sdk_capture
        finally:
            sys.path.pop(0)
        self.capture = config_sdk_capture

    def captured(self, direction):
        return {case['sdk']: case for case in self.data.get('gets' if direction == 'GET' else 'sets', [])}

    def test_every_table_row_reproduces_the_SDK_requests(self):
        header = bytes(range(32)); checked = 0
        for direction in ('GET', 'SET'):
            cases = self.captured(direction)
            for (kind, sdk), e in config.COMMANDS.items():
                if kind != direction or config.SDK_CAPTURE not in e.evidence:
                    continue
                for label, channel in (('ch1_zero', 1), ('ch2_zero', 2)):
                    call = cases[sdk]['calls'][label]
                    self.assertEqual(len(call['packets']), 1)
                    want = call['packets'][0]
                    tail = self.capture.tail_of(cases[sdk]['calls'], label)
                    body = tail[4:] if direction == 'SET' and e.tail == config.TAIL_CHANNEL else tail if direction == 'SET' else b''
                    # Without a channel on the wire the SDK ignored lChannel: pass none.
                    selector = channel if e.tail == config.TAIL_CHANNEL or e.header_channel else None
                    packet = config.frame_request(header, e, selector, body)
                    with self.subTest(direction=direction, sdk=sdk, call=label):
                        self.assertEqual(packet[32:], tail)
                        self.assertEqual(len(packet), want['size'])
                        self.assertEqual('0x%x' % struct.unpack_from('!I', packet, 12)[0], want['command'])
                        self.assertEqual('0x%08x' % struct.unpack_from('!I', packet, 4)[0], want['family'])
                        expected = want['channel_be16'] if e.header_channel else struct.unpack_from('!H', header, 30)[0]
                        self.assertEqual(struct.unpack_from('!H', packet, 30)[0], expected)
                        if not e.header_channel:
                            self.assertEqual(want['channel_be16'], 0)
                    checked += 1
        self.assertGreater(checked, 100)

    def test_existing_serializers_match_the_SDK_patterned_and_zero_SET_inputs(self):
        """Pure ABI->wire serializers of the per-group modules vs this run's SDK capture."""
        import importlib
        capture = self.capture
        cases = self.captured('SET'); checked = 0
        for (kind, sdk), e in config.COMMANDS.items():
            if kind != 'SET' or not e.abi_group or sdk not in cases:
                continue
            case = cases[sdk]; size = case['first_non17_dwSize']
            module = GROUP_SERIALIZERS[e.abi_group]
            encode = getattr(importlib.import_module(f'localcamhub_app.cameras.hikvision.{module}'), 'encode_payload')
            for label, channel in (('ch1_zero', 1), ('ch1_pattern', 1), ('ch2_zero', 2)):
                abi_size = {1003: 7752, 1005: 508, 1041: 116, 1068: 152, 3202: 8, 3238: 68}[sdk]
                abi = capture.set_input(label, size, abi_size=abi_size)
                try:
                    wire = encode(abi) if module == 'camera_native_audio_input_set' else encode(abi, abi_size) if module != 'camera_native_audioout_volume_set' else encode(abi, capacity=abi_size)
                except ValueError:
                    continue  # strict local input policy: the patterned input is outside it
                want = {'tail_hex': capture.tail_of(case['calls'], label).hex()}
                with self.subTest(sdk=sdk, call=label):
                    produced = config.frame_request(bytes(32), e, channel, wire)[32:]
                    if (sdk, label) in KNOWN_SERIALIZER_DIVERGENCES:
                        # Documented in docs/integration/config.md: the SDK zeroes these reserved bytes.
                        tail = bytes.fromhex(want['tail_hex']); offset = 4 if e.tail == config.TAIL_CHANNEL else 0
                        differing = sorted(i - offset for i in range(len(tail)) if tail[i] != produced[i])
                        self.assertEqual(differing, KNOWN_SERIALIZER_DIVERGENCES[(sdk, label)])
                        self.assertTrue(all(tail[i + offset] == 0 for i in differing))
                    else:
                        self.assertEqual(produced.hex(), want['tail_hex'])
                checked += 1
        self.assertGreater(checked, 5)

    def test_reply_sizes_come_from_SDK_acceptance_or_repo_measurements(self):
        replies = {case['sdk']: case for case in self.data.get('replies', [])}
        for (kind, sdk), e in config.COMMANDS.items():
            if kind != 'GET' or not e.sizes or sdk not in replies:
                continue
            accepted = {item['size'] for item in replies[sdk].get('accepted', [])}
            with self.subTest(sdk=sdk):
                self.assertTrue(set(e.sizes) <= accepted or not accepted)


class NoVendorLibraryTests(unittest.TestCase):
    def test_modules_never_import_ctypes_sdk_or_control_paths(self):
        for name in ('camera_native_config.py', 'camera_native_remote_config.py', 'camera_native_config_table.py'):
            path = runtime_source(name)
            tree = ast.parse(path.read_text(encoding='utf-8'))
            modules = imports_in(tree)
            with self.subTest(module=name):
                self.assertFalse(modules & {'ctypes', 'sd_recordings', 'sd_recordings_sdk', 'camera_control', 'camera_native_settings'})
                self.assertNotIn('importlib', modules)

    def test_fresh_interpreter_loads_no_vendor_code(self):
        script = ('import json,sys\nfrom localcamhub_app.cameras.hikvision import camera_native_config,camera_native_remote_config\n'
                  'print("RESULT:"+json.dumps(sorted(name for name in (m.rsplit(".",1)[-1] for m in sys.modules) if name in ("ctypes","sd_recordings_sdk","sd_recordings","camera_control") or name.endswith("_set"))))')
        process = subprocess.run([sys.executable, '-c', script], cwd=str(HERE), capture_output=True, timeout=120)
        line = next((l for l in process.stdout.decode('utf-8', 'replace').splitlines() if l.startswith('RESULT:')), None)
        self.assertIsNotNone(line, process.stderr.decode('utf-8', 'replace')[-2000:])
        self.assertEqual(json.loads(line[7:]), [])


class NoReplyParity(unittest.TestCase):
    """No reply after the send -> the SDK error the original SDK reports (bench 2026-11-27)."""
    def test_closed_and_silent_connections_map_to_sdk_errors_9_and_10(self):
        from localcamhub_app.cameras.hikvision import camera_native as native
        from contextlib import contextmanager
        class Wire:
            def __init__(self, error): self.error = error
            def send(self, packet): pass
            def read(self, count): raise native.NativeNetworkError(self.error)
        class Session:
            def __init__(self, error): self.error = error
            @contextmanager
            def wire(self): yield Wire(self.error)
        for text, code in (('La telecamera ha chiuso il trasferimento SD: riprovare.', 9),
                           ('Lettura SD interrotta: riprovare.', 9),
                           ('Trasferimento SD in attesa della rete: riprovare.', 10)):
            from unittest import mock
            with mock.patch.object(config, 'build_request', return_value=b'x'):
                with self.assertRaises(config.NoReply) as caught:
                    config.get_config(Session(text), 2070, 1)
            self.assertEqual(caught.exception.sdk_error, code)
            self.assertIsInstance(caught.exception, native.NativeNetworkError)


if __name__ == '__main__':
    unittest.main()
