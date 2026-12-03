# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Loopback TCP fake-peer tests of camera_native_playback_session.

The fake device listens on 127.0.0.1 only; the client is redirected to it solely for
the documentation-range host 192.0.2.55:8000. No camera, no SDK, no DLL.
"""
from datetime import datetime, timedelta, timezone
import socket
import struct
import tempfile
import threading
import time
import unittest
import unittest.mock
from pathlib import Path

from localcamhub_app.cameras.hikvision import camera_native as native
from localcamhub_app.cameras.hikvision import camera_native_playback as wire
from localcamhub_app.cameras.hikvision import camera_native_playback_session as playback
from localcamhub_app.cameras.hikvision.camera_native_auth import auth_word

HOST = '192.0.2.55'
SESSION_ID, SEED, KEY = b'\1\2\3\4', 12345678, b'0123456789abcdef'
SYSTEM = b'IMKH' + bytes(36)
START = datetime(2026, 5, 4, 10, 0, 0)
END = datetime(2026, 5, 4, 10, 5, 0)


def frame(family, status, body=b'', command=0):
    return struct.pack('!4I', 16 + len(body), family, status, command) + body


def block(kind, payload=b''):
    return struct.pack('!2I', 8 + len(payload), kind) + payload


def words(value):
    return int(value.replace(tzinfo=timezone.utc).timestamp())


def entry(name, start, end, size, extra=bytes(36)):
    return name.ljust(32, b'\0') + struct.pack('!3I', words(start), words(end), size) + extra


def session(stop=None):
    value = native.Session({'host': HOST, 'username': 'synthetic', 'password': 'synthetic-only'}, stop=stop)
    value.session_id, value.key, value.seed, value.local_ip = SESSION_ID, KEY, SEED, b'\x63\0\x02\xc0'
    return value


class FakeCamera:
    """Synthetic device on 127.0.0.1. Records every packet; never forwards anything."""
    def __init__(self, *, entries=(), search='ok', open_reply='ok', media=b'', media_mode='eof',
                 chunk=4096, pace=0.0, write_reply=struct.pack('!4I', 16, 1, 1, 0)):
        self.write_reply = write_reply
        self.entries, self.search, self.open_reply = list(entries), search, open_reply
        self.media, self.media_mode, self.chunk, self.pace = media, media_mode, chunk, pace
        self.packets = []; self.connections = 0; self.closed_by_client = threading.Event()
        self.lock = threading.Lock(); self.errors = []

    def __enter__(self):
        self.server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.server.bind(('127.0.0.1', 0)); self.server.listen(8); self.server.settimeout(.2)
        self.port = self.server.getsockname()[1]; self.running = True
        self.thread = threading.Thread(target=self._accept, daemon=True); self.thread.start()
        original = socket.create_connection

        def connect(address, timeout=None, *args, **kwargs):
            if tuple(address) != (HOST, 8000):
                raise AssertionError('Synthetic device refuses an unexpected destination.')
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

    def packet(self, command):
        with self.lock:
            return [p for p in self.packets if struct.unpack_from('!I', p, 12)[0] == command]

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
        media = None
        try:
            conn.settimeout(20)
            while True:
                head = self._exact(conn, 16)
                if head is None:
                    self.closed_by_client.set(); return
                size = struct.unpack_from('!I', head)[0]
                packet = head + (self._exact(conn, size - 16) if size > 16 else b'')
                command = struct.unpack_from('!I', packet, 12)[0]
                with self.lock:
                    self.packets.append(packet)
                if command == wire.SEARCH:
                    if not self._search(conn):
                        return
                elif command in (wire.OPEN_BY_TIME, wire.OPEN_BY_NAME):
                    conn.sendall({'ok': frame(0x29000000, 1), 'busy': frame(0x3a000000, 18, bytes(24) + struct.pack('!I', 40)),
                                  'denied': frame(0x3a000000, 18, bytes(24) + struct.pack('!I', 41)),
                                  'odd': frame(0x29000000, 1, b'\0' * 4)}[self.open_reply])
                elif command == wire.START:
                    media = threading.Thread(target=self._media, args=(conn,), daemon=True); media.start()
                elif command in (wire.KEEPALIVE, wire.PAUSE_WIRE, wire.RESTART_WIRE, wire.SETPOS_WIRE,
                                 wire.SETTIME_WIRE, wire.SETSPEED_WIRE):
                    pass  # the SDK bench got no reply to these; none is sent here either
                elif command in (wire.LOCK_BY_NAME, wire.UNLOCK_BY_NAME, wire.UPDATE_INDEX):
                    if self.write_reply is None:
                        return
                    conn.sendall(self.write_reply)
                else:
                    raise AssertionError('unexpected command %x' % command)
        except OSError:
            self.closed_by_client.set()
        except Exception as error:
            self.errors.append(repr(error))
        finally:
            if media is not None:
                media.join(10)
            conn.close()

    def _search(self, conn):
        if self.search == 'refused':
            conn.sendall(frame(1, 0)); return True
        conn.sendall(struct.pack('!4I', 0, 1, 1, 0) + block(25))
        body = struct.pack('!I', len(self.entries)) + b''.join(self.entries)
        if self.search == 'truncated':
            conn.sendall(block(27, body)[:30]); return False
        if self.search == 'unknown':
            conn.sendall(block(99)); return True
        if self.search == 'eof':
            return False
        if self.entries:
            conn.sendall(block(27, body))
        conn.sendall(block(26)); return True

    def _media(self, conn):
        try:
            if self.media_mode == 'bad_header':
                conn.sendall(block(19, SYSTEM)); return
            if self.media_mode == 'data_first':
                conn.sendall(block(20, b'x' * 2048)); return
            conn.sendall(block(19, struct.pack('!4I', 0, 0, 0, len(SYSTEM)) + SYSTEM))
            if self.media_mode == 'stall':
                return
            for offset in range(0, len(self.media), self.chunk):
                conn.sendall(block(20, self.media[offset:offset + self.chunk]))
                if self.pace:
                    time.sleep(self.pace)
            if self.media_mode == 'truncated':
                conn.sendall(block(20, b'y' * 100)[:50]); conn.shutdown(socket.SHUT_WR); return
            if self.media_mode == 'no_end':
                conn.shutdown(socket.SHUT_WR); return
            conn.sendall(block(21))
        except OSError:
            pass


class SearchTests(unittest.TestCase):
    def test_search_sends_measured_tail_once_and_parses_entries(self):
        entries = [entry(b'ch01_0001.mp4', START, START + timedelta(minutes=1), 4096, b'\xa5' * 36),
                   entry(b'ch01_0002.mp4', START + timedelta(minutes=1), END, 8192)]
        with FakeCamera(entries=entries) as camera:
            found = playback.search(session(), 1, START, END)
        self.assertEqual([f['name'] for f in found], [b'ch01_0001.mp4', b'ch01_0002.mp4'])
        self.assertEqual(found[0]['start'], START); self.assertEqual(found[1]['end'], END)
        self.assertEqual(found[0]['size'], 4096); self.assertEqual(found[0]['card'], b'\xa5' * 32)
        self.assertEqual((found[0]['locked'], found[0]['quick_search'], found[0]['stream_type']), (0xa5, 0xa5, 0xa5))
        packet, = camera.packet(wire.SEARCH)
        self.assertEqual(struct.unpack_from('!4I', packet), (16 + 16 + 148, 0x63000000, auth_word(SESSION_ID, SEED, wire.SEARCH, KEY), wire.SEARCH))
        self.assertEqual(packet[16:32], b'\x63\0\x02\xc0' + SESSION_ID + bytes(8))
        expected = struct.pack('!9I', 1, 255, 255, 0, 0, 0, 0, 0, 0) + native.packed_time(START) + native.packed_time(END) + bytes(64)
        self.assertEqual(packet[32:], expected)
        self.assertEqual(camera.connections, 1)

    def test_finder_states_follow_find_next_file_codes(self):
        with FakeCamera(entries=[entry(b'a.mp4', START, END, 2048)]):
            with playback.FileFinder(session(), 2, START, END) as finder:
                self.assertEqual(finder.next()[0], wire.FIND_SUCCESS)
                self.assertEqual(finder.next(), (wire.FIND_NO_MORE, None))
                self.assertEqual(finder.next(), (wire.FIND_NO_MORE, None))
        with FakeCamera():
            with playback.FileFinder(session(), 2, START, END) as finder:
                self.assertEqual(finder.next(), (wire.FIND_NO_FILE, None))

    def test_refused_truncated_unknown_and_eof_fail_closed_without_retry(self):
        cases = {'refused': wire.SearchRefused, 'truncated': native.NativeNetworkError,
                 'unknown': wire.UnmeasuredReply, 'eof': native.NativeNetworkError}
        for mode, error in cases.items():
            with self.subTest(mode=mode), FakeCamera(entries=[entry(b'a.mp4', START, END, 2048)], search=mode) as camera:
                finder = playback.FileFinder(session(), 1, START, END)
                with self.assertRaises(error):
                    finder.open(); list(finder)
                self.assertEqual(finder.state, wire.FIND_EXCEPTION)
                self.assertEqual(camera.commands(), [wire.SEARCH]); self.assertEqual(camera.connections, 1)

    def test_filters_and_card_are_serialized(self):
        with FakeCamera() as camera:
            playback.search(session(), 1, START, END, file_type=1, lock_state=1, card_number=b'CARD01', stream_type=2, quick_search=1)
        tail = camera.packet(wire.SEARCH)[0][32:]
        self.assertEqual(struct.unpack_from('!4I', tail), (1, 1, 1, 1)); self.assertEqual(tail[16:36], b'CARD01'.ljust(20, b'\0'))
        self.assertEqual((tail[86], tail[116]), (1, 2))

    def test_invalid_conditions_send_nothing(self):
        with FakeCamera() as camera:
            for condition in ({'card_number': b'X' * 21}, {'card_number': b''}, {'stream_type': 256}, {'file_type': -1}):
                with self.subTest(condition=condition), self.assertRaises(wire.PlaybackError):
                    playback.FileFinder(session(), 1, START, END, **condition)
        self.assertEqual(camera.connections, 0)

    def test_cancellation_stops_before_send(self):
        stop = threading.Event(); stop.set()
        with FakeCamera() as camera, self.assertRaises(native.NativeError):
            playback.search(session(stop), 1, START, END)
        self.assertEqual(camera.packets, [])


class TransferTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(); self.dir = Path(self.temp.name)
        self.media = bytes(range(256)) * 64

    def tearDown(self):
        self.temp.cleanup()

    def test_get_file_by_time_writes_header_and_media(self):
        target = self.dir / 'a.bin'
        with FakeCamera(media=self.media) as camera:
            self.assertEqual(playback.get_file_by_time(session(), 3, START, END, target), 'complete')
        self.assertEqual(target.read_bytes(), SYSTEM + self.media)
        self.assertEqual(camera.commands()[:2], [wire.OPEN_BY_TIME, wire.START])
        opened, = camera.packet(wire.OPEN_BY_TIME)
        self.assertEqual(opened[32:], struct.pack('!I', 3) + native.packed_time(START) + native.packed_time(END) + b'\0\1\0\0' + bytes(8))
        started, = camera.packet(wire.START); self.assertEqual(started[32:], bytes(4))

    def test_get_file_by_name_sends_exact_name(self):
        target = self.dir / 'b.bin'
        with FakeCamera(media=self.media) as camera:
            playback.get_file_by_name(session(), b'ch01_0001.mp4', target)
        opened, = camera.packet(wire.OPEN_BY_NAME); self.assertEqual(opened[32:], b'ch01_0001.mp4')
        self.assertEqual(target.read_bytes(), SYSTEM + self.media)

    def test_busy_refusal_is_not_retried_and_creates_nothing(self):
        target = self.dir / 'c.bin'
        with FakeCamera(open_reply='busy') as camera, self.assertRaises(wire.DeviceBusy):
            playback.get_file_by_time(session(), 1, START, END, target)
        self.assertEqual(camera.commands(), [wire.OPEN_BY_TIME]); self.assertFalse(target.exists())

    def test_unmeasured_open_replies_fail_closed(self):
        for mode in ('denied', 'odd'):
            with self.subTest(mode=mode), FakeCamera(open_reply=mode) as camera, self.assertRaises(wire.UnmeasuredReply):
                playback.get_file_by_time(session(), 1, START, END, self.dir / (mode + '.bin'))
            self.assertEqual(camera.commands(), [wire.OPEN_BY_TIME])

    def test_incomplete_streams_remove_the_file(self):
        cases = {'truncated': native.NativeNetworkError, 'no_end': native.NativeNetworkError,
                 'bad_header': wire.UnmeasuredReply, 'data_first': wire.UnmeasuredReply}
        for mode, error in cases.items():
            target = self.dir / (mode + '.bin')
            with self.subTest(mode=mode), FakeCamera(media=self.media, media_mode=mode) as camera, self.assertRaises(error):
                playback.get_file_by_time(session(), 1, START, END, target)
            self.assertFalse(target.exists()); self.assertEqual(camera.commands().count(wire.OPEN_BY_TIME), 1)

    def test_keep_partial_keeps_received_bytes(self):
        target = self.dir / 'partial.bin'
        with FakeCamera(media=self.media, media_mode='no_end'), self.assertRaises(native.NativeNetworkError):
            playback.get_file_by_time(session(), 1, START, END, target, keep_partial=True)
        self.assertEqual(target.read_bytes(), SYSTEM + self.media)

    def test_existing_destination_refused_before_send(self):
        target = self.dir / 'exists.bin'; target.write_bytes(b'keep')
        with FakeCamera() as camera, self.assertRaises(FileExistsError):
            playback.get_file_by_time(session(), 1, START, END, target)
        self.assertEqual(camera.connections, 0); self.assertEqual(target.read_bytes(), b'keep')

    def test_byte_limit(self):
        target = self.dir / 'limit.bin'
        with FakeCamera(media=self.media), self.assertRaises(wire.PlaybackError):
            playback.get_file_by_time(session(), 1, START, END, target, max_bytes=4096)
        self.assertFalse(target.exists())

    def test_keepalive_is_sent_while_receiving(self):
        with unittest.mock.patch.object(wire, 'KEEPALIVE_SECONDS', .1), FakeCamera(media=self.media, chunk=2048, pace=.05) as camera:
            playback.get_file_by_time(session(), 1, START, END, self.dir / 'k.bin')
        keepalives = camera.packet(wire.KEEPALIVE)
        self.assertGreaterEqual(len(keepalives), 2)
        self.assertTrue(all(p[32:] == bytes(4) for p in keepalives))


class PlaybackTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(); self.dir = Path(self.temp.name)
        self.media = bytes(range(256)) * 64

    def tearDown(self):
        self.temp.cleanup()

    def test_data_callback_and_position(self):
        received = []
        with FakeCamera(media=self.media) as camera:
            handle = playback.play_back_by_time(session(), 1, START, END, on_data=lambda t, p: received.append((t, len(p))),
                                                expected_size=len(self.media) + len(SYSTEM))
            self.assertEqual(handle.control(wire.PLAYGETPOS), 0)
            self.assertTrue(handle.control(wire.PLAYSTART))
            self.assertEqual(handle.run(), 'complete')
            self.assertEqual(handle.control(wire.PLAYGETPOS), 100)
        self.assertEqual(received[0], (wire.SYSHEAD, len(SYSTEM)))
        self.assertEqual(sum(n for t, n in received if t == wire.STREAMDATA), len(self.media))
        self.assertEqual(camera.commands()[:2], [wire.OPEN_BY_TIME, wire.START])

    def test_position_without_size_hint_is_unknown(self):
        with FakeCamera(media=self.media):
            handle = playback.play_back_by_name(session(), b'a.mp4')
            self.assertIsNone(handle.position()); handle.stop()

    def test_playback_open_clears_the_download_flag(self):
        with FakeCamera() as camera:
            playback.play_back_by_time(session(), 2, START, END, stream_type=1).stop()
        opened, = camera.packet(wire.OPEN_BY_TIME)
        self.assertEqual(opened[32:], struct.pack('!I', 2) + native.packed_time(START) + native.packed_time(END) + bytes(8) + b'\1' + bytes(3))

    def test_wire_controls_from_another_thread(self):
        with unittest.mock.patch.object(wire, 'KEEPALIVE_SECONDS', .1), FakeCamera(media_mode='stall') as camera:
            handle = playback.play_back_by_time(session(), 1, START, END)
            handle.control(wire.PLAYSTART)
            runner = threading.Thread(target=lambda: setattr(self, 'outcome', handle.run())); runner.start()
            time.sleep(.2)
            for code, value in ((wire.PLAYPAUSE, None), (wire.PLAYRESTART, None), (wire.PLAYSETTIME, datetime(2026, 5, 4, 10, 2, 0)),
                                (wire.SETSPEED, 512)):
                self.assertTrue(handle.control(code, value))
            time.sleep(1.3); handle.stop(); runner.join(5)  # recv wakes up once per second
        sent = [(struct.unpack_from('!I', p, 12)[0], p[32:]) for p in camera.packets if struct.unpack_from('!I', p, 12)[0] != wire.KEEPALIVE]
        self.assertEqual(sent[2:], [(wire.PAUSE_WIRE, bytes(4)), (wire.RESTART_WIRE, bytes(4)), (wire.PAUSE_WIRE, bytes(4)),
                                    (wire.SETTIME_WIRE, native.packed_time(datetime(2026, 5, 4, 10, 2, 0))), (wire.RESTART_WIRE, bytes(4)),
                                    (wire.SETSPEED_WIRE, struct.pack('!I', 512))])
        self.assertEqual(self.outcome, "stopped"); self.assertGreaterEqual(len(camera.packet(wire.KEEPALIVE)), 1)

    def test_setpos_on_by_name_handle(self):
        with FakeCamera(media_mode='stall') as camera:
            handle = playback.play_back_by_name(session(), b'a.mp4'); handle.start()
            self.assertTrue(handle.control(wire.PLAYSETPOS, 50))
            with self.assertRaises(wire.UnmeasuredWire):
                handle.control(wire.PLAYSETTIME, START)
            time.sleep(.3); handle.stop()
        self.assertEqual([p[32:] for p in camera.packets[2:5]], [bytes(4), struct.pack('!I', 50), bytes(4)])
        self.assertEqual(camera.commands()[2:5], [wire.PAUSE_WIRE, wire.SETPOS_WIRE, wire.RESTART_WIRE])

    def test_stop_from_other_thread_closes_without_packet(self):
        with FakeCamera(media_mode='stall') as camera:
            handle = playback.play_back_by_time(session(), 1, START, END)
            handle.control(wire.PLAYSTART)
            runner = threading.Thread(target=lambda: setattr(self, 'outcome', handle.run())); runner.start()
            time.sleep(.3); before = camera.commands()
            handle.stop(); runner.join(5)
            self.assertTrue(camera.closed_by_client.wait(5))
        self.assertEqual(self.outcome, 'stopped')
        self.assertEqual([c for c in camera.commands() if c != wire.KEEPALIVE], [c for c in before if c != wire.KEEPALIVE])

    def test_stop_before_start_sends_no_start(self):
        with FakeCamera() as camera:
            handle = playback.play_back_by_name(session(), b'a.mp4'); handle.control(wire.PLAYSTOP)
            self.assertTrue(camera.closed_by_client.wait(5))
        self.assertEqual(camera.commands(), [wire.OPEN_BY_NAME])
        with self.assertRaises(wire.PlaybackError):
            handle.start()

    def test_unmeasured_and_renderer_controls_send_nothing(self):
        with FakeCamera() as camera:
            handle = playback.play_back_by_time(session(), 1, START, END)
            for code in (wire.PLAYFAST, wire.PLAYSLOW, wire.PLAYNORMAL, wire.PLAYSTARTAUDIO, wire.PLAYSTOPAUDIO, wire.PLAYGETTOTALLEN):
                with self.subTest(code=code), self.assertRaises(wire.RendererOnly):
                    handle.control(code)
            for code, value in ((wire.PLAYSETPOS, 10), (wire.PLAY_REVERSE, None), (wire.SET_TRANS_TYPE, 2), (wire.PLAY_CONVERT, None),
                                (wire.PLAYFRAME, None), (wire.PLAYSTART, 1024)):
                with self.subTest(code=code), self.assertRaises(wire.UnmeasuredWire):
                    handle.control(code, value)
            self.assertTrue(handle.control(wire.PLAY_KEEPALIVE))
            with self.assertRaises(wire.PlaybackError):
                handle.control(wire.PLAYPAUSE)  # not started yet
            handle.stop()
        self.assertEqual(camera.commands(), [wire.OPEN_BY_TIME])

    def test_callback_failure_aborts(self):
        def broken(kind, payload):
            raise RuntimeError('consumer failed')
        with FakeCamera(media=self.media) as camera:
            handle = playback.play_back_by_time(session(), 1, START, END, on_data=broken); handle.start()
            with self.assertRaises(RuntimeError):
                handle.run()
            self.assertTrue(camera.closed_by_client.wait(5))
        self.assertEqual(handle.state, 'failed')

    def test_save_data_keeps_header_and_following_stream(self):
        saved = self.dir / 'saved.bin'
        with FakeCamera(media=self.media):
            handle = playback.play_back_by_time(session(), 1, START, END)
            handle.on_data = lambda kind, payload: handle.save(saved) if kind == wire.SYSHEAD else None
            handle.start(); self.assertEqual(handle.run(), 'complete')
        self.assertEqual(saved.read_bytes(), SYSTEM + self.media)

    def test_stop_save_closes_and_keeps_file(self):
        saved = self.dir / 'stopped.bin'; count = []
        with FakeCamera(media=self.media, chunk=1024):
            handle = playback.play_back_by_time(session(), 1, START, END)
            handle.save(saved)

            def on_data(kind, payload):
                count.append(kind)
                if len(count) == 3:
                    handle.stop_save()
            handle.on_data = on_data; handle.start(); handle.run()
        # Outputs are written before the callback sees a block: header + two data blocks.
        self.assertEqual(saved.read_bytes(), SYSTEM + self.media[:2048])

    def test_double_open_and_run_order_are_refused(self):
        with FakeCamera():
            handle = playback.play_back_by_time(session(), 1, START, END)
            with self.assertRaises(wire.PlaybackError):
                handle.open()
            with self.assertRaises(wire.PlaybackError):
                handle.run()
            handle.stop()


class WriteClassTests(unittest.TestCase):
    def test_lock_unlock_and_index_send_once_with_opt_in(self):
        calls = [(playback.lock_file_by_name, (b'ch01_0001.mp4',), wire.LOCK_BY_NAME, b'ch01_0001.mp4'.ljust(548, b'\0')),
                 (playback.unlock_file_by_name, (b'ch01_0001.mp4',), wire.UNLOCK_BY_NAME, b'ch01_0001.mp4'.ljust(548, b'\0')),
                 (playback.update_record_index, (2,), wire.UPDATE_INDEX, struct.pack('!I', 2))]
        for function, args, command, tail in calls:
            with self.subTest(function=function.__name__):
                with FakeCamera() as camera:
                    with self.assertRaises(wire.WriteBlocked):
                        function(session(), *args)
                    with self.assertRaises(wire.WriteBlocked):
                        function(session(), *args, _allow_write=1)
                    self.assertEqual(camera.connections, 0)
                    self.assertTrue(function(session(), *args, _allow_write=True))
                self.assertEqual([(struct.unpack_from('!I', p, 12)[0], p[32:]) for p in camera.packets], [(command, tail)])

    def test_write_replies_rejected_uncertain_and_missing(self):
        replies = {struct.pack('!4I', 16, 1, 0, 0): wire.WriteRejected, struct.pack('!4I', 16, 1, 2, 0): wire.WriteRejected,
                   struct.pack('!4I', 16, 1, 3, 0): wire.UnmeasuredReply, struct.pack('!4I', 16, 0, 1, 0): wire.UnmeasuredReply,
                   None: native.NativeNetworkError}
        for reply, error in replies.items():
            with self.subTest(reply=reply), FakeCamera(write_reply=reply) as camera, self.assertRaises(error):
                playback.lock_file_by_name(session(), b'a.mp4', _allow_write=True)
            self.assertEqual(camera.commands(), [wire.LOCK_BY_NAME])

    def test_bad_names_refused_after_opt_in_before_send(self):
        with FakeCamera() as camera:
            for name in (b'A' * 32, b'', b'../x', 'a.mp4'):
                with self.subTest(name=name), self.assertRaises(wire.PlaybackError):
                    playback.lock_file_by_name(session(), name, _allow_write=True)
        self.assertEqual(camera.connections, 0)

    def test_unmeasured_writes_need_opt_in_then_refuse_without_traffic(self):
        # Only the label insert is still unmeasured (its request carries a per-run token);
        # the other writes are measured and tested in test_native_playback_ext.
        calls = [(playback.insert_record_label, (1, START, 'x'))]
        with FakeCamera() as camera:
            for function, args in calls:
                with self.subTest(function=function.__name__):
                    with self.assertRaises(wire.WriteBlocked):
                        function(session(), *args)
                    with self.assertRaises(wire.WriteBlocked):
                        function(session(), *args, _allow_write=1)
                    with self.assertRaises(wire.UnmeasuredWire):
                        function(session(), *args, _allow_write=True)
        self.assertEqual(camera.connections, 0)


if __name__ == '__main__':
    unittest.main()
