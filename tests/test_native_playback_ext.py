# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Second part of the native playback family: SDK fixture comparison and loopback fakes.

test_playback_ext_sdk_fixtures.json was produced by tools/playback_ext_sdk_capture.py on a
loopback fake device with synthetic inputs only. The loopback tests below redirect the
client to 127.0.0.1 for the documentation-range host 192.0.2.55. No camera, no SDK, no DLL.
"""
import ast
from datetime import datetime, timezone
import json
from pathlib import Path
import socket
import struct
import sys
import threading
import unittest
import unittest.mock
from runtime_test_support import imports_in

ROOT = Path(__file__).resolve().parents[1]
FIXTURE_DIR = Path(__file__).resolve().parent / 'fixtures'
sys.path.insert(0, str(ROOT / 'tools'))
import playback_ext_sdk_capture as capture  # noqa: E402
from localcamhub_app.cameras.hikvision import camera_native as native  # noqa: E402
from localcamhub_app.cameras.hikvision import camera_native_playback as wire  # noqa: E402
from localcamhub_app.cameras.hikvision import camera_native_playback_ext as ext  # noqa: E402
from localcamhub_app.cameras.hikvision import camera_native_playback_session as playback  # noqa: E402
from test_native_playback_session import HOST, session  # noqa: E402

FIXTURE = FIXTURE_DIR / 'test_playback_ext_sdk_fixtures.json'
START = datetime(2026, 5, 4, 10, 0, 0)
END = datetime(2026, 5, 4, 10, 5, 0)
ACK = struct.pack('!4I', 16, 1, 1, 0)


def block(kind, payload=b''):
    return struct.pack('!2I', 8 + len(payload), kind) + payload


def words(value):
    return int(value.replace(tzinfo=timezone.utc).timestamp())


def results(entries):
    return ACK + block(25) + block(27, struct.pack('!I', len(entries)) + b''.join(entries)) + block(26)


class Device:
    """127.0.0.1 peer: ``replies`` maps wire command -> bytes (None closes the connection)."""
    def __init__(self, replies):
        self.replies = replies; self.packets = []; self.connections = 0; self.lock = threading.Lock()

    def __enter__(self):
        self.server = socket.socket(); self.server.bind(('127.0.0.1', 0)); self.server.listen(8); self.server.settimeout(.2)
        self.port = self.server.getsockname()[1]; self.running = True
        self.thread = threading.Thread(target=self._accept, daemon=True); self.thread.start()
        original = socket.create_connection

        def connect(address, timeout=None, *args, **kwargs):
            if tuple(address) != (HOST, 8000):
                raise AssertionError('unexpected destination')
            with self.lock:
                self.connections += 1
            return original(('127.0.0.1', self.port), timeout)
        self.patch = unittest.mock.patch.object(native.socket, 'create_connection', connect); self.patch.start()
        return self

    def __exit__(self, *exc):
        self.patch.stop(); self.running = False; self.server.close(); self.thread.join(5)

    def commands(self):
        with self.lock:
            return [struct.unpack_from('!I', p, 12)[0] for p in self.packets]

    def tails(self, command):
        with self.lock:
            return [p[32:] for p in self.packets if struct.unpack_from('!I', p, 12)[0] == command]

    def _accept(self):
        while self.running:
            try:
                conn, _ = self.server.accept()
            except socket.timeout:
                continue
            except OSError:
                return
            threading.Thread(target=self._serve, args=(conn,), daemon=True).start()

    @staticmethod
    def _exact(conn, count):
        data = bytearray()
        while len(data) < count:
            chunk = conn.recv(count - len(data))
            if not chunk:
                return None
            data.extend(chunk)
        return bytes(data)

    def _serve(self, conn):
        conn.settimeout(10)
        try:
            while True:
                head = self._exact(conn, 16)
                if head is None:
                    return
                size = struct.unpack_from('!I', head)[0]
                packet = head + (self._exact(conn, size - 16) or b'' if size > 16 else b'')
                command = struct.unpack_from('!I', packet, 12)[0]
                with self.lock:
                    self.packets.append(packet)
                reply = self.replies.get(command, b'')
                if reply is None:
                    return
                if reply:
                    conn.sendall(reply)
        except OSError:
            return
        finally:
            conn.close()


class FixtureTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.data = json.loads(FIXTURE.read_text(encoding='utf-8'))

    def test_fixture_is_synthetic_and_loopback_only(self):
        self.assertTrue(self.data['synthetic_only']); self.assertTrue(self.data['loopback_peer_only']); self.assertTrue(self.data['no_hardware_calls'])

    def test_every_captured_case_matches_native(self):
        self.assertEqual(capture.compare_data(self.data), [])

    def test_fixture_covers_the_new_apis(self):
        apis = {case['api'] for case in self.data['cases']}
        for api in ('NET_DVR_FindFile_V50', 'NET_DVR_FindFileByEvent', 'NET_DVR_FindFileByEvent_V40', 'NET_DVR_FindFileByEvent_V50',
                    'NET_DVR_FindPicture', 'NET_DVR_FindRecordLabel', 'NET_DVR_DelRecordLabel', 'NET_DVR_ModifyRecordLabel',
                    'NET_DVR_FindFile', 'NET_DVR_FindFileByCard', 'NET_DVR_SmartSearch', 'NET_DVR_LockFileByTime', 'NET_DVR_UnlockFileByTime',
                    'NET_DVR_LockStreamFileByTime', 'NET_DVR_UnlockStreamFileByTime', 'NET_DVR_LockFileByNameV40',
                    'NET_DVR_InquiryRecordTimeSpan', 'NET_DVR_PlayBackByName_V50', 'NET_DVR_PlayBackByTime_V50',
                    'NET_DVR_PlayBackReverseByName', 'NET_DVR_PlayBackReverseByName_V50', 'NET_DVR_PlayBackReverseByTime_V40'):
            self.assertIn(api, apis)

    def test_comparison_detects_changes(self):
        for name, index in (('findfilebyevent_v40_motion', 81), ('find_picture_fields_legacy', 11), ('lockfilebytime_ack', 66)):
            data = json.loads(json.dumps(self.data))
            case = next(c for c in data['cases'] if c['name'] == name)
            tail = bytearray.fromhex(case['requests'][0]['tail_hex']); tail[index] ^= 1; case['requests'][0]['tail_hex'] = tail.hex()
            with self.subTest(case=name):
                self.assertTrue(capture.compare_data(data))
        data = json.loads(json.dumps(self.data))
        case = next(c for c in data['cases'] if c['name'] == 'find_label_default')
        out = bytearray.fromhex(case['results'][0]['out_hex']); out[64] ^= 1; case['results'][0]['out_hex'] = out.hex()
        self.assertTrue(capture.compare_data(data))

    def test_new_insert_label_and_new_handle_are_not_reproducible(self):
        new = [c for c in self.data['cases'] if c['api'] == 'NET_DVR_PlayBackByTime_NEW']
        self.assertEqual(len(new), 2)
        self.assertTrue(all(c['requests'][0]['command'] == '0x3010c' for c in new))


class PureTests(unittest.TestCase):
    def test_pure_module_has_no_io(self):
        tree = ast.parse(Path(ext.__file__).read_text(encoding='utf-8'))
        imports = imports_in(tree)
        self.assertLessEqual(imports, {'calendar', 'datetime', 'struct', 'camera_native_playback'})

    def test_event_tail_shape(self):
        tail = ext.event_search_tail(0, START, END, utc_offset_minutes=60, channels=[1, 9, 64])
        self.assertEqual(len(tail), 336)
        self.assertEqual(struct.unpack_from('!HHIIhB', tail), (0, 0xFFFF, words(START) - 3600, words(END) - 3600, -60, 0xFF))
        self.assertEqual(tail[80:88], bytes([1, 1, 0, 0, 0, 0, 0, 0x80]))
        alarm = ext.event_search_tail(1, START, END, utc_offset_minutes=0, alarm_inputs=[128])
        self.assertEqual(alarm[95], 0x80)

    def test_event_refusals(self):
        for kwargs in ({'channels': [65]}, {'channels': [0]}, {'alarm_inputs': [1]}):
            with self.subTest(kwargs=kwargs), self.assertRaises(wire.PlaybackError):
                ext.event_search_tail(0, START, END, utc_offset_minutes=60, **kwargs)
        with self.assertRaises(wire.UnmeasuredWire):
            ext.event_search_tail(2, START, END, utc_offset_minutes=60)
        with self.assertRaises(wire.PlaybackError):
            ext.event_search_tail(0, START, END, utc_offset_minutes=60 * 20)
        with self.assertRaises(TypeError):
            ext.event_search_tail(0, START, END)  # the offset is never guessed

    def test_other_refusals(self):
        cases = [lambda: ext.picture_search_tail(1, START, END, card_number=b'x' * 41),
                 lambda: ext.label_search_tail(1, START, END, name=b'x' * 41),
                 lambda: ext.label_delete_tail([]), lambda: ext.label_delete_tail([b'a'] * 21), lambda: ext.label_delete_tail([b'']),
                 lambda: ext.label_modify_tail(b'x' * 65, b'n'),
                 lambda: ext.time_lock_tail(0, START, END), lambda: ext.time_lock_tail(1, END, START),
                 lambda: ext.stream_time_lock_tail(1, START, END, stream_id=b'x' * 33),
                 lambda: ext.smart_search_tail(1, START, END, cond_type=1), lambda: ext.smart_search_tail(1, START, END, motion_cells=[(64, 0)]),
                 lambda: ext.vod_v50_tail(1, START, END, file_index=1 << 24),
                 lambda: wire.search_tail(1, START, END, special_find_type=1),
                 lambda: ext.time_span_tail(0)]
        for index, call in enumerate(cases):
            with self.subTest(index=index), self.assertRaises(wire.PlaybackError):
                call()

    def test_reply_parsers_fail_closed(self):
        for parse, size in ((ext.parse_event_entry, 256), (ext.parse_picture_entry, 144), (ext.parse_label_entry, 148),
                            (ext.parse_legacy_entry, 44), (ext.parse_smart_entry, 112)):
            with self.subTest(parse=parse.__name__), self.assertRaises(wire.UnmeasuredReply):
                parse(bytes(size - 1))
        with self.assertRaises(wire.UnmeasuredReply):
            ext.parse_time_span(struct.pack('!I', 87) + bytes(84))
        stream = ext.entry_stream(ext.EVENT_SEARCH); stream.feed(25, b'')
        with self.assertRaises(wire.UnmeasuredReply):
            stream.feed(27, struct.pack('!I', 1) + bytes(80))


def event(major=0):
    return struct.pack('!HHII', major, 0xFFFF, words(START), words(END)) + bytes([5]) + bytes(31) + bytes(212)


class LoopbackTests(unittest.TestCase):
    def test_event_search(self):
        with Device({ext.EVENT_SEARCH: results([event()])}) as device:
            found = playback.find_events(session(), 0, START, END, utc_offset_minutes=60, channels=[1, 3])
        self.assertEqual(device.commands(), [ext.EVENT_SEARCH])
        self.assertEqual(device.tails(ext.EVENT_SEARCH), [ext.event_search_tail(0, START, END, utc_offset_minutes=60, channels=[1, 3])])
        self.assertEqual((found[0]['start'], found[0]['channels']), (START, [1, 3]))

    def test_picture_label_legacy_and_smart_searches(self):
        picture = b'p.jpg'.ljust(64, b'\0') + struct.pack('!II', words(START), 77) + bytes(72)
        label = b'lab'.ljust(40, b'\0') + struct.pack('!I', words(END)) + b'I' * 64 + bytes(40)
        legacy = b'a.mp4'.ljust(32, b'\0') + struct.pack('!3I', words(START), words(END), 99)
        smart = struct.pack('!6I6I', 2026, 5, 4, 10, 0, 1, 2026, 5, 4, 10, 0, 9) + bytes(64)
        with Device({ext.PICTURE_SEARCH: results([picture]), ext.LABEL_SEARCH: results([label]), wire.LEGACY_SEARCH: results([legacy]),
                     ext.SMART_SEARCH: results([smart])}) as device:
            pictures = playback.find_pictures(session(), 1, START, END)
            labels = playback.find_labels(session(), 1, START, END, name=b'lab')
            files = playback.find_files_legacy(session(), 1, START, END)
            by_card = playback.find_file_by_card(session(), 1, START, END, b'CARD')
            moments = playback.smart_search(session(), 1, START, END, motion_cells=[(0, 0)])
        self.assertEqual((pictures[0]['name'], pictures[0]['size']), (b'p.jpg', 77))
        self.assertEqual((labels[0]['name'], labels[0]['time'], labels[0]['identifier']), (b'lab', END, b'I' * 64))
        self.assertEqual([f['size'] for f in files + by_card], [99, 99])
        self.assertEqual(moments[0]['end'], datetime(2026, 5, 4, 10, 0, 9))
        self.assertEqual(device.commands(), [ext.PICTURE_SEARCH, ext.LABEL_SEARCH, wire.LEGACY_SEARCH, wire.LEGACY_SEARCH, ext.SMART_SEARCH])

    def test_search_refusal_is_not_hidden(self):
        with Device({ext.LABEL_SEARCH: struct.pack('!4I', 16, 1, 0, 0)}):
            with self.assertRaises(wire.SearchRefused):
                playback.find_labels(session(), 1, START, END)

    def test_time_span(self):
        body = struct.pack('!I6I6I', 88, 2026, 1, 2, 3, 4, 5, 2026, 6, 7, 8, 9, 10) + bytes([2]) + bytes(35)
        with Device({ext.TIME_SPAN: struct.pack('!4I', 104, 1, 1, 0) + body}) as device:
            span = playback.inquiry_record_time_span(session(), 2, record_type=2)
        self.assertEqual(span, {'begin': (2026, 1, 2, 3, 4, 5), 'end': (2026, 6, 7, 8, 9, 10), 'record_type': 2})
        self.assertEqual(device.tails(ext.TIME_SPAN), [ext.time_span_tail(2, record_type=2)])
        with Device({ext.TIME_SPAN: ACK}):
            with self.assertRaises(wire.UnmeasuredReply):
                playback.inquiry_record_time_span(session(), 2)

    def test_reverse_and_v50_playback_open_start_and_media(self):
        system = b'IMKH' + bytes(36)
        media = block(19, struct.pack('!4I', 0, 0, 0, len(system)) + system) + block(20, bytes(2048)) + block(21)
        ok = struct.pack('!4I', 16, 0x29000000, 1, 0)
        with Device({ext.REVERSE_BY_NAME: ok, ext.REVERSE_BY_TIME: ok, wire.OPEN_BY_TIME: ok, wire.START: media}) as device:
            seen = []
            for handle in (playback.play_back_reverse_by_name(session(), b'a.mp4', on_data=lambda k, d: seen.append(k)),
                           playback.play_back_reverse_by_time(session(), 1, START, END),
                           playback.play_back_by_time_v50(session(), 1, START, END, condition={'stream_type': 1})):
                handle.control(wire.PLAYSTART)
                self.assertEqual(handle.run(), 'complete')
        self.assertEqual(seen, [wire.SYSHEAD, wire.STREAMDATA])
        self.assertEqual(device.tails(ext.REVERSE_BY_NAME), [b'a.mp4'])
        self.assertEqual(device.tails(wire.OPEN_BY_TIME), [ext.vod_v50_tail(1, START, END, stream_type=1)])


class WriteTests(unittest.TestCase):
    CALLS = [('lock_file_by_time', (1, START, END)), ('unlock_file_by_time', (1, START, END)),
             ('lock_stream_file_by_time', (1, START, END)), ('unlock_stream_file_by_time', (1, START, END)),
             ('lock_file_by_name_v40', (b'a.mp4',)), ('delete_record_label', ([b'id'],)), ('modify_record_label', (b'id', b'name'))]

    def test_opt_in_is_checked_before_any_argument(self):
        with Device({}) as device:
            for name, args in self.CALLS:
                for value in (False, 1, None, 'yes'):
                    garbage = [object() for _ in args]  # invalid on purpose: the opt-in must fail first
                    with self.subTest(function=name, value=value), self.assertRaises(wire.WriteBlocked):
                        getattr(playback, name)(None, *garbage, _allow_write=value)
        self.assertEqual(device.connections, 0)

    def test_single_send_and_measured_acks(self):
        commands = {'lock_file_by_time': ext.LOCK_BY_TIME, 'unlock_file_by_time': ext.UNLOCK_BY_TIME,
                    'lock_stream_file_by_time': ext.LOCK_STREAM_BY_TIME, 'unlock_stream_file_by_time': ext.UNLOCK_STREAM_BY_TIME,
                    'lock_file_by_name_v40': wire.LOCK_BY_NAME, 'delete_record_label': ext.LABEL_DELETE, 'modify_record_label': ext.LABEL_MODIFY}
        for reply, outcome in ((ACK, True), (struct.pack('!4I', 16, 1, 2, 0), wire.WriteRejected), (struct.pack('!4I', 16, 1, 7, 0), wire.UnmeasuredReply)):
            for name, args in self.CALLS:
                with self.subTest(function=name, reply=reply.hex()), Device({commands[name]: reply}) as device:
                    if outcome is True:
                        self.assertTrue(getattr(playback, name)(session(), *args, _allow_write=True))
                    else:
                        with self.assertRaises(outcome):
                            getattr(playback, name)(session(), *args, _allow_write=True)
                    self.assertEqual(device.commands(), [commands[name]])

    def test_unlock_by_name_v40_uses_the_unlock_form(self):
        with Device({wire.UNLOCK_BY_NAME: ACK}) as device:
            playback.lock_file_by_name_v40(session(), b'a.mp4', False, _allow_write=True)
        self.assertEqual(device.tails(wire.UNLOCK_BY_NAME), [wire.lock_tail(b'a.mp4')])

    def test_still_unmeasured_names_refuse(self):
        for name in sorted(wire.WRITE_CLASS):
            with self.subTest(name=name):
                with self.assertRaises(wire.WriteBlocked):
                    wire.refuse(name)
                with self.assertRaises(wire.UnmeasuredWire):
                    wire.refuse(name, _allow_write=True)


if __name__ == '__main__':
    unittest.main()
