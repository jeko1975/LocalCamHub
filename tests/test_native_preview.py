# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""camera_native_preview on a loopback fake camera; never a real camera, never the DLL."""
from io import BytesIO
from pathlib import Path
import struct
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
from PIL import Image
from localcamhub_app.cameras.hikvision import camera_native as native
from localcamhub_app.cameras.hikvision import camera_native_preview as preview
from localcamhub_app.cameras.hikvision.camera_native_auth import auth_word
import native_control_test_support as support
from runtime_test_support import RUNTIME_SOURCES, runtime_source

ACK = struct.pack('!4I', 16, 1, 1, 0)
IMKH = b'IMKH' + bytes(range(1, 37))
PACK = b'\0\0\1\xba' + bytes((0x44, 0, 4, 0, 4, 1, 0, 0, 3, 0xF8))


def pes(stream_id, payload, pts=None):
    header = b'\x80\x80\x05' + _ts(pts, 2) if pts is not None else b'\x80\x00\x00'
    body = header + payload
    return b'\0\0\1' + bytes((stream_id,)) + struct.pack('!H', len(body)) + body


def _ts(value, prefix):
    return bytes(((prefix << 4) | (((value >> 30) & 7) << 1) | 1, (value >> 22) & 0xFF, (((value >> 15) & 0x7F) << 1) | 1,
                  (value >> 7) & 0xFF, ((value & 0x7F) << 1) | 1))


def jpeg():
    out = BytesIO(); Image.new('RGB', (16, 16), (1, 2, 3)).save(out, format='JPEG'); return out.getvalue()


class PreviewCamera(support.FakeCamera):
    """FakeCamera that also answers the measured preview, key-frame and JPEG words."""
    def __init__(self, *, open_reply=ACK, stream=(), after='hold', replies=None, **options):
        super().__init__(**options); self.open_reply = open_reply; self.stream = list(stream); self.after = after
        self.replies = dict(replies or {}); self.preview_log = []; self.devices = []

    def __exit__(self, *args):
        # Log out while the loopback redirection is still active: never a real address.
        for device in self.devices:
            device.close()
        super().__exit__(*args)

    def _serve(self, sock):
        sock.settimeout(10)
        try:
            while True:
                packet = self._packet(sock)
                if packet is None:
                    return
                family, auth, command, body = packet
                if command == 0x10000:
                    reply = self._login(body)
                elif command in (preview.OPEN_TCP, preview.HEARTBEAT, preview.JPEG_COMMAND, preview.KEYFRAME_MAIN, preview.KEYFRAME_SUB):
                    ident = body[4:8]
                    with self.lock:
                        seed = self.sessions.get(ident)
                        valid = seed is not None and self.auth_ok(ident, seed, command, auth)
                        self.preview_log.append((time.monotonic(), command, family, struct.pack('!4I', 16 + len(body), family, auth, command) + body, valid))
                    if command == preview.HEARTBEAT:
                        continue
                    if command == preview.OPEN_TCP:
                        if self.open_reply is None:
                            return
                        sock.sendall(self.open_reply)
                        for item in self.stream:
                            if isinstance(item, (int, float)):
                                time.sleep(item)
                            else:
                                sock.sendall(item)
                        if self.after == 'close':
                            return
                        continue
                    reply = self.replies.get(command, ACK)
                else:
                    reply = self._command(family, auth, command, body)
                if reply is None or reply == 'close':
                    return
                sock.sendall(reply)
        except OSError:
            return

    def sent(self, command=None):
        return [p for _, c, _, p, _ in self.preview_log if command is None or c == command]


class Base(unittest.TestCase):
    def session(self, camera):
        device = native.Session(support.ROW, deadline=time.monotonic() + 60).login()
        camera.devices.append(device)
        return device


class Serializers(unittest.TestCase):
    def test_open_tail_layout_and_validation(self):
        self.assertEqual(preview.open_tail(preview.PreviewInfo(1)).hex(), '00000001000000000000000100000000')
        self.assertEqual(preview.open_tail(preview.PreviewInfo(64, 'third')).hex(), '00000040000000020000000100000000')
        self.assertEqual(preview.open_tail(preview.PreviewInfo(1, 'main', 0, 1)).hex(), '00000001000000000001000100000000')
        for bad in ((0,), (65,), (True,), (1, 'fourth'), (1, 3), (1, 0, 1), (1, 0, 0, 2)):
            with self.subTest(bad=bad), self.assertRaises(preview.PreviewNotSent):
                preview.PreviewInfo(*bad)

    def test_legacy_link_word(self):
        self.assertEqual(preview.legacy_link(2, 0), preview.PreviewInfo(2, 0))
        self.assertEqual(preview.legacy_link(2, 0x80000000), preview.PreviewInfo(2, 1))
        for mode in (1, 0x80000001, 3, -1, 1 << 32):
            with self.assertRaises(preview.PreviewNotSent):
                preview.legacy_link(1, mode)

    def test_keyframe_and_jpeg_tails(self):
        self.assertEqual(preview.keyframe_tail(2).hex(), '00000002')
        self.assertEqual(preview.jpeg_tail(1).hex(), '0000000100ff0000')
        self.assertEqual(preview.jpeg_tail(2, 9, 2).hex(), '0000000200090002')
        for bad in ((1, -1, 0), (1, 0x10000, 0), (1, 0, 3), (0, 0, 0), (1, '9', 0)):
            with self.assertRaises(preview.PreviewNotSent):
                preview.jpeg_tail(*bad)


class Stream(Base):
    def test_raw_bytes_reach_the_callback_and_header_is_split(self):
        chunks = [IMKH, PACK + pes(0xE0, b'\0\0\0\1\x65', 90000), PACK + pes(0xC0, b'audio')]
        got = []; done = threading.Event()
        def callback(handle, kind, data, user):
            got.append((kind, data, user))
            if sum(len(d) for _, d, _ in got) >= sum(map(len, chunks)):
                done.set()
        with PreviewCamera(stream=[.05, chunks[0], .05, chunks[1], .05, chunks[2]]) as camera:
            device = self.session(camera)
            with patch('localcamhub_app.cameras.sd_recordings_sdk.library', side_effect=AssertionError('SDK')):
                handle = preview.real_play(device, 1, 'sub', callback=callback, user='u')
                self.assertTrue(done.wait(5))
                self.assertEqual(handle.stop(), 'stopped')
            opens = camera.sent(preview.OPEN_TCP)
            self.assertEqual(len(opens), 1); self.assertEqual(opens[0][32:].hex(), '00000001000000010000000100000000')
            self.assertTrue(all(valid for *_, valid in camera.preview_log))
        self.assertEqual({k for k, _, _ in got}, {preview.NET_DVR_STREAMDATA}); self.assertEqual({u for *_, u in got}, {'u'})
        self.assertEqual(b''.join(d for _, d, _ in got), b''.join(chunks))
        self.assertEqual(handle.header, IMKH); self.assertEqual(handle.retained(), b''.join(chunks))

    def test_end_of_stream_and_non_imkh_stream(self):
        with PreviewCamera(stream=[PACK * 3], after='close') as camera:
            handle = preview.real_play(self.session(camera), 1)
            self.assertEqual(handle.wait(5), 'ended')
        self.assertIsNone(handle.header); self.assertEqual(handle.retained(), PACK * 3)

    def test_heartbeat_only_while_data_flows(self):
        with patch.object(preview, 'HEARTBEAT_SECONDS', .15):
            with PreviewCamera(stream=[]) as camera:
                handle = preview.real_play(self.session(camera), 1); time.sleep(.6); handle.stop()
                self.assertEqual(camera.sent(preview.HEARTBEAT), [])
            with PreviewCamera(stream=[x for _ in range(8) for x in (.1, PACK)]) as camera:
                handle = preview.real_play(self.session(camera), 1); time.sleep(1.2); handle.stop()
                beats = camera.sent(preview.HEARTBEAT)
        self.assertGreaterEqual(len(beats), 2)
        self.assertTrue(all(len(p) == 32 for p in beats)); self.assertEqual(handle.heartbeats, len(beats))

    def test_refusals_are_not_retried(self):
        cases = [(struct.pack('!4I', 16, 1, 2, 0), preview.PreviewRefused, 2), (struct.pack('!4I', 16, 1, 0, 0), preview.PreviewRefused, 9),
                 (struct.pack('!4I', 16, 1, 23, 0), preview.PreviewRefused, 49), (None, preview.PreviewRefused, 9),
                 (struct.pack('!4I', 16, 1, 7, 0), preview.PreviewUncertain, None),
                 (struct.pack('!4I', 20, 1, 1, 0) + bytes(4), preview.PreviewUncertain, None)]
        for reply, error, code in cases:
            with self.subTest(reply=reply), PreviewCamera(open_reply=reply) as camera:
                with self.assertRaises(error) as raised:
                    preview.real_play(self.session(camera), 1)
                self.assertEqual(len(camera.sent(preview.OPEN_TCP)), 1)
                if code is not None:
                    self.assertEqual(raised.exception.sdk_error, code)

    def test_udp_and_invalid_inputs_never_connect(self):
        with PreviewCamera() as camera:
            device = self.session(camera); before = camera.connections
            for call in (lambda: preview.real_play_v30(device, 1, 1), lambda: preview.real_play(device, 0),
                         lambda: preview.real_play(device, 1, max_seconds=0), lambda: preview.real_play(device, 1, callback=5)):
                with self.assertRaises(preview.PreviewNotSent):
                    call()
            self.assertEqual(camera.connections, before); self.assertEqual(camera.sent(), [])

    def test_legacy_v30_sub_stream(self):
        with PreviewCamera(stream=[IMKH]) as camera:
            handle = preview.real_play_v30(self.session(camera), 2, 0x80000000); handle.stop()
            self.assertEqual(camera.sent(preview.OPEN_TCP)[0][32:40].hex(), '0000000200000001')

    def test_callback_failure_stops_the_preview(self):
        def callback(*args):
            raise RuntimeError('caller bug')
        with PreviewCamera(stream=[IMKH]) as camera:
            handle = preview.real_play(self.session(camera), 1, callback=callback)
            self.assertEqual(handle.wait(5), 'failed'); self.assertIsInstance(handle.error, RuntimeError)

    def test_idle_stream_fails_and_deadline_ends(self):
        with PreviewCamera(stream=[]) as camera:
            handle = preview.real_play(self.session(camera), 1, idle_seconds=1)
            self.assertEqual(handle.wait(5), 'failed')
        with PreviewCamera(stream=[x for _ in range(40) for x in (.1, PACK)]) as camera:
            handle = preview.real_play(self.session(camera), 1, max_seconds=1)
            self.assertEqual(handle.wait(5), 'deadline')


class Save(Base):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(); self.addCleanup(self.temp.cleanup); self.dir = Path(self.temp.name)

    def test_save_writes_header_then_media_to_a_new_bounded_file(self):
        chunks = [IMKH[:10], IMKH[10:] + PACK, PACK, PACK]
        with PreviewCamera(stream=[.3, *[x for c in chunks for x in (c, .05)], 1.0]) as camera:
            handle = preview.real_play(self.session(camera), 1)
            target = handle.save_real_data(self.dir / 'raw.bin', 1000)
            with self.assertRaises(preview.PreviewNotSent):
                handle.save_real_data(self.dir / 'other.bin')
            time.sleep(.8); handle.stop()
        self.assertEqual(target.read_bytes(), IMKH + PACK * 3)
        existing = self.dir / 'exists.bin'; existing.write_bytes(b'keep')
        with PreviewCamera(stream=[.3, IMKH, PACK * 10, 1.0]) as camera:
            handle = preview.real_play(self.session(camera), 1)
            with self.assertRaises(preview.PreviewNotSent):
                handle.save_real_data(existing)
            with self.assertRaises(preview.PreviewNotSent):
                handle.save_real_data(self.dir / 'x.bin', trans_type=1)
            target = handle.save_real_data(self.dir / 'small.bin', 60); time.sleep(.8); handle.stop()
        self.assertEqual(existing.read_bytes(), b'keep'); self.assertTrue(handle.save_truncated)
        self.assertLessEqual(len(target.read_bytes()), 60); self.assertEqual(target.read_bytes()[:40], IMKH)

    def test_es_callback_gets_demuxed_packets(self):
        packets = []
        stream = IMKH + PACK + pes(0xE0, b'\0\0\0\1\x65frame', 3600) + PACK + pes(0xC0, b'aac', 7200)
        with PreviewCamera(stream=[.3, stream[:50], .05, stream[50:], 1.0]) as camera:
            handle = preview.real_play(self.session(camera), 1)
            handle.set_es_callback(lambda h, packet, user: packets.append((packet, user)), 'es')
            time.sleep(.8); handle.stop()
        self.assertEqual([(p.kind, p.pts, p.payload, u) for p, u in packets],
                         [('video', 3600, b'\0\0\0\1\x65frame', 'es'), ('audio', 7200, b'aac', 'es')])


class OneShot(Base):
    def test_key_frame_is_gated_before_any_io(self):
        with PreviewCamera() as camera:
            device = self.session(camera); before = camera.connections
            for value in (False, 1, 'yes', None):
                with self.assertRaises(preview.PreviewBlocked):
                    preview.make_key_frame(device, 'not even a channel', _allow_control=value)
            self.assertEqual(camera.connections, before)

    def test_key_frame_main_and_sub(self):
        with PreviewCamera() as camera:
            device = self.session(camera)
            self.assertTrue(preview.make_key_frame(device, 2, _allow_control=True))
            self.assertTrue(preview.make_key_frame(device, 1, sub=True, _allow_control=True))
            self.assertEqual([(len(p), p[12:16].hex(), p[32:].hex()) for p in camera.sent()],
                             [(36, '00090100', '00000002'), (36, '00090101', '00000001')])
        for reply, error, code in ((struct.pack('!4I', 16, 1, 0, 0), preview.PreviewRefused, 9), ('close', preview.PreviewRefused, 9),
                                   (struct.pack('!4I', 16, 1, 2, 0), preview.PreviewRefused, 2),
                                   (struct.pack('!4I', 20, 1, 1, 0) + bytes(4), preview.PreviewUncertain, None)):
            with self.subTest(reply=reply), PreviewCamera(replies={preview.KEYFRAME_MAIN: reply}) as camera:
                with self.assertRaises(error) as raised:
                    preview.make_key_frame(self.session(camera), 1, _allow_control=True)
                self.assertEqual(len(camera.sent(preview.KEYFRAME_MAIN)), 1)
                if code:
                    self.assertEqual(raised.exception.sdk_error, code)

    def test_jpeg_capture(self):
        picture = jpeg()
        with PreviewCamera(replies={preview.JPEG_COMMAND: support.frame(1, 1, picture)}) as camera:
            device = self.session(camera)
            self.assertEqual(preview.capture_jpeg(device, 2, 9, 2), picture)
            self.assertEqual(camera.sent(preview.JPEG_COMMAND)[0][32:].hex(), '0000000200090002')
            with tempfile.TemporaryDirectory() as folder:
                target = preview.capture_jpeg_file(device, 1, Path(folder) / 'a.jpg')
                self.assertEqual(target.read_bytes(), picture)
                with self.assertRaises(preview.PreviewNotSent):
                    preview.capture_jpeg_file(device, 1, target)
        for reply, error in ((ACK, preview.PreviewUncertain), (support.frame(1, 1, b'not a jpeg'), preview.PreviewUncertain),
                             (support.frame(1, 1, picture[:len(picture) // 2]), preview.PreviewUncertain),
                             (struct.pack('!4I', 16, 1, 2, 0), preview.PreviewRefused)):
            with self.subTest(reply=reply[:16]), PreviewCamera(replies={preview.JPEG_COMMAND: reply}) as camera:
                with self.assertRaises(error):
                    preview.capture_jpeg(self.session(camera), 1)
                self.assertEqual(len(camera.sent(preview.JPEG_COMMAND)), 1)


class Isolation(unittest.TestCase):
    def test_module_does_not_load_the_sdk_and_no_route_imports_it(self):
        for name in ('camera_native_preview.py', 'camera_native_preview_client.py'):
            source = runtime_source(name).read_text(encoding='utf-8')
            self.assertNotIn('ctypes', source); self.assertNotIn('sd_recordings_sdk', source); self.assertNotIn('HCNetSDK.dll', source)
        # The private PTZ facade uses a native preview as lRealHandle (SDK-measured handle
        # variants); it is itself private: no other non-test module may import it.
        private = {'camera_native_ptz_api.py', 'native_ptz_test_support.py'}
        for path in RUNTIME_SOURCES:
            # camera_native_render_* are private client-side helpers of the same family
            if (path.name.startswith(('test_', 'camera_native_preview', 'camera_native_render'))
                    or path.name in private):
                continue
            text = path.read_text(encoding='utf-8', errors='replace')
            self.assertNotIn('camera_native_preview', text, path.name)
            self.assertNotIn('camera_native_ptz_api', text, path.name)


if __name__ == '__main__':
    unittest.main()
