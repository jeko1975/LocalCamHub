# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Pure SET1005 serializer/ACK tests; no socket, SDK or camera access.

If tools/recordcfg_sdk_capture.py has produced the original-SDK fixture file
test_recordcfg_sdk_contract_fixtures.json, the comparison test runs against
it; until then it is skipped and the serializer stays "not compared with SDK".
"""
import json
from pathlib import Path
import random
import struct
import unittest
from localcamhub_app.cameras.hikvision import camera_native_recordcfg_contract as contract
from localcamhub_app.cameras.hikvision import camera_native_recordcfg_set as target
from localcamhub_app.cameras.hikvision import camera_native_recordcfg_v30 as reader

FIXTURES = Path(__file__).resolve().parent / 'fixtures' / 'test_recordcfg_sdk_contract_fixtures.json'
HEADER = bytes(range(32))


def wire(seed=1, *, alias=False, reserved=False):
    """Synthetic GET1004 wire bytes; values are arbitrary, never camera data."""
    rng = random.Random(seed);raw = bytearray(508)
    struct.pack_into('!I', raw, 0, 508);struct.pack_into('!I', raw, 4, rng.choice((0, 1)))
    for day in range(7):
        struct.pack_into('!H', raw, 8 + day * 4, rng.choice((0, 1)));raw[10 + day * 4] = rng.choice((0, 1, 3, 6))
        for slot in range(8):
            pos = 36 + (day * 8 + slot) * 8
            raw[pos:pos + 5] = bytes((slot * 3, 0, slot * 3 + 2, 30, rng.choice((0, 1, 2, 3, 6))))
    struct.pack_into('!III', raw, 484, rng.randrange(7), rng.randrange(8), rng.choice((0, 7, 0xffffffff)))
    raw[496:500] = bytes((0, rng.choice((0, 1)), rng.choice((0, 1, 2)), 0))
    struct.pack_into('!H', raw, 500, rng.choice((0, 48, 0xffff)));raw[502:507] = bytes((0, 0, 0, 0, 0))
    if alias:
        raw[10] = 9;raw[40] = 9
    if reserved:
        raw[11] = 155;raw[41:44] = b'XYZ';raw[507] = 200
    return bytes(raw)


class SerializerTests(unittest.TestCase):
    def test_exact_round_trip_preserves_every_wire_byte(self):
        for seed in range(20):
            for raw in (wire(seed), wire(seed, alias=True, reserved=True)):
                self.assertEqual(target.encode_payload(target.wire_to_abi(raw)), raw)

    def test_serializer_inverts_the_measured_GET_byte_order(self):
        # Without reserved bytes or aliases, the measured SDK GET view is the ABI.
        for seed in range(20):
            raw = wire(seed)
            self.assertEqual(target.encode_payload(reader.sdk_view(raw)), raw)
            self.assertEqual(target.wire_to_abi(raw), reader.sdk_view(raw))

    def test_SDK_view_normalization_is_not_silently_inverted(self):
        raw = wire(3, alias=True, reserved=True)
        body = target.encode_payload(reader.sdk_view(raw))
        self.assertEqual(body[10], 6);self.assertEqual(body[11], 0);self.assertEqual(body[507], 0)
        self.assertFalse(target.verification_scope()['SDK_compared'])

    def test_request_framing_follows_other_channel_tailed_SETs(self):
        raw = wire(4)
        for channel in (1, 2, 64):
            packet = target.encode_request(HEADER, channel, target.wire_to_abi(raw))
            self.assertEqual(len(packet), 544)
            self.assertEqual(struct.unpack_from('!4I', packet), (544, 0x63000002, struct.unpack_from('!I', HEADER, 8)[0], 0x110021))
            self.assertEqual(packet[16:30], HEADER[16:30])
            self.assertEqual(struct.unpack_from('!H', packet, 30)[0], channel)
            self.assertEqual(packet[32:36], struct.pack('!I', channel));self.assertEqual(packet[36:], raw)

    def test_unmeasured_sizes_and_carriers_are_local_policy(self):
        abi = target.wire_to_abi(wire(5))
        for declared, capacity in ((507, 508), (509, 508), (508, 507), (0, 508)):
            bad = bytearray(abi);struct.pack_into('<I', bad, 0, declared)
            with self.subTest(declared=declared, capacity=capacity), self.assertRaises(target.InputPolicyError) as caught:
                target.encode_payload(bytes(bad), capacity)
            self.assertFalse(hasattr(caught.exception, 'observed_SDK_error'))
        for value in (bytearray(abi), abi[:-1], abi + b'\0', None):
            with self.assertRaises(target.InputPolicyError):target.encode_payload(value)
        for header, channel in ((bytes(31), 1), (HEADER, 0), (HEADER, 65), (HEADER, True), (bytearray(HEADER), 1)):
            with self.assertRaises(target.InputPolicyError):target.encode_request(header, channel, abi)
        with self.assertRaises(target.InputPolicyError):target.wire_to_abi(abi)


class CompletionTests(unittest.TestCase):
    def test_four_forms_by_analogy(self):
        cases = {struct.pack('!4I', 16, 0, 1, 0): (True, None), struct.pack('!4I', 17, 0, 1, 99) + b'\x7f': (True, None),
                 struct.pack('!4I', 16, 0, 0, 0): (False, 9), struct.pack('!4I', 16, 0, 2, 0): (False, 2)}
        for frame, (ok, error) in cases.items():
            result = contract.normalize_completion(frame)
            self.assertEqual((result['accepted'], result['analogous_SDK_error_if_false']), (ok, error))
            self.assertFalse(result['SDK_compared_for_SET1005']);self.assertFalse(result['physical_application_verified'])

    def test_second_word_is_opaque(self):
        for word in (0, 1, 0x12345678, 0xffffffff):
            self.assertTrue(contract.normalize_completion(struct.pack('!4I', 16, word, 1, 0))['accepted'])

    def test_everything_else_is_uncertain(self):
        for frame, completion in ((b'', 'frame'), (b'', 'eof'), (struct.pack('!4I', 16, 0, 1, 0), 'eof'),
                                  (struct.pack('!4I', 16, 0, 3, 0), 'frame'), (struct.pack('!4I', 17, 0, 1, 0), 'frame'),
                                  (struct.pack('!4I', 17, 0, 1, 99) + b'\x80', 'frame'),
                                  (struct.pack('!4I', 20, 0, 1, 0) + bytes(4), 'frame'),
                                  (struct.pack('!4I', 0, 0, 1, 0), 'frame'), (bytearray(16), 'frame')):
            with self.subTest(frame=bytes(frame).hex(), completion=completion), self.assertRaises(contract.UnobservedCompletion):
                contract.normalize_completion(frame, completion)


@unittest.skipUnless(FIXTURES.exists(), 'Original-SDK SET1005 fixtures not captured yet (tools/recordcfg_sdk_capture.py).')
class CapturedSDKFixtureTests(unittest.TestCase):
    """Original-SDK SET1005 requests captured on a loopback peer (2026-11-27).

    The auth word and header bytes 16:30 come from the bench's SDK login variant and
    are not compared. ``encode_payload_sdk`` must equal the SDK body byte for byte;
    ``encode_payload`` (used by apply) may differ only in the type-6 alias and the
    reserved bytes, which it deliberately preserves for exact restoration."""
    def test_serializer_and_ACKs_match_captured_SDK(self):
        if not FIXTURES.is_file():
            self.skipTest('SDK SET1005 fixture not captured')
        data = json.loads(FIXTURES.read_text(encoding='utf-8'))
        self.assertEqual(data['SDK_command'], 1005)
        allowed = set(target.TYPE_OFFSETS) | set(target.RESERVED_OFFSETS)
        compared = 0
        for case in data['cases']:
            with self.subTest(case=case['name']):
                abi = bytes.fromhex(case['input_hex']); expected = case['request']
                if expected is None or case['capacity'] != target.SIZE:
                    # SDK refused (dwSize != 508) or accepted an unmeasured capacity:
                    # native refuses both locally before any send.
                    with self.assertRaises(target.InputPolicyError):
                        target.encode_request(HEADER, case['channel'], abi, case['capacity'])
                    continue
                tail = bytes.fromhex(expected['tail_hex'])
                self.assertEqual(tail[:4], struct.pack('!I', case['channel']))
                self.assertEqual(target.encode_payload_sdk(abi).hex(), tail[4:].hex())
                packet = target.encode_request(HEADER, case['channel'], abi, case['capacity'])
                self.assertEqual(len(packet), expected['request_bytes'])
                self.assertEqual(hex(struct.unpack_from('!I', packet, 4)[0]), expected['family'])
                self.assertEqual(hex(struct.unpack_from('!I', packet, 12)[0]), expected['command'])
                self.assertEqual(struct.unpack_from('!H', packet, 30)[0], expected['header_channel_BE16'])
                differing = {i for i in range(target.SIZE) if packet[36 + i] != tail[4 + i]}
                self.assertLessEqual(differing, allowed)
                compared += 1
                if case['completion'] == 'frame':
                    try:
                        result = contract.normalize_completion(bytes.fromhex(case['received_hex']))
                        self.assertEqual(result['accepted'], case['SDK_bool'])
                    except contract.UnobservedCompletion:
                        pass  # unmeasured form stays uncertain: never a false success
        self.assertGreaterEqual(compared, 15)


if __name__ == '__main__':
    unittest.main()
