# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""microSD path on camera_native_session_v2.SessionV2 (owner decision 2026-11-27).

Loopback fake only (native_sd_test_support.LoopbackCamera, 127.0.0.1): no camera, no DLL.
``TimedCamera`` enforces the auth word the way the real cameras appear to: the SDK form
must follow the elapsed tick seconds; the native ``...0001`` word must encode the elapsed
seconds within 5 s (pyEzvizApi's "session id + delta"), so the frozen word of the October
build is refused with status 151 once the session is older than 5 s. Its clock moves 6 s after every control request, so
a list or a download is older than 10 s before it ends."""
from datetime import datetime, timedelta, timezone
from pathlib import Path
import struct
import tempfile
import threading
import unittest
from unittest.mock import patch
from localcamhub_app.cameras.hikvision import camera_native as native
from localcamhub_app.cameras.hikvision import camera_native_auth as auth
from localcamhub_app.cameras.hikvision import camera_native_auth_sdk as auth_sdk
from localcamhub_app.cameras.hikvision import camera_native_session_v2 as v2
from localcamhub_app.cameras import native_recordings as recordings
from localcamhub_app.cameras import sd_recordings as sd
from native_sd_test_support import LoopbackCamera, ROW, frame, block

MEDIA = b'\0\0\1\xba' + b'synthetic-video' * 400
CHALLENGE = b'0123456789abcdef'
SESSION_ID = b'\1\2\3\4'
NATIVE_SEED = 12345678   # LoopbackCamera's second login reply word
SDK_BASE = 1             # LoopbackCamera's first login reply word


class Ticks:
    def __init__(self):
        self.now = 5000
        self.lock = threading.Lock()

    def __call__(self):
        with self.lock:
            return self.now

    def advance(self, seconds):
        with self.lock:
            self.now += seconds


class TimedCamera(LoopbackCamera):
    def __init__(self, files, media, ticks, *, step=6, refuse_once=(), start_reply=None, **kwargs):
        super().__init__(files, media, **kwargs)
        self.ticks = ticks; self.step = step; self.refuse_once = set(refuse_once); self.start_reply = start_reply
        self.form = None; self.login_tick = None; self.mac = None
        self.logins = 0; self.refused = []; self.sent = []

    def _serve(self, connection):
        state = {}
        try:
            connection.settimeout(30)
            while True:
                header = self._exact(connection, 16)
                if header is None:
                    return
                size, _, word, command = struct.unpack('!4I', header)
                body = self._exact(connection, size - 16) if size > 16 else b''
                if body is None:
                    return
                with self.lock:
                    self.records['commands'].append(command); self.sent.append(command)
                if command == 0x10000:
                    self._login_form(body, state)
                    if not self._reply(connection, command, body, state):
                        return
                    continue
                verdict = self._verdict(word, command, body)
                with self.lock:
                    once = command in self.refuse_once
                    self.refuse_once.discard(command)
                # Time passes before the reply leaves, so the next request is signed later.
                self.ticks.advance(self.step)
                if verdict or once:
                    with self.lock:
                        self.refused.append((command, verdict or 'refuse_once'))
                    if command != 0x30109:  # the camera does not answer a keepalive
                        connection.sendall(frame(0, 151))
                elif command == 0x30103 and self.start_reply is not None:
                    connection.sendall(self.start_reply)
                elif not self._reply(connection, command, body, state):
                    return
        except OSError:
            return
        finally:
            connection.close()

    def _login_form(self, body, state):
        if 'challenge' in state:  # proof packet: the session starts at its reply
            with self.lock:
                self.login_tick = self.ticks(); self.logins += 1
            return
        self.form = 'sdk' if body[:8] == v2.LOGIN_PREFIX else 'native'
        self.mac = body[12:18]

    def _verdict(self, word, command, body):
        if body[4:8] != SESSION_ID or self.login_tick is None:
            return 'unknown_session'
        elapsed = self.ticks() - self.login_tick
        if self.form == 'native':
            encoded = auth.word_elapsed(word, SESSION_ID, NATIVE_SEED, command, CHALLENGE)
            if abs(encoded - elapsed) <= 5:
                return None
            return 'frozen_word_expired' if encoded == 0 else 'auth_word'
        if body[8:14] != self.mac:
            return 'mac'
        words = {auth_sdk.sdk_auth_word(SESSION_ID, command, CHALLENGE, self.mac, SDK_BASE, max(0, elapsed + d), 0)
                 for d in (-1, 0, 1)}
        return None if word in words else 'auth_word'


def scan():
    base = (datetime.now() - timedelta(hours=3)).replace(second=0, microsecond=0)
    base = datetime.fromtimestamp(int(base.timestamp()) // 300 * 300)
    files = {1: [(b'timed01.mp4', base, base + timedelta(minutes=4), 400000)]}
    return files, base.astimezone(timezone.utc) - timedelta(minutes=5), base.astimezone(timezone.utc) + timedelta(minutes=10)


class OldSessionsAreNotRefused(unittest.TestCase):
    def test_list_and_download_older_than_10_seconds(self):
        files, start, end = scan(); ticks = Ticks()
        with patch.object(v2, 'tick_seconds', ticks), TimedCamera(files, MEDIA, ticks) as camera, \
                tempfile.TemporaryDirectory() as folder:
            found = recordings.list_events(ROW, start, end)
            self.assertEqual(len(found), 1)
            target = Path(folder) / 'raw.part'
            written = recordings.download_raw(ROW, found[0], target, 10 ** 7)
            data = target.read_bytes(); self.assertEqual(written, len(data)); self.assertTrue(data.endswith(MEDIA))
        self.assertEqual(camera.form, 'sdk')
        self.assertEqual(camera.refused, [])
        self.assertEqual(camera.logins, 2)  # one per operation: no re-login was needed
        self.assertGreater(ticks.now - 5000, 20)

    def test_the_fake_refuses_a_frozen_native_word_after_5_seconds(self):
        files, start, end = scan(); ticks = Ticks()
        with patch.object(recordings, 'Session', FrozenSession), TimedCamera(files, MEDIA, ticks) as camera:
            with self.assertRaises(sd.RecordingError):
                recordings.list_events(ROW, start, end)
        self.assertEqual(camera.form, 'native')
        self.assertIn('frozen_word_expired', [cause for _, cause in camera.refused])

    def test_native_0001_session_with_the_timed_word_is_not_refused(self):
        # R1: camera_native.Session adds the elapsed tick seconds to the session id.
        files, start, end = scan(); ticks = Ticks()
        with patch.object(native, 'tick_seconds', ticks), patch.object(recordings, 'Session', native.Session), \
                TimedCamera(files, MEDIA, ticks) as camera, tempfile.TemporaryDirectory() as folder:
            found = recordings.list_events(ROW, start, end)
            target = Path(folder) / 'raw.part'
            written = recordings.download_raw(ROW, found[0], target, 10 ** 7)
            self.assertEqual(written, target.stat().st_size)
        self.assertEqual(camera.form, 'native'); self.assertEqual(camera.refused, [])
        self.assertGreater(ticks.now - 5000, 20)


class FrozenSession(native.Session):
    """The October native build: auth word frozen at login."""
    timed_auth = False


class KeepalivesCarryTheTimedWord(unittest.TestCase):
    """R2: during a stalled download every 0x30109 must still be accepted after 10 s."""
    def stalled(self, factory, clock_patch):
        files, start, end = scan(); ticks = Ticks()
        with patch.object(clock_patch[0], clock_patch[1], ticks), patch.object(recordings, 'Session', factory):
            with TimedCamera(files, MEDIA, ticks, media_mode='stall', step=0) as camera, tempfile.TemporaryDirectory() as folder:
                found = recordings.list_events(ROW, start, end)
                camera.sent.clear(); camera.refused.clear(); camera.step = 6
                target = Path(folder) / 'raw.part'
                with patch.object(recordings, 'transfer_timeout', return_value=5.5), self.assertRaises(sd.RecordingError) as raised:
                    recordings.download_raw(ROW, found[0], target, 10 ** 7)
                diagnostic = sd._failure_metadata(raised.exception).get('download_diagnostic', {})
        return camera, diagnostic

    def test_sdk_form_keepalives(self):
        camera, diagnostic = self.stalled(v2.SessionV2, (v2, 'tick_seconds'))
        self.assertGreaterEqual(camera.sent.count(0x30109), 2)
        self.assertEqual(camera.refused, [])
        self.assertEqual(diagnostic.get('cause'), 'network_timeout')

    def test_native_form_keepalives(self):
        camera, diagnostic = self.stalled(native.Session, (native, 'tick_seconds'))
        self.assertGreaterEqual(camera.sent.count(0x30109), 2)
        self.assertEqual(camera.refused, [])
        self.assertGreater(diagnostic.get('seconds_since_login', 0), 10)

    def test_frozen_keepalives_are_refused(self):
        camera, _ = self.stalled(FrozenSession, (native, 'tick_seconds'))
        self.assertIn('frozen_word_expired', [cause for _, cause in camera.refused])


class SameResultsAsTheNativeSession(unittest.TestCase):
    def run_both(self, operation):
        results = []
        for factory in (native.Session, v2.SessionV2):
            with self.subTest(factory=factory.__name__), patch.object(recordings, 'Session', factory):
                results.append(operation())
        return results

    def test_catalog_and_raw_bytes_are_identical(self):
        files, start, end = scan()

        def operation():
            with LoopbackCamera(files, MEDIA) as camera, tempfile.TemporaryDirectory() as folder:
                found = recordings.list_events(ROW, start, end)
                target = Path(folder) / 'raw.part'
                written = recordings.download_raw(ROW, found[0], target, 10 ** 7)
                return found, written, target.read_bytes(), camera.records['ranges'], camera.records['searches']
        native_result, v2_result = self.run_both(operation)
        self.assertEqual(native_result, v2_result)

    def failure(self, options, **download):
        files, start, end = scan()

        def operation():
            with LoopbackCamera(files, MEDIA, **options), tempfile.TemporaryDirectory() as folder:
                found = recordings.list_events(ROW, start, end)
                target = Path(folder) / 'raw.part'
                with self.assertRaises(sd.RecordingError) as raised:
                    recordings.download_raw(ROW, found[0], target, download.get('max_bytes', 10 ** 7))
                self.assertFalse(target.exists())
                error = raised.exception
                diagnostic = dict(sd._failure_metadata(error).get('download_diagnostic') or {})
                # The two runs are seconds apart: the elapsed second may tick in one and not the other.
                elapsed = diagnostic.pop('seconds_since_login', None)
                if elapsed is not None:
                    self.assertIsInstance(elapsed, int); self.assertGreaterEqual(elapsed, 0)
                return type(error), str(error), diagnostic
        return self.run_both(operation)

    def test_device_errors_keep_message_class_and_diagnostic(self):
        for options in ({'open_reply': 'busy'}, {'open_reply': 'denied'}, {'media_mode': 'drop'}):
            with self.subTest(options=options):
                native_result, v2_result = self.failure(options)
                self.assertEqual(native_result, v2_result); self.assertTrue(native_result[2])

    def test_quota_is_unchanged(self):
        native_result, v2_result = self.failure({}, max_bytes=2000)
        self.assertEqual(native_result, v2_result)
        self.assertEqual(native_result[1], 'Filmato oltre lo spazio disponibile.')

    def test_cancellation_is_unchanged(self):
        files, start, end = scan()
        outcomes = []
        for factory in (native.Session, v2.SessionV2):
            stop = threading.Event()
            with patch.object(recordings, 'Session', factory), \
                    LoopbackCamera(files, MEDIA, media_mode='stall', on_media=stop.set), tempfile.TemporaryDirectory() as folder:
                found = recordings.list_events(ROW, start, end)
                target = Path(folder) / 'raw.part'
                with self.assertRaises(sd.RecordingError) as raised:
                    recordings.download_raw(ROW, found[0], target, 10 ** 7, stop=stop)
                self.assertFalse(target.exists())
                outcomes.append((type(raised.exception), str(raised.exception),
                                 sd._failure_metadata(raised.exception).get('download_diagnostic', {}).get('cause')))
        self.assertEqual(outcomes[0], outcomes[1])
        self.assertEqual(outcomes[0][1], 'Scaricamento interrotto.')

    def test_deadline_is_unchanged(self):
        files, start, end = scan()
        outcomes = []
        for factory in (native.Session, v2.SessionV2):
            with patch.object(recordings, 'Session', factory), \
                    LoopbackCamera(files, MEDIA, media_mode='stall') as camera, tempfile.TemporaryDirectory() as folder:
                found = recordings.list_events(ROW, start, end)
                target = Path(folder) / 'raw.part'
                with patch.object(recordings, 'transfer_timeout', return_value=1.5), \
                        self.assertRaises(sd.RecordingError) as raised:
                    recordings.download_raw(ROW, found[0], target, 10 ** 7)
                outcomes.append((type(raised.exception), str(raised.exception),
                                 sd._failure_metadata(raised.exception).get('download_diagnostic', {}).get('cause')))
        self.assertEqual(outcomes[0], outcomes[1])
        self.assertIs(outcomes[0][0], sd.RetryableRecordingError)


class ReloginDuringTransfer(unittest.TestCase):
    def test_refused_open_is_resent_once_and_start_is_sent_once(self):
        files, start, end = scan(); ticks = Ticks()
        with patch.object(v2, 'tick_seconds', ticks), TimedCamera(files, MEDIA, ticks, step=0) as camera, \
                tempfile.TemporaryDirectory() as folder:
            found = recordings.list_events(ROW, start, end)
            camera.refuse_once.add(0x30102)
            camera.sent.clear()
            target = Path(folder) / 'raw.part'
            written = recordings.download_raw(ROW, found[0], target, 10 ** 7)
            self.assertEqual(written, target.stat().st_size)
        control = [c for c in camera.sent if c not in (0x10000, 0x30109)]
        # clock read, OPEN refused (151), re-login, old session logout, OPEN again, START, logout
        self.assertEqual(control, [0x20500, 0x30102, 0x10100, 0x30102, 0x30103, 0x10100])
        self.assertEqual(camera.logins, 3)

    def test_a_refusal_after_start_is_never_resent(self):
        files, start, end = scan(); ticks = Ticks()
        with patch.object(v2, 'tick_seconds', ticks), \
                TimedCamera(files, MEDIA, ticks, step=0, start_reply=frame(0, 151)) as camera, \
                tempfile.TemporaryDirectory() as folder:
            found = recordings.list_events(ROW, start, end)
            camera.sent.clear()
            target = Path(folder) / 'raw.part'
            with self.assertRaises(sd.RecordingError):
                recordings.download_raw(ROW, found[0], target, 10 ** 7)
            self.assertFalse(target.exists())
        self.assertEqual(camera.sent.count(0x30103), 1); self.assertEqual(camera.sent.count(0x30102), 1)
        self.assertEqual(camera.logins, 2)  # list + download: no re-login during the transfer


if __name__ == '__main__':
    unittest.main()
