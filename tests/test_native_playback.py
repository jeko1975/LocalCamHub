# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Pure tests of camera_native_playback: serializers, parsers, guards. No I/O, no SDK."""
import ast
from datetime import datetime, timedelta, timezone
from pathlib import Path
import struct
import unittest

import camera_native as native
import camera_native_download_name as by_name
import camera_native_playback as wire

START = datetime(2026, 5, 4, 10, 0, 0)
END = datetime(2026, 5, 4, 10, 5, 0)


def entry(name=b'a.mp4', start=START, end=END, size=4096, extra=bytes(36)):
    words = lambda v: int(v.replace(tzinfo=timezone.utc).timestamp())  # noqa: E731
    return name.ljust(32, b'\0') + struct.pack('!3I', words(start), words(end), size) + extra


class SearchSerializerTests(unittest.TestCase):
    def test_default_tail_equals_the_production_search(self):
        production = struct.pack('!9I', 7, 255, 255, 0, 0, 0, 0, 0, 0) + native.packed_time(START) + native.packed_time(END) + bytes(64)
        self.assertEqual(wire.search_tail(7, START, END), production)

    def test_condition_fields_land_where_the_sdk_puts_them(self):
        tail = wire.search_tail(1, START, END, file_type=6, lock_state=0, card_number=b'C' * 20, quick_search=1, stream_type=2)
        self.assertEqual(struct.unpack_from('!4I', tail), (1, 6, 0, 1)); self.assertEqual(tail[16:36], b'C' * 20)
        self.assertEqual(tail[36:60], native.packed_time(START)); self.assertEqual(tail[60:84], native.packed_time(END))
        self.assertEqual((tail[86], tail[116]), (1, 2)); self.assertEqual(len(tail), 148)

    def test_invalid_conditions(self):
        bad = [dict(channel=0), dict(channel=65), dict(channel=True), dict(end=START), dict(start=START.replace(tzinfo=timezone.utc)),
               dict(start=START.replace(microsecond=1)), dict(card_number=b'x' * 21), dict(card_number='abc'), dict(card_number=b'a\0b'),
               dict(quick_search=256), dict(stream_type=-1), dict(file_type=1.0)]
        for case in bad:
            args = dict(channel=1, start=START, end=END); args.update(case)
            with self.subTest(case=case), self.assertRaises(wire.PlaybackError):
                wire.search_tail(args.pop('channel'), args.pop('start'), args.pop('end'), **args)

    def test_legacy_tail(self):
        tail = wire.legacy_search_tail(1, START, END)
        self.assertEqual(tail, struct.pack('!2I', 1, 255) + bytes(24) + native.packed_time(START) + native.packed_time(END))


class SearchReplyTests(unittest.TestCase):
    def test_ack_forms(self):
        self.assertTrue(wire.parse_search_ack(struct.pack('!4I', 0, 1, 1, 0)))
        self.assertTrue(wire.parse_search_ack(struct.pack('!4I', 16, 1, 1, 0)))
        for header, body in ((struct.pack('!4I', 16, 1, 0, 0), b''), (struct.pack('!4I', 16, 2, 1, 0), b''), (struct.pack('!4I', 20, 1, 1, 0), b'x')):
            with self.subTest(header=header), self.assertRaises(wire.SearchRefused):
                wire.parse_search_ack(header, body)
        with self.assertRaises(wire.UnmeasuredReply):
            wire.parse_search_ack(b'short')

    def test_entry_fields_follow_the_sdk_decoding(self):
        extra = bytes(range(0x41, 0x41 + 36))
        item = wire.parse_entry(entry(b'ch01_0001.mp4', START, END, 0x12345, extra))
        self.assertEqual((item['name'], item['start'], item['end'], item['size']), (b'ch01_0001.mp4', START, END, 0x12345))
        self.assertEqual(item['card'], extra[:32]); self.assertEqual(item['locked'], 0x61)
        self.assertEqual((item['unmapped_byte'], item['quick_search'], item['stream_type']), (0x62, 0x63, 0x64))
        self.assertNotIn('file_type', item)

    def test_bad_entries(self):
        for raw in (entry()[:79], bytes(80), entry(start=END, end=START), b'x' * 81):
            with self.subTest(raw=raw[:8]), self.assertRaises(wire.UnmeasuredReply):
                wire.parse_entry(raw)

    def test_stream_state_machine(self):
        s = wire.SearchStream()
        self.assertEqual(s.feed(25, b''), [])
        self.assertEqual(len(s.feed(27, struct.pack('!I', 2) + entry() + entry(b'b.mp4'))), 2)
        self.assertEqual(s.feed(26, b''), []); self.assertTrue(s.done)
        with self.assertRaises(wire.UnmeasuredReply):
            s.feed(26, b'')
        for blocks in ([(27, struct.pack('!I', 1) + entry())], [(25, b'x')], [(25, b''), (27, struct.pack('!I', 2) + entry())],
                       [(25, b''), (27, struct.pack('!I', 0))], [(25, b''), (28, b'')], [(26, b'')]):
            s = wire.SearchStream()
            with self.subTest(blocks=[k for k, _ in blocks]), self.assertRaises(wire.UnmeasuredReply):
                for kind, payload in blocks:
                    s.feed(kind, payload)

    def test_search_size_limit(self):
        s = wire.SearchStream(); s.feed(25, b''); s.bytes = wire.MAX_SEARCH_BYTES
        with self.assertRaises(wire.PlaybackError):
            s.feed(27, struct.pack('!I', 1) + entry())


class OpenSerializerTests(unittest.TestCase):
    def test_download_tail_equals_the_production_download(self):
        production = struct.pack('!I', 3) + native.packed_time(START) + native.packed_time(END) + b'\0\1\0\0' + bytes(8)
        self.assertEqual(wire.open_by_time_tail(3, START, END), production)

    def test_playback_flag_and_stream_type(self):
        tail = wire.open_by_time_tail(3, START, END, download=False, stream_type=2)
        self.assertEqual(tail[52:56], bytes(4)); self.assertEqual(tail[60:64], b'\2\0\0\0')
        with self.assertRaises(wire.PlaybackError):
            wire.open_by_time_tail(3, START, END, download=1)

    def test_by_name_tail_reuses_the_production_serializer(self):
        self.assertEqual(wire.open_by_name_tail(b'ch01_0001.mp4'), by_name.request(b'ch01_0001.mp4')[1])
        for bad in (b'', b'../x', 'a.mp4', b'x' * 33):
            with self.subTest(bad=bad), self.assertRaises(wire.PlaybackError):
                wire.open_by_name_tail(bad)

    def test_open_ack_profiles(self):
        self.assertTrue(wire.parse_open_ack(struct.pack('!4I', 16, 0x29000000, 1, 0)))
        with self.assertRaises(wire.DeviceBusy):
            wire.parse_open_ack(struct.pack('!4I', 44, 0x3a000000, 18, 0) + bytes(24) + struct.pack('!I', 40))
        for frame in (struct.pack('!4I', 44, 0x3a000000, 18, 0) + bytes(24) + struct.pack('!I', 41), struct.pack('!4I', 16, 0x29000000, 0, 0),
                      struct.pack('!4I', 16, 0x29000000, 1, 5), struct.pack('!4I', 20, 0x29000000, 1, 0) + bytes(4), b''):
            with self.subTest(frame=frame.hex()), self.assertRaises(wire.UnmeasuredReply):
                wire.parse_open_ack(frame)


class MediaStreamTests(unittest.TestCase):
    header = struct.pack('!4I', 0, 0, 0, 40) + b'IMKH' + bytes(36)

    def test_header_data_end(self):
        s = wire.MediaStream()
        self.assertEqual(s.feed(19, self.header), (wire.SYSHEAD, b'IMKH' + bytes(36)))
        self.assertEqual(s.feed(20, b'x' * 2000), (wire.STREAMDATA, b'x' * 2000))
        self.assertIsNone(s.feed(21, b'')); self.assertEqual(s.bytes, 2040)

    def test_refused_sequences(self):
        for blocks in ([(20, b'x')], [(19, self.header), (19, self.header)], [(19, self.header), (21, b'')],
                       [(19, self.header), (20, b'x' * 2000), (21, b'x')], [(19, b'IMKH' + bytes(36))],
                       [(19, struct.pack('!4I', 0, 0, 0, 41) + b'IMKH' + bytes(36))], [(19, self.header), (22, b'')]):
            s = wire.MediaStream()
            with self.subTest(blocks=[k for k, _ in blocks]), self.assertRaises(wire.UnmeasuredReply):
                for kind, payload in blocks:
                    s.feed(kind, payload)


class ControlTests(unittest.TestCase):
    def test_captured_control_sequences(self):
        t = datetime(2026, 5, 4, 10, 2, 0)
        self.assertEqual(wire.control_request(wire.PLAYSTART), [(wire.START, bytes(4))])
        self.assertEqual(wire.control_request(wire.PLAYPAUSE), [(wire.PAUSE_WIRE, bytes(4))])
        self.assertEqual(wire.control_request(wire.PLAYRESTART), [(wire.RESTART_WIRE, bytes(4))])
        self.assertEqual(wire.control_request(wire.PLAYSETTIME, t), [(wire.PAUSE_WIRE, bytes(4)), (wire.SETTIME_WIRE, native.packed_time(t)), (wire.RESTART_WIRE, bytes(4))])
        self.assertEqual(wire.control_request(wire.PLAYSETPOS, 50, by_name=True), [(wire.PAUSE_WIRE, bytes(4)), (wire.SETPOS_WIRE, struct.pack('!I', 50)), (wire.RESTART_WIRE, bytes(4))])
        self.assertEqual(wire.control_request(wire.SETSPEED, 512), [(wire.SETSPEED_WIRE, struct.pack('!I', 512))])
        for code in (wire.PLAYGETPOS, wire.PLAY_KEEPALIVE, wire.PLAYSTOP):
            self.assertEqual(wire.control_request(code), [])

    def test_refusals(self):
        for code in wire.RENDERER_CONTROLS:
            with self.subTest(code=code), self.assertRaises(wire.RendererOnly):
                wire.control_request(code)
        for code in wire.CONTROL_CODES - wire.WIRE_CONTROLS - wire.RENDERER_CONTROLS - wire.LOCAL_CONTROLS:
            with self.subTest(code=code), self.assertRaises(wire.UnmeasuredWire):
                wire.control_request(code, 1)
        for code, value, kw in ((wire.PLAYSETPOS, 50, {}), (wire.PLAYSETTIME, START, {'by_name': True}), (wire.PLAYSTART, 1, {})):
            with self.subTest(code=code), self.assertRaises(wire.UnmeasuredWire):
                wire.control_request(code, value, **kw)
        for code, value in ((99, None), (wire.PLAYSETPOS, 101), (wire.SETSPEED, 255), (wire.PLAYPAUSE, 1), (-1, None)):
            with self.subTest(code=code, value=value), self.assertRaises(wire.PlaybackError):
                wire.control_request(code, value, by_name=True)


class WriteSerializerTests(unittest.TestCase):
    def test_lock_and_index_tails(self):
        self.assertEqual(wire.lock_tail(b'ch01_0001.mp4'), b'ch01_0001.mp4'.ljust(548, b'\0'))
        self.assertEqual(wire.lock_tail(b'A' * 31)[31:], bytes(517))
        self.assertEqual(wire.update_index_tail(2), b'\0\0\0\2')
        for bad in (b'A' * 32, b'', b'a/b', 'x'):
            with self.subTest(bad=bad), self.assertRaises(wire.PlaybackError):
                wire.lock_tail(bad)
        with self.assertRaises(wire.PlaybackError):
            wire.update_index_tail(0)

    def test_write_ack(self):
        self.assertTrue(wire.parse_write_ack(struct.pack('!4I', 16, 1, 1, 0)))
        for status in (0, 2):
            with self.assertRaises(wire.WriteRejected) as caught:
                wire.parse_write_ack(struct.pack('!4I', 16, 1, status, 0))
            self.assertEqual(caught.exception.status, status)
        for frame in (struct.pack('!4I', 16, 1, 3, 0), struct.pack('!4I', 0, 1, 1, 0), struct.pack('!4I', 16, 1, 1, 7), b''):
            with self.subTest(frame=frame.hex()), self.assertRaises(wire.UnmeasuredReply):
                wire.parse_write_ack(frame)

    def test_refuse_checks_opt_in_first(self):
        for name in wire.WRITE_CLASS:
            with self.subTest(name=name):
                for allow in (False, 1, 'yes', None):
                    with self.assertRaises(wire.WriteBlocked):
                        wire.refuse(name, _allow_write=allow)
                with self.assertRaises(wire.UnmeasuredWire):
                    wire.refuse(name, _allow_write=True)
        for name in wire.UNMEASURED_READS:
            with self.subTest(name=name), self.assertRaises(wire.UnmeasuredWire):
                wire.refuse(name)
        with self.assertRaises(wire.PlaybackError):
            wire.refuse('NET_DVR_FindFile_V40')
        self.assertFalse(wire.WRITE_CLASS & wire.UNMEASURED_READS)


class PurityTests(unittest.TestCase):
    def test_modules_load_no_sdk_and_pure_module_has_no_io(self):
        for module, allowed in (('camera_native_playback.py', {'datetime', 'struct', 'camera_native_download_name'}),
                                ('camera_native_playback_session.py', {'contextlib', 'pathlib', 'threading', 'time', 'camera_native', 'camera_native_playback',
                                                       'camera_native_playback_ext'}),
                                ('camera_native_playback_ext.py', {'calendar', 'datetime', 'struct', 'camera_native_playback'})):
            tree = ast.parse((Path(__file__).resolve().parents[1] / module).read_text(encoding='utf-8'))
            imports = {a.name for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names}
            imports |= {n.module for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)}
            with self.subTest(module=module):
                self.assertLessEqual(imports, allowed)


if __name__ == '__main__':
    unittest.main()
