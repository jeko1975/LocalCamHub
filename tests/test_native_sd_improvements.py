# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""camera_native_sd_improvements: candidate from the pyEzvizApi SD comparison.

Loopback fakes only (native_sd_test_support.LoopbackCamera on 127.0.0.1) and the SDK
fixture recorded by tools/sd_improvements_sdk_capture.py. No camera, no DLL."""
from datetime import datetime, timedelta
import itertools
import json
from pathlib import Path
import struct
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
from localcamhub_app.cameras.hikvision import camera_native as native
from localcamhub_app.cameras.hikvision import camera_native_sd_improvements as sdi
from localcamhub_app.cameras.hikvision import camera_native_session_v2 as v2
from localcamhub_app.cameras import sd_recordings as sd
from native_sd_test_support import LoopbackCamera, ROW, SYSTEM, block, frame
from runtime_test_support import runtime_source

HERE = Path(__file__).resolve().parents[1]
FIXTURE_DIR = Path(__file__).resolve().parent / 'fixtures'
FIXTURE = FIXTURE_DIR / 'test_sd_improvements_sdk_fixtures.json'
MEDIA = b'\0\0\1\xba' + b'synthetic-video' * 400
START = datetime(2026, 5, 4, 10, 0, 0)
END = datetime(2026, 5, 4, 10, 5, 0)


def counter_clock():
    values = itertools.count(1000)
    return lambda: next(values)


def v2_session(stop=None, clock=None):
    return v2.SessionV2(dict(ROW), stop=stop, mac=bytes(6), clock=clock)


class StreamCamera(LoopbackCamera):
    """LoopbackCamera whose START reply is an explicit chunk list (bytes or float sleeps)."""

    def __init__(self, script, **kwargs):
        super().__init__({}, b'', **kwargs); self.script = script; self.open_bodies = []

    def _reply(self, connection, command, body, state):
        if command == 0x30102:
            with self.lock:
                self.open_bodies.append(body)
        if command == 0x30103:
            for chunk in self.script:
                if isinstance(chunk, float):
                    time.sleep(chunk)
                elif chunk is None:
                    return False
                else:
                    connection.sendall(chunk)
            return True
        return super()._reply(connection, command, body, state)


def header_block(words=(0, 0, 0)):
    return block(19, struct.pack('!4I', *words, len(SYSTEM)) + SYSTEM)


def media_blocks(data=MEDIA, step=4096):
    return [block(20, data[i:i + step]) for i in range(0, len(data), step)]


class SdkFixture(unittest.TestCase):
    def test_candidate_agrees_with_every_recorded_sdk_outcome(self):
        data = json.loads(FIXTURE.read_text(encoding='utf-8'))
        self.assertTrue(data['synthetic_only'] and data['loopback_peer_only'] and data['no_hardware_calls'])
        self.assertEqual(sdi.compare_sdk_fixture(data), [])
        self.assertGreaterEqual(len(data['cases']), 30)

    def test_measured_sdk_facts_used_by_the_report(self):
        cases = {c['name']: c for c in json.loads(FIXTURE.read_text(encoding='utf-8'))['cases']}
        # end block after the header alone: SDK 100 %, 40-byte file = historical incomplete_transfer rule
        self.assertEqual((cases['empty_stream']['final_position'], cases['empty_stream']['file_len']), (100, 40))
        # a dropped connection is position 200 / error 9, never 100
        for name in ('header_then_close', 'media_then_close', 'close_at_start'):
            self.assertEqual((cases[name]['final_position'], cases[name]['last_error_after_poll']), (200, 9))
        # advertised words do not drive the SDK progress
        for name in ('hold_advert_exact', 'hold_advert_double', 'hold_advert_seconds'):
            self.assertEqual(cases[name]['final_position'], 0)
        # a 16-byte control frame inside the stream is skipped by the SDK
        self.assertTrue(cases['interleaved_status151']['file_is_header_plus_media'])
        # NET_DVR_Logout is TRUE whatever the reply
        self.assertEqual({cases[n]['result'] for n in cases if n.startswith('logout_')}, {1})


class Receiver(unittest.TestCase):
    def feed_all(self, receiver, steps):
        out = b''
        for kind, payload in steps:
            out += receiver.feed(kind, payload)
        return out

    def header(self, words=(7, 300, 7500)):
        return (19, struct.pack('!4I', *words, len(SYSTEM)) + SYSTEM)

    def test_complete_stream_writes_header_and_media_and_keeps_advertised_words(self):
        receiver = sdi.StreamReceiver()
        out = self.feed_all(receiver, [self.header(), (20, MEDIA), (21, b'')])
        self.assertTrue(receiver.done); self.assertEqual(out, SYSTEM + MEDIA)
        value = receiver.report.diagnostic()
        self.assertEqual((value['end_cause'], value['advertised_bytes'], value['advertised_seconds'], value['advertised_frames']),
                         ('complete', 7, 300, 7500))
        self.assertEqual(value['media_bytes'], len(MEDIA))

    def test_end_causes(self):
        cases = {
            'empty_stream': [self.header(), (21, b'')],
            'short_stream': [self.header(), (20, b'x' * 100), (21, b'')],
            'end_before_header': [(21, b'')],
            'end_with_payload': [self.header(), (20, MEDIA), (21, b'\0' * 4)],
            'media_before_header': [(20, MEDIA)],
            'repeated_header': [self.header(), self.header()],
            'control_frame': [self.header(), (20, MEDIA), (0, struct.pack('!2I', 151, 0))],
            'unknown_block': [self.header(), (22, b'synthetic')],
            'invalid_header': [(19, struct.pack('!4I', 0, 0, 0, 40) + b'XXXX' + bytes(36))],
        }
        for cause, steps in cases.items():
            with self.subTest(cause=cause):
                receiver = sdi.StreamReceiver()
                with self.assertRaises(native.NativeError):
                    self.feed_all(receiver, steps)
                self.assertEqual(receiver.report.end_cause, cause)

    def test_control_frame_status_is_recorded_and_tolerated_on_request(self):
        strict = sdi.StreamReceiver()
        with self.assertRaises(native.NativeNetworkError):
            self.feed_all(strict, [self.header(), (0, struct.pack('!2I', 151, 0))])
        value = strict.report.diagnostic()
        self.assertEqual((value['control_status'], value['control_status_auth_expired']), (151, True))
        tolerant = sdi.StreamReceiver(tolerate_control_frames=True)
        out = self.feed_all(tolerant, [self.header(), (20, MEDIA[:2000]), (0, struct.pack('!2I', 151, 0)), (20, MEDIA[2000:]), (21, b'')])
        self.assertEqual(out, SYSTEM + MEDIA); self.assertEqual(tolerant.report.control_frames, 1)

    def test_strict_header_size_is_pyezvizapi_rule(self):
        long_header = struct.pack('!4I', 0, 0, 0, 56) + SYSTEM + bytes(16)
        self.assertEqual(sdi.parse_stream_header(long_header).header_size, 56)
        with self.assertRaises(native.NativeError):
            sdi.parse_stream_header(long_header, strict_size=True)

    def test_space_limit(self):
        receiver = sdi.StreamReceiver(max_bytes=1000)
        with self.assertRaises(native.NativeError):
            self.feed_all(receiver, [self.header(), (20, MEDIA)])
        self.assertEqual(receiver.report.end_cause, 'space_limit')


class ByTimeOverLoopback(unittest.TestCase):
    def download(self, script, *, session=None, max_bytes=10 ** 7, **options):
        with StreamCamera(script) as camera, tempfile.TemporaryDirectory() as folder:
            device = session or v2_session(); device.login()
            target = Path(folder) / 'raw.part'
            try:
                report = sdi.receive_by_time(device, 1, START, END, target, max_bytes, **options)
                data = target.read_bytes()
                return report, data, camera
            finally:
                sdi.close_releasing(device)

    def test_tail_matches_production_and_pyezvizapi_body(self):
        tail = sdi.by_time_tail(1, START, END)
        fields = [1, *(getattr(START, n) for n in ('year', 'month', 'day', 'hour', 'minute', 'second')),
                  *(getattr(END, n) for n in ('year', 'month', 'day', 'hour', 'minute', 'second'))]
        # pyEzvizApi lan_playback_body (playback.py@e4af41ec): 13 BE words + 00 01 + 10 zero bytes
        self.assertEqual(tail, struct.pack('>13I', *fields) + b'\x00\x01' + bytes(10))
        script = [header_block()] + media_blocks() + [block(21)]
        with StreamCamera(script) as camera, tempfile.TemporaryDirectory() as folder:
            device = v2_session(); device.login()
            try:
                device.download(1, START, END, Path(folder) / 'a', 10 ** 7)
                sdi.receive_by_time(device, 1, START, END, Path(folder) / 'b', 10 ** 7)
            finally:
                sdi.close_releasing(device)
            production, candidate = camera.open_bodies
        self.assertEqual(production[16:], candidate[16:]); self.assertEqual(candidate[16:], tail)

    def test_complete_download(self):
        report, data, _ = self.download([header_block((123, 300, 7500))] + media_blocks() + [block(21)])
        self.assertEqual(data, SYSTEM + MEDIA); self.assertEqual(report.end_cause, 'complete')
        self.assertEqual(report.header.advertised_bytes, 123)

    def test_empty_stream_keeps_production_message_reason_and_diagnostic(self):
        with self.assertRaises(native.NativeNetworkError) as caught:
            self.download([header_block(), block(21)])
        error = caught.exception
        self.assertEqual(str(error), sdi.INCOMPLETE_MESSAGE)
        self.assertEqual(sd.error_reason(error), 'incomplete_transfer')
        diagnostic = sd.download_diagnostic(error.download_diagnostic)
        self.assertIsNotNone(diagnostic, 'production allowlist must accept the diagnostic unchanged')
        self.assertEqual((diagnostic['cause'], diagnostic['header_seen'], diagnostic['eof_received'], diagnostic['raw_bytes']),
                         ('invalid_block', True, True, len(SYSTEM)))
        self.assertEqual(error.sd_transfer_report['end_cause'], 'empty_stream')

    def test_connection_drop_is_not_an_end(self):
        with self.assertRaises(native.NativeNetworkError) as caught:
            self.download([header_block()] + media_blocks()[:1] + [None])
        self.assertEqual(caught.exception.sd_transfer_report['end_cause'], 'connection_lost')
        self.assertEqual(sd.download_diagnostic(caught.exception.download_diagnostic)['cause'], 'connection_closed')

    def test_busy_open_is_retryable_and_not_resent(self):
        with StreamCamera([], open_reply='busy') as camera, tempfile.TemporaryDirectory() as folder:
            device = v2_session(); device.login()
            try:
                with self.assertRaises(native.NativeRetryableError) as caught:
                    sdi.receive_by_time(device, 1, START, END, Path(folder) / 'raw', 10 ** 7)
            finally:
                sdi.close_releasing(device)
        self.assertEqual(caught.exception.download_diagnostic['cause'], 'temporary_device_refusal')
        self.assertEqual(camera.records['commands'].count(0x30102), 1)
        self.assertNotIn(0x30103, camera.records['commands'])

    def test_control_frame_in_stream(self):
        script = [header_block()] + media_blocks()[:1] + [frame(0, 151)] + media_blocks()[1:] + [block(21)]
        with self.assertRaises(native.NativeNetworkError) as caught:
            self.download(script)
        self.assertEqual(caught.exception.sd_transfer_report['control_status'], 151)
        report, data, _ = self.download(script, tolerate_control_frames=True)
        self.assertEqual(data, SYSTEM + MEDIA); self.assertEqual(report.control_frames, 1)

    def test_keepalives_are_signed_when_sent(self):
        # Wire.read ticks once per received chunk or 1 s socket timeout: a 2.3 s pause gives two ticks.
        script = [header_block()] + media_blocks()[:1] + [2.3] + media_blocks()[1:] + [block(21)]
        with patch.object(sdi, 'KEEPALIVE_SECONDS', .2):
            report, data, camera = self.download(script, session=v2_session(clock=counter_clock()))
        self.assertEqual(data, SYSTEM + MEDIA)
        self.assertGreaterEqual(report.keepalives_sent, 2)
        self.assertEqual(report.keepalive_auth_words, report.keepalives_sent)
        self.assertEqual(camera.records['keepalives'], report.keepalives_sent)


class Logout(unittest.TestCase):
    def test_logout_is_sent_after_cancellation(self):
        stop = threading.Event()
        with StreamCamera([]) as camera:
            device = v2_session(stop=stop); device.login(); stop.set()
            outcome = sdi.close_releasing(device)
            time.sleep(.2)
        self.assertEqual(outcome, sdi.LogoutOutcome('acknowledged', 1))
        self.assertEqual(camera.records['commands'].count(0x10100), 1)
        self.assertIs(device.stop, stop); self.assertIsNone(device.session_id)
        device.close()  # nothing more is sent
        self.assertEqual(camera.records['commands'].count(0x10100), 1)

    def test_logout_after_expired_deadline_and_password_rules(self):
        with StreamCamera([]) as camera:
            base = native.Session(dict(ROW), deadline=time.monotonic() + 30); base.login()
            base.deadline = time.monotonic() - 1
            self.assertEqual(sdi.close_releasing(base).state, 'acknowledged'); self.assertEqual(base.password, b'')
            second = v2_session(); second.login()
            self.assertEqual(sdi.close_releasing(second).state, 'acknowledged'); self.assertNotEqual(second.password, b'')
            self.assertFalse(second.auto_relogin)
        self.assertEqual(camera.records['commands'].count(0x10100), 2)

    def test_unanswered_or_refused_logout_is_a_diagnostic(self):
        class Silent(StreamCamera):
            def _reply(self, connection, command, body, state):
                if command == 0x10100:
                    connection.sendall(frame(1, self.logout_status)) if self.logout_status else None
                    return bool(self.logout_status)
                return super()._reply(connection, command, body, state)
        for status, expected in ((0, 'no_reply'), (2, 'refused')):
            with self.subTest(status=status), Silent([]) as camera:
                camera.logout_status = status
                device = v2_session(); device.login()
                outcome = sdi.close_releasing(device)
                self.assertEqual(outcome.state, expected)
                self.assertIsNone(device.session_id)

    def test_not_logged_in(self):
        self.assertEqual(sdi.close_releasing(native.Session(dict(ROW))).state, 'not_logged_in')


class Identity(unittest.TestCase):
    def test_serial_from_the_second_login_reply(self):
        device = v2_session(); info = bytearray(80); info[4:4 + 22] = b'CS-H8C-SYNTH123456789A'
        device.login_frames = [(1, 1, 0, b''), (1, 1, 0, bytes(info))]
        self.assertEqual(sdi.login_serial(device), None)  # '-' is not alphanumeric: refused
        info[4:48] = b'H8CSYNTH123456789'.ljust(44, b'\0'); device.login_frames[1] = (1, 1, 0, bytes(info))
        self.assertEqual(sdi.login_serial(device), 'H8CSYNTH123456789')
        self.assertTrue(sdi.identity_matches(device, '123456789'))
        self.assertFalse(sdi.identity_matches(device, '987654321'))
        self.assertIsNone(sdi.identity_matches(native.Session(dict(ROW)), '123456789'))


def pack():
    return b'\0\0\1\xba' + bytes([0x44, 0, 4, 0, 4, 1, 0, 0, 3, 0xF8])


def pes(stream_id, payload, pts=None):
    if pts is None:
        header = bytes([0x80, 0, 0])
    else:
        header = bytes([0x80, 0x80, 5, 0x21 | ((pts >> 29) & 0x0E), (pts >> 22) & 0xFF, ((pts >> 14) & 0xFE) | 1,
                        (pts >> 7) & 0xFF, ((pts << 1) & 0xFE) | 1])
    body = header + payload
    return b'\0\0\1' + bytes([stream_id]) + struct.pack('!H', len(body)) + body


def stream(seconds=4, fps=10, start_pts=90000):
    data = b''
    for index in range(seconds * fps + 1):
        data += pack() + pes(0xE0, b'v' * 200, start_pts + index * 9000) + pes(0xC0, b'a' * 50, start_pts + index * 9000)
    return data


class ProgramStream(unittest.TestCase):
    def inspect(self, data, **options):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'raw'; path.write_bytes(SYSTEM + data)
            return sdi.inspect_program_stream(path, **options)

    def test_complete_stream_and_span(self):
        report = self.inspect(stream())
        self.assertTrue(report.complete); self.assertEqual(report.reason, 'complete')
        self.assertAlmostEqual(report.pts_span_s, 4.0); self.assertAlmostEqual(report.max_pts_gap_s, .1)
        self.assertEqual((report.video_packets, report.audio_packets, report.packs), (41, 41, 41))
        self.assertEqual(sdi.coverage(report, 4.0)['covered'], True)
        self.assertEqual(sdi.coverage(report, 10.0)['covered'], False)

    def test_end_code_and_vendor_trailer(self):
        for suffix, trailer in ((sdi.PROGRAM_END, False), (sdi.PROGRAM_END + sdi.VENDOR_TRAILER, True), (sdi.VENDOR_TRAILER, True)):
            with self.subTest(suffix=suffix):
                report = self.inspect(stream() + suffix)
                self.assertTrue(report.complete); self.assertEqual(report.vendor_trailer, trailer)

    def test_truncation_is_located(self):
        data = stream()
        report = self.inspect(data[:-30])
        self.assertFalse(report.complete); self.assertEqual(report.reason, 'truncated_packet')
        self.assertGreater(report.truncated_at, len(SYSTEM))
        self.assertEqual(self.inspect(data + b'garbage').reason, 'no_start_code')
        self.assertEqual(self.inspect(data + sdi.PROGRAM_END + b'x').reason, 'data_after_end_code')
        self.assertEqual(self.inspect(b'').reason, 'empty')

    def test_gaps_resets_and_wraps(self):
        gap = stream(2) + stream(2, start_pts=90000 + 5 * 90000)
        report = self.inspect(gap)
        self.assertTrue(report.complete); self.assertIsNone(report.pts_span_s); self.assertGreater(report.max_pts_gap_s, 1)
        self.assertIsNone(self.inspect(stream(2) + stream(2, start_pts=0)).pts_span_s)
        wrap = stream(2, start_pts=(1 << 33) - 90000)
        self.assertAlmostEqual(self.inspect(wrap).pts_span_s, 2.0)

    def test_zero_length_video_pes_runs_to_the_next_pack(self):
        unbounded = b'\0\0\1\xe0\0\0' + bytes([0x80, 0, 0]) + b'\0\0\1\xe0 inside payload'
        report = self.inspect(pack() + unbounded + stream(1))
        self.assertTrue(report.complete); self.assertEqual(report.unbounded_video, 1)
        self.assertTrue(self.inspect(pack() + unbounded).complete)  # may run to EOF

    def test_bound_and_cancel(self):
        with self.assertRaises(ValueError):
            self.inspect(stream(), max_bytes=100)

        def cancelled():
            raise native.NativeError('Scaricamento interrotto.')
        with self.assertRaises(native.NativeError):
            self.inspect(stream(), check=cancelled)


class Catalog(unittest.TestCase):
    def test_search_receiver_and_anomalies(self):
        def entry(name, start, end, size=4096):
            word = lambda value: int((value - datetime(1970, 1, 1)).total_seconds())
            return name.ljust(32, b'\0') + struct.pack('!3I', word(start), word(end), size) + bytes(36)
        receiver = sdi.SearchReceiver()
        one = entry(b'a.mp4', START, START + timedelta(minutes=1))
        receiver.feed(25, b''); receiver.feed(27, struct.pack('!I', 3) + one + one + entry(b'b.mp4', START - timedelta(days=1), START - timedelta(hours=23), 10))
        receiver.feed(26, b'')
        self.assertTrue(receiver.done)
        self.assertEqual(sdi.catalog_anomalies(receiver.rows, START, END),
                         {'records': 3, 'duplicates': 1, 'outside_range': 1, 'zero_length': 0, 'tiny_size': 1})
        bad = sdi.SearchReceiver(); bad.feed(25, b'')
        with self.assertRaises(native.NativeError):
            bad.feed(27, struct.pack('!I', 1) + entry(b'c.mp4', END, START))

    def test_edge_chunk_profile(self):
        event = {'start': '2026-05-04T10:05:00Z', 'end': '2026-05-04T10:05:02Z',
                 'native_start': '2026-05-04T10:03:00Z', 'native_end': '2026-05-04T10:05:02Z'}
        self.assertEqual(sdi.edge_chunk_profile(event), {'duration_s': 2.0, 'from_file_start_s': 120.0, 'to_file_end_s': 0.0,
                                                         'at_file_start': False, 'at_file_end': True})


class NotWired(unittest.TestCase):
    def test_production_does_not_import_the_candidate(self):
        for name in ('camera_native.py', 'native_recordings.py', 'sd_recordings.py', 'camera_native_session_v2.py'):
            self.assertNotIn('camera_native_sd_improvements', runtime_source(name).read_text(encoding='utf-8'))


class CheckToolOffline(unittest.TestCase):
    """tools/sd_pyezvizapi_check.py guards, exercised without any camera."""

    def setUp(self):
        import sys
        sys.path.insert(0, str(HERE / 'tools'))
        import sd_pyezvizapi_check as check
        self.check = check

    def test_excluded_cameras_and_quiet_window(self):
        import tempfile
        with self.assertRaises(SystemExit):
            self.check.guard('cam-target-1')  # no exclusion list loaded: every camera refused
        with tempfile.TemporaryDirectory() as folder:
            ini = Path(folder) / 'cams.ini'
            with self.assertRaises(SystemExit):
                self.check.load_guards(ini)
            (Path(folder) / 'sd_check_guards.json').write_text(
                json.dumps({'never': ['cam-never-1'], 'quiet': ['cam-quiet-1', '16:55', '17:40']}), encoding='utf-8')
            self.check.load_guards(ini)
        self.addCleanup(setattr, self.check, 'NEVER', None)
        self.addCleanup(setattr, self.check, 'QUIET', None)
        with self.assertRaises(SystemExit):
            self.check.guard('cam-never-1')
        with self.assertRaises(SystemExit):
            self.check.guard('cam-quiet-1', datetime(2026, 1, 1, 17, 0))
        self.check.guard('cam-quiet-1', datetime(2026, 1, 1, 18, 0))
        self.check.guard('cam-target-1')

    def test_only_read_commands_leave(self):
        device = native.Session(dict(ROW)); device.session_id = b'\x01\x02\x03\x04'; device.key = b'k' * 16; device.seed = 1
        device.local_ip = bytes(4)
        with self.check.read_only_commands():
            device.command(0x111040)
            for word in (0x111020, 0x30112, 0x116108, 0x30114):
                with self.assertRaises(SystemExit):
                    device.command(word)
            second = v2_session(); second.session_id = b'\x01\x02\x03\x04'; second.key = b'k' * 16; second.local_ip = bytes(4)
            second.auth_base = 1; second.login_tick = 0
            with self.assertRaises(SystemExit):
                second.command(0x30112)
        device.command(0x30112)  # restored afterwards

    def test_failed_ids_from_gateway_log(self):
        with tempfile.TemporaryDirectory() as folder:
            log = Path(folder) / 'gateway.log'
            log.write_text('archive_download_failed camera=cam id=%s error_class=X reason=incomplete_transfer\n'
                           'archive_download_failed camera=cam id=%s error_class=X reason=network_timeout\n'
                           'archive_download_failed camera=other id=%s error_class=X reason=incomplete_transfer\n'
                           % ('a' * 64, 'b' * 64, 'c' * 64), encoding='utf-8')
            self.assertEqual(self.check.failed_ids(None, [log], 'cam'), {'a' * 64})


if __name__ == '__main__':
    unittest.main()
