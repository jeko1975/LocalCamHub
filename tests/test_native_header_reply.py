# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Header-only replies and the pyEzvizApi PTZ frame against the original-SDK bench capture.

No SDK is loaded and no network is used: test_pyezvizapi_ptz_ack_fixtures.json was
recorded by tools/pyezvizapi_ptz_ack_capture.py on a loopback fake device.
"""
import json
from pathlib import Path
import struct
import unittest
from localcamhub_app.cameras.hikvision import camera_native as native
from localcamhub_app.cameras.hikvision import camera_native_header_reply as hr
from localcamhub_app.cameras.hikvision import camera_native_ptz as ptz

FIXTURE = json.loads((Path(__file__).resolve().parent / 'fixtures' / 'test_pyezvizapi_ptz_ack_fixtures.json').read_text(encoding='utf-8'))
# Tails pyEzvizApi PR #457 recorded from the vendor SDK driving a CS-C6N-R101 (PR text).
PR457_TAILS = {(1, 23, 0, 4): '000000010000001700000004', (1, 23, 1, 4): '00000001ffffffe800000004',
               (1, 24, 0, 4): '000000010000001800000004', (1, 24, 1, 4): '00000001ffffffe700000004'}
COLUMNS = {'ptz_start': 0x30203, 'ptz_stop': 0x30203, 'ability_8': 0x11000, 'get1040': 0x110040}
ABILITY_XML = b'<?xml version="1.0" encoding="UTF-8"?><AudioVideoCompressInfo version="2.0"></AudioVideoCompressInfo>'


class BytesWire:
    def __init__(self, data):
        self.data = data; self.offset = 0

    def read(self, count):
        if self.offset + count > len(self.data):
            raise native.NativeNetworkError('closed')
        chunk = self.data[self.offset:self.offset + count]; self.offset += count
        return chunk


def replies():
    for label, row in FIXTURE['reply_outcomes'].items():
        if row['reply_hex'] is None:
            continue
        raw = bytes.fromhex(row['reply_hex'])
        for column, command in COLUMNS.items():
            sent = raw
            if column == 'ability_8' and raw == struct.pack('!4I', 16, 1, 1, 0):
                sent = struct.pack('!4I', 16 + len(ABILITY_XML), 1, 1, 0) + ABILITY_XML  # as the capture sent
            yield label, column, command, hr.parse(sent), row[column]


class PtzFrameVersusPyEzvizApi(unittest.TestCase):
    def test_pr457_tails_equal_native_and_sdk(self):
        captured = {tuple(row['args']): row for row in FIXTURE['ptz_requests']}
        for args, tail in PR457_TAILS.items():
            channel, command, stop, speed = args
            number, body = ptz.move_payload(channel, command, bool(stop), speed)
            self.assertEqual((number, body.hex()), (0x30203, tail))
            request = captured[args]['requests']
            self.assertEqual(len(request), 1)
            self.assertEqual((request[0]['command'], request[0]['tail_hex'], request[0]['family'], request[0]['channel_30'], request[0]['size']),
                             (0x30203, tail, 0x63000000, 0, 44))

    def test_up_down_follow_the_same_layout(self):
        for row in FIXTURE['ptz_requests']:
            channel, command, stop, speed = row['args']
            self.assertEqual(row['requests'][0]['tail_hex'], ptz.move_payload(channel, command, bool(stop), speed)[1].hex())

    def test_signed_stop_is_ones_complement(self):
        for command in sorted(ptz.DIRECTIONS):
            self.assertEqual(~command, -(command + 1))
            self.assertEqual(ptz.move_payload(1, command, True, 4)[1][4:8], struct.pack('!i', -(command + 1)))

    def test_native_packet_header_matches_sdk_except_auth(self):
        session = native.Session.__new__(native.Session)
        session.local_ip = bytes((1, 0, 0, 127)); session.session_id = b'\1\2\3\4'; session.seed = 12345678; session.key = b'0123456789abcdef'
        packet = session.command(*ptz.move_payload(1, 23, True, 4))
        size, family, _, number = struct.unpack_from('!4I', packet)
        self.assertEqual((size, family, number, struct.unpack_from('!H', packet, 30)[0], packet[32:].hex()),
                         (44, 0x63000000, 0x30203, 0, PR457_TAILS[(1, 23, 1, 4)]))


class RepliesVersusSdk(unittest.TestCase):
    def test_sdk_outcome_reproduces_every_measured_reply(self):
        for label, column, command, reply, measured in replies():
            with self.subTest(label=label, column=column):
                self.assertEqual(hr.sdk_outcome(reply, command), (measured['ok'], measured['error']))

    def test_status_sweep_table_and_relogin(self):
        for status, row in FIXTURE['status_sweep'].items():
            for column, measured in row.items():
                with self.subTest(status=status, column=column):
                    self.assertEqual(measured['ok'], 0)
                    self.assertEqual(hr.SDK_ERRORS[int(status)], measured['error'])
                    self.assertEqual(measured['sent'] == 3, int(status) in hr.RELOGIN_STATUSES)
        self.assertEqual(set(hr.SDK_ERRORS), {int(s) for s in FIXTURE['status_sweep']})

    def test_classification_never_more_lenient_than_sdk(self):
        for label, column, command, reply, measured in replies():
            result = hr.classify(reply, word1=1, payload={'ability_8': True, 'get1040': 'required'}.get(column, False),
                                 body_size=116 if column == 'get1040' else None)
            with self.subTest(label=label, column=column, result=result['class']):
                if result['class'] == hr.POSITIVE:
                    self.assertEqual(measured['ok'], 1)
                if result['class'] == hr.REJECTED:
                    self.assertEqual((measured['ok'], measured['error']), (0, result['sdk_error']))

    def test_short_acks_are_uncertain_even_when_pyezvizapi_style(self):
        for size in (0, 8, 15):
            for status in (1, 151):
                result = hr.classify(hr.Reply(size, status, status, 0, b''))
                self.assertEqual(result['class'], hr.UNCERTAIN)
                self.assertEqual(result['sdk_error'], 43 if status == 1 else 151)

    def test_second_word_is_a_hint_not_a_decision(self):
        cases = {(151, 151): (hr.REJECTED, True), (1, 151): (hr.REJECTED, False), (14, 14): (hr.REJECTED, True),
                 (151, 1): (hr.POSITIVE, False), (0x77, 1): (hr.POSITIVE, False)}
        for (word1, status), (expected, hint) in cases.items():
            result = hr.classify(hr.Reply(16, word1, status, 0, b''))
            self.assertEqual((result['class'], result['pyezvizapi_rejection']), (expected, hint))
        self.assertEqual(hr.classify(hr.Reply(16, 151, 1, 0, b''), word1=1)['class'], hr.UNCERTAIN)
        self.assertTrue(hr.classify(hr.Reply(16, 151, 151, 0, b''))['sdk_relogin'])

    def test_october_stop_reply_is_a_measured_rejection(self):
        # docs/ptz-snapshot-audit.json: the first camera answered the stop with 0xe / 14 and
        # the original SDK reported error 11: the bench maps status 14 to 11 for every command.
        result = hr.classify(hr.Reply(16, 14, 14, 0, b''), word1=1)
        self.assertEqual((result['class'], result['sdk_error']), (hr.REJECTED, 11))

    def test_unmeasured_forms_stay_uncertain(self):
        for reply in (hr.Reply(16, 1, 1, 5, b''), hr.Reply(20, 1, 1, 0, b'\0' * 4), hr.Reply(16, 1, 4242, 0, b''),
                      hr.Reply(20, 1, 13, 0, b'abcd'), hr.Reply(16, 0, 1, 0, b'')):
            self.assertEqual(hr.classify(reply, word1=1)['class'], hr.UNCERTAIN, reply)


class Reading(unittest.TestCase):
    def test_read_reply_keeps_size_word(self):
        self.assertEqual(hr.read_reply(BytesWire(struct.pack('!4I', 0, 1, 1, 0))), hr.Reply(0, 1, 1, 0, b''))
        self.assertEqual(hr.read_reply(BytesWire(struct.pack('!4I', 8, 1, 1, 0))).size, 8)
        self.assertEqual(hr.read_reply(BytesWire(struct.pack('!4I', 20, 1, 1, 0) + b'abcd')).body, b'abcd')
        with self.assertRaises(native.NativeError):
            hr.read_reply(BytesWire(struct.pack('!4I', 16 + hr.MAX_BODY + 1, 1, 1, 0)))

    def test_frame_only_doubles_are_supported(self):
        class Double:
            def frame(self):
                return 1, 1, 0, b''
        self.assertEqual(hr.read_reply(Double()), hr.Reply(16, 1, 1, 0, b''))

    def test_wire_frame_accepts_size_zero_only_for_the_search_ack(self):
        # Applied 2026-11-27: Wire.frame folds size 0 into an empty frame only with
        # short_ack=True (Session.files) or for statuses 151/30/34; the SDK reports error 43.
        def wire(raw):
            value = native.Wire.__new__(native.Wire); value.read = BytesWire(raw).read; return value
        with self.assertRaises(native.NativeError):
            wire(struct.pack('!4I', 0, 1, 1, 0)).frame()
        self.assertEqual(wire(struct.pack('!4I', 0, 1, 1, 0)).frame(short_ack=True), (1, 1, 0, b''))
        self.assertEqual(wire(struct.pack('!4I', 0, 151, 151, 0)).frame(), (151, 151, 0, b''))
        self.assertEqual(hr.classify(hr.parse(struct.pack('!4I', 0, 1, 1, 0)))['class'], hr.UNCERTAIN)
        self.assertEqual(hr.classify(hr.parse(struct.pack('!4I', 0, 1, 1, 0)), short_ack=True)['class'], hr.POSITIVE)



SESSION_FIXTURE = json.loads((Path(__file__).resolve().parent / 'fixtures' / 'test_session_socket_sdk_fixtures.json').read_text(encoding='utf-8'))
SESSION_COMMANDS = {'get_time': 0x20500, 'ability8': 0x11000}


class AgainstSessionBench(unittest.TestCase):
    """Rows of tools/session_socket_bench.py ``short_replies`` (formerly checked against the
    duplicate camera_native_reply_header, merged here on 2026-11-27)."""
    def test_every_short_reply_row(self):
        rows = [(t, r) for t, rs in SESSION_FIXTURE['short_replies'].items() for r in rs]
        self.assertEqual(len(rows), 28)
        for target, row in rows:
            reply = hr.Reply(row['size_word'], row['word2'], row['status'], 0, b'')
            with self.subTest(target=target, row=row):
                self.assertEqual(hr.sdk_outcome(reply, SESSION_COMMANDS[target]), (int(row['ok']), row['error']))
                self.assertEqual(row['logins'] > 1, row['status'] in hr.RELOGIN_STATUSES)
                verdict = hr.classify(reply, payload='required' if target == 'get_time' else True)
                if verdict['class'] == hr.POSITIVE:
                    self.assertTrue(row['ok'])

    def test_relogin_statuses_match_session_v2_and_camera_native(self):
        from localcamhub_app.cameras.hikvision import camera_native_session_v2 as v2
        self.assertEqual(hr.RELOGIN_STATUSES, v2.RELOGIN_STATUSES); self.assertEqual(hr.RELOGIN_STATUSES, native.RELOGIN_STATUSES)

    def test_short_header_cannot_masquerade_as_rejection(self):
        for size in (0, 8, 15):
            reply = hr.Reply(size, 151 if size else 13, 13, 0, b'')
            self.assertEqual(hr.classify(reply)['sdk_error'], 43); self.assertIsNone(hr.rejection_code(reply))
        self.assertEqual(hr.rejection_code(hr.Reply(16, 0, 13, 0, b'')), 13)
        self.assertIsNone(hr.rejection_code(hr.Reply(16, 1, 1, 0, b'')))

    def test_measured_search_ack_only(self):
        reply = hr.Reply(0, 1, 1, 0, b'')
        self.assertEqual(hr.classify(reply, short_ack=True)['class'], hr.POSITIVE)
        self.assertEqual(hr.classify(reply)['class'], hr.UNCERTAIN)
        self.assertEqual(hr.classify(hr.Reply(8, 1, 1, 0, b''), short_ack=True)['class'], hr.UNCERTAIN)
        self.assertIn(0x111040, hr.SHORT_ACK_COMMANDS)

    def test_read_ack_follows_the_classifier(self):
        # camera_native.read_ack (PTZ and ability ACK paths) against every PTZ-bench reply.
        for label, column, command, reply, measured in replies():
            if column != 'ptz_start':
                continue
            raw = struct.pack('!4I', reply.size, reply.word1, reply.status, reply.returned) + reply.body
            with self.subTest(label=label):
                try:
                    native.read_ack(BytesWire(raw)); ok = 1
                except native.NativeError:
                    ok = 0
                self.assertEqual(ok, measured['ok'])


if __name__ == '__main__':
    unittest.main()
