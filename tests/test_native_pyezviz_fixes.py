# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Correzioni da confronto pyEzvizApi (2026-11-27) su camera_native: R1, R2, R5, R9/R10, R11.

Solo telecamere finte su loopback (native_control_test_support.FakeCamera) o socket finti
in memoria: nessuna telecamera reale, nessuna DLL. Il tempo e' simulato."""
from datetime import datetime
import struct
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch
from localcamhub_app.cameras import camera_control as control
from localcamhub_app.cameras.hikvision import camera_native as native
from localcamhub_app.cameras.hikvision import camera_native_auth as auth
from localcamhub_app.cameras.hikvision import camera_native_control_session as control_session
from localcamhub_app.cameras.hikvision import camera_native_errors as errors
from localcamhub_app.cameras import native_recordings as recordings
from localcamhub_app.cameras import sd_recordings as sd
from native_control_test_support import ROW, FakeCamera, FakeSDK, public, no_vendor_sdk
import native_control_test_support as support
import native_sd_test_support as sd_support

TIME_GET = 0x20500
CLOCK_BLOB = {TIME_GET: struct.pack('!6I', 2026, 11, 27, 10, 0, 0)}


def frame(size, word, status, fourth=0, body=b''):
    return struct.pack('!4I', size, word, status, fourth) + body


class Socket:
    """Socket finto in memoria per Wire."""
    def __init__(self, data=b''):
        self.data = bytearray(data); self.sent = []; self.closed = False; self.options = []
    def recv(self, count):
        if not self.data:
            return b''
        out = bytes(self.data[:count]); del self.data[:count]; return out
    def sendall(self, data): self.sent.append(bytes(data))
    def settimeout(self, value): pass
    def setsockopt(self, *args): self.options.append(args)
    def getsockname(self): return ('192.0.2.10', 12345)
    def shutdown(self, how): pass
    def close(self): self.closed = True


def wire_with(data):
    fake = Socket(data)
    with patch.object(native.socket, 'create_connection', return_value=fake):
        return native.Wire(ROW['host'], time.monotonic() + 10), fake


def hand_session(**row):
    session = native.Session(dict(ROW, **row))
    session.session_id = b'\1\2\3\4'; session.key = b'0123456789abcdef'; session.seed = 12345678; session.local_ip = b'\12\2\0\300'
    return session


class SharedClock:
    """Secondi interi condivisi da client (tick) e telecamera finta."""
    def __init__(self, start=1000, step=0):
        self.now = start; self.step = step; self.lock = threading.Lock()
    def client(self):
        with self.lock:
            self.now += self.step; return self.now
    def camera(self):
        with self.lock:
            return self.now
    def camera_step(self):
        # La telecamera avanza di ``step`` a ogni login e a ogni comando ricevuto.
        with self.lock:
            self.now += self.step; return self.now


class TimedWord(unittest.TestCase):
    """R1: addendo = id sessione + secondi interi dal secondo reply del login."""
    def test_word_encodes_the_seconds_since_login(self):
        session = hand_session(); session.login_tick = 100; session.ticks = lambda: 112
        packet = session.command(TIME_GET)
        auth_value = struct.unpack_from('!I', packet, 8)[0]
        self.assertEqual(auth.word_elapsed(auth_value, session.session_id, session.seed, TIME_GET, session.key), 12)
        self.assertEqual(auth_value, auth.auth_word(session.session_id, session.seed, TIME_GET, session.key, auth.timed_addend(session.session_id, 12)))
        session.timed_auth = False
        frozen = struct.unpack_from('!I', session.command(TIME_GET), 8)[0]
        self.assertEqual(frozen, auth.auth_word(session.session_id, session.seed, TIME_GET, session.key))  # ottobre

    def test_hand_built_session_keeps_the_login_word(self):
        session = hand_session()
        self.assertEqual(session.elapsed(), 0)
        self.assertEqual(struct.unpack_from('!I', session.command(TIME_GET), 8)[0],
                         auth.auth_word(session.session_id, session.seed, TIME_GET, session.key))

    def test_fake_camera_accepts_five_seconds_of_tolerance_and_refuses_with_151(self):
        with FakeCamera() as camera:
            ident, seed = b'\1\2\3\4', 77; camera.sessions[ident] = seed; camera.login_times[ident] = 0.0
            camera.clock = lambda: 20.0
            word = lambda elapsed: auth.auth_word(ident, seed, TIME_GET, support.CHALLENGE, auth.timed_addend(ident, elapsed))
            self.assertEqual([camera.check_auth(ident, seed, TIME_GET, word(e)) for e in (15, 20, 25, 14, 26, 0)],
                             ['ok', 'ok', 'ok', 'late', 'late', 'late'])
            self.assertEqual(camera.check_auth(ident, seed, TIME_GET, word(20) ^ 0x5A5A0000), 'bad')

    def test_reads_more_than_10_seconds_after_login_are_accepted(self):
        clock = SharedClock()
        with patch.object(native, 'tick_seconds', clock.client), FakeCamera(blobs=CLOCK_BLOB) as camera:
            camera.clock = clock.camera
            session = native.Session(ROW).login()
            for _ in range(3):
                clock.now += 12; self.assertEqual(session.clock(), datetime(2026, 11, 27, 10))
            session.close()
        self.assertEqual((camera.late_auth, camera.bad_auth, camera.logins, camera.logouts), (0, 0, 1, 1))
        self.assertEqual(session.logout_status, 1)

    def test_frozen_word_gets_151_and_a_read_logs_in_once_more(self):
        clock = SharedClock()
        with patch.object(native, 'tick_seconds', clock.client), FakeCamera(blobs=CLOCK_BLOB) as camera:
            camera.clock = clock.camera
            session = native.Session(ROW); session.timed_auth = False; session.login()
            clock.now += 12
            self.assertEqual(session.clock(), datetime(2026, 11, 27, 10))  # 151, nuovo login, nuova lettura
            self.assertEqual((session.renewals, camera.late_auth, camera.logins), (1, 2, 2))  # GET e logout fuori tempo
            clock.now += 12
            with patch.object(native.Session, 'renew', return_value=False):
                with self.assertRaises(native.NativeSessionInvalid) as raised:
                    session.clock()
            self.assertEqual((raised.exception.status, raised.exception.sdk_error), (151, 151))
            self.assertEqual(errors.native_outcome(raised.exception), errors.SESSION_INVALID)
            session.close()

    def test_native_settings_session_past_its_first_10_seconds(self):
        # camera_control con sessione nativa: ogni comando parte 4 s dopo il precedente.
        request = {'action': 'read', 'lens': 1}
        fake = FakeSDK(model='C6N')
        with fake.installed():
            expected = public(control.run(dict(ROW), request, _native_settings=False))
        for timed in (True, False):
            clock = SharedClock(step=4)
            with patch.object(native, 'tick_seconds', clock.camera), patch.object(control_session.ControlSession, 'timed_auth', timed), \
                    FakeCamera(model='C6N') as camera, \
                    patch.object(control, 'settings_session', side_effect=lambda row: control_session.session(row)), \
                    no_vendor_sdk('SDK caricato'):
                camera.clock = clock.camera_step
                try:
                    actual = public(control.run(dict(ROW), request, _native_settings=True))
                except sd.RecordingError as error:
                    actual = str(error)
            with self.subTest(timed=timed):
                if timed:
                    self.assertEqual(actual, expected); self.assertEqual(camera.late_auth, 0)
                    self.assertGreater(clock.now - 1000, 10)
                else:
                    self.assertNotEqual(actual, expected); self.assertGreater(camera.late_auth, 0)


class DownloadDiagnostics(unittest.TestCase):
    """R2 e blocco 19: numeri nella diagnostica, mai testo del dispositivo."""
    HEADER = struct.pack('!4I', 524288, 20, 500, 40) + b'IMKH' + b'\0' * 36
    OPEN = frame(16, 0x29000000, 1)
    PAYLOAD = b'\0\0\1\xba' + b'video' * 400

    def download(self, tail, session=None):
        session = session or hand_session()
        session.login_tick = 500; session.ticks = lambda: 517
        fake = Socket(self.OPEN + sd_support.block(19, self.HEADER) + tail)
        with tempfile.TemporaryDirectory() as folder, patch.object(native.socket, 'create_connection', return_value=fake):
            target = Path(folder) / 'video.part'
            try:
                return session.download(1, datetime(2026, 1, 1), datetime(2026, 1, 1, 0, 0, 20), target, 10 ** 6), session
            except native.NativeError as error:
                return error, session

    def test_unexpected_block_keeps_kind_size_and_seconds(self):
        error, _ = self.download(sd_support.block(20, self.PAYLOAD) + sd_support.block(22, b'abc'))
        diagnostic = error.download_diagnostic
        self.assertEqual((diagnostic['cause'], diagnostic['unexpected_kind'], diagnostic['unexpected_size'], diagnostic['seconds_since_login']),
                         ('invalid_block', 22, 11, 17))
        self.assertEqual(str(error), 'La telecamera non ha completato il filmato SD: riprovare.')
        self.assertEqual(sd.download_diagnostic(diagnostic), diagnostic)  # passa la lista ammessa

    def test_announced_values_and_a_second_header_block(self):
        # As the SDK (tools/sd_download_bench.py, cases second_header_*): a further header block
        # is written (its IMKH part) and the stream goes on; here the stream then ends without
        # the end block, so the download fails on the closed connection.
        error, _ = self.download(sd_support.block(20, self.PAYLOAD) + sd_support.block(19, self.HEADER))
        diagnostic = error.download_diagnostic
        self.assertEqual((diagnostic['announced_bytes'], diagnostic['announced_seconds'], diagnostic['announced_frames']), (524288, 20, 500))
        self.assertTrue(diagnostic['second_header']); self.assertEqual(diagnostic['cause'], 'connection_closed')
        self.assertEqual(diagnostic['raw_bytes'], 40 + len(self.PAYLOAD) + 40)
        self.assertEqual(sd.download_diagnostic(diagnostic), diagnostic)  # still passes the allowlist

    def test_second_header_then_end_block_completes(self):
        written, session = self.download(sd_support.block(20, self.PAYLOAD) + sd_support.block(19, self.HEADER) + sd_support.block(21))
        self.assertEqual(written, 40 + len(self.PAYLOAD) + 40)
        self.assertEqual((session.last_download['cause'], session.last_download['second_header']), ('completed', True))

    def test_success_keeps_announced_against_received(self):
        written, session = self.download(sd_support.block(20, self.PAYLOAD) + sd_support.block(21))
        self.assertEqual(written, 40 + len(self.PAYLOAD))
        last = session.last_download
        self.assertEqual((last['cause'], last['announced_bytes'], last['raw_bytes'], last['seconds_since_login']), ('completed', 524288, written, 17))

    def test_end_cause_and_control_status(self):
        # Diff 2 di docs/integration/pyezvizapi-sd.md: messaggio, motivo e classe invariati.
        for tail, cause, status in ((sd_support.block(21), 'empty_stream', None),
                                    (sd_support.block(20, b'v' * 10) + sd_support.block(21), 'short_stream', None),
                                    (sd_support.block(20, self.PAYLOAD) + frame(16, 1, 151), 'control_frame', 151),
                                    (sd_support.block(20, self.PAYLOAD) + sd_support.block(22, b'abc'), 'invalid_block', None)):
            with self.subTest(cause=cause):
                error, _ = self.download(tail)
                self.assertIsInstance(error, native.NativeNetworkError)
                self.assertEqual(str(error), 'La telecamera non ha completato il filmato SD: riprovare.')
                diagnostic = error.download_diagnostic
                self.assertEqual((diagnostic['cause'], diagnostic['end_cause'], diagnostic.get('control_status')), ('invalid_block', cause, status))
                self.assertEqual(sd.download_diagnostic(diagnostic), diagnostic)
        base = {'phase': 'native_receive', 'cause': 'invalid_block'}
        self.assertIsNone(sd.download_diagnostic({**base, 'end_cause': 'other'}))
        self.assertIsNone(sd.download_diagnostic({**base, 'control_status': 2 ** 16 + 1}))

    def test_allowlist_drops_non_numeric_values(self):
        base = {'phase': 'native_receive', 'cause': 'invalid_block'}
        for bad in ({'unexpected_kind': '22'}, {'seconds_since_login': -1}, {'announced_bytes': 2 ** 32}, {'second_header': 1}):
            self.assertIsNone(sd.download_diagnostic({**base, **bad}), bad)

    def test_keepalive_is_signed_with_the_timed_word(self):
        session = hand_session(); session.login_tick = 500; now = [500]; session.ticks = lambda: now[0]
        packets = []
        class Quiet(Socket):
            def sendall(self, data):
                super().sendall(data); packets.append(bytes(data))
            def recv(self, count):
                if not self.data:
                    now[0] += 7; raise native.socket.timeout()
                return super().recv(count)
        fake = Quiet(self.OPEN + sd_support.block(19, self.HEADER))
        clock = [0.0]
        def monotonic():
            clock[0] += .5; return clock[0]
        with tempfile.TemporaryDirectory() as folder, patch.object(native.socket, 'create_connection', return_value=fake), \
                patch.object(native.time, 'monotonic', monotonic):
            session.deadline = 40
            with self.assertRaises(native.NativeError):
                session.download(1, datetime(2026, 1, 1), datetime(2026, 1, 1, 0, 0, 20), Path(folder) / 'v.part', 10 ** 6)
        keepalives = [p for p in packets if struct.unpack_from('!I', p, 12)[0] == 0x30109]
        self.assertTrue(keepalives)
        encoded = [auth.word_elapsed(struct.unpack_from('!I', p, 8)[0], session.session_id or b'\1\2\3\4', 12345678, 0x30109, b'0123456789abcdef')
                   for p in keepalives]
        self.assertGreater(max(encoded), 10, encoded)


class Logout(unittest.TestCase):
    """R5: lo stato del logout e' registrato, non solleva."""
    def test_status_other_than_1_is_recorded_and_logged(self):
        with FakeCamera(status={0x10100: 0}) as camera:
            session = native.Session(ROW).login()
            with self.assertLogs(native.log, 'WARNING') as logs:
                session.close()
        self.assertEqual(session.logout_status, 0); self.assertIsNone(session.session_id)
        self.assertIn('potrebbe restare aperta', logs.output[0]); self.assertNotIn(ROW['host'], logs.output[0])

    def test_no_reply_is_recorded_as_none(self):
        with FakeCamera(close={0x10100}) as camera:
            session = native.Session(ROW).login()
            with self.assertLogs(native.log, 'WARNING'):
                session.close()
        self.assertIsNone(session.logout_status)

    def test_logout_is_sent_after_cancellation(self):
        # Prima: Wire.check rifiutava il logout con stop impostato e la sessione restava aperta.
        from localcamhub_app.cameras.hikvision import camera_native_session_v2 as v2
        for factory in (native.Session, v2.SessionV2):
            stop = threading.Event()
            with self.subTest(factory=factory.__name__), FakeCamera() as camera:
                session = factory(ROW, stop=stop)
                if factory is native.Session:
                    session.login()
                    stop.set(); session.close()
                    self.assertEqual((camera.logouts, session.logout_status), (1, 1))
                else:
                    # La telecamera finta parla solo ...0001: si verifica che il logout parta.
                    session.session_id = b'\1\2\3\4'; session.key = support.CHALLENGE; session.local_ip = b'\1\0\0\x7f'
                    session.mac = bytes(6); session.auth_base = 0; session.login_tick = session.ticks(); session._logged_in = True
                    stop.set(); session.close()
                    self.assertIn(0x10100, camera.commands())
                self.assertIs(session.stop, stop); self.assertIsNone(session.session_id)

    def test_status_1(self):
        with FakeCamera() as camera:
            session = native.Session(ROW).login(); session.close()
        self.assertEqual(session.logout_status, 1); self.assertEqual(camera.logouts, 1)


class Replies(unittest.TestCase):
    """R9/R10 secondo l'SDK (banco 2026-11-27): stato prima della dimensione, ACK solo da 16 byte."""
    def ack(self, data, **options):
        wire, _ = wire_with(data)
        return native.read_ack(wire, **options)

    def test_ack_shapes(self):
        self.assertEqual(self.ack(frame(16, 1, 1)), (1, 0, b''))
        self.assertEqual(self.ack(frame(16, 0x77, 1)), (0x77, 0, b''))   # seconda parola ignorata
        self.assertEqual(self.ack(frame(16, 151, 1, 5)), (151, 5, b''))  # quarta parola 5 accettata
        for data in (frame(0, 1, 1), frame(8, 1, 1), frame(15, 1, 1), frame(16, 1, 1, 7), frame(20, 1, 1, 0, b'abcd')):
            with self.subTest(data=data.hex()), self.assertRaises(native.NativeAckError) as raised:
                self.ack(data)
            self.assertEqual(raised.exception.sdk_error, 43)
        self.assertEqual(self.ack(frame(24, 1, 1, 0, bytes(8)), payloads=(bytes(8),)), (1, 0, bytes(8)))

    def test_status_is_checked_before_the_size(self):
        for size in (0, 8, 16):
            with self.subTest(size=size), self.assertRaises(native.NativeSessionInvalid) as raised:
                self.ack(frame(size, 1, 151))
            self.assertEqual(raised.exception.sdk_error, 151)
        # Solo 151/30/34 vengono prima della dimensione: con 13 o 14 una dimensione corta e' 43.
        for status in (13, 14):
            with self.assertRaises(native.NativeAckError):
                self.ack(frame(8, 1, status))
        with self.assertRaises(native.NativeStatusError) as raised:
            self.ack(frame(16, 1, 14))
        self.assertEqual((raised.exception.status, raised.exception.sdk_error), (14, 11))
        for size in (0, 8):
            wire, _ = wire_with(frame(size, 1, 151))
            self.assertEqual(wire.frame(), (1, 151, 0, b''))  # non piu' "Intestazione SD non valida"
        for data in (frame(8, 1, 1), frame(0, 1, 1), frame(8, 1, 13)):
            wire, _ = wire_with(data)
            with self.assertRaises(native.NativeError):
                wire.frame()
        wire, _ = wire_with(frame(0, 1, 1))
        self.assertEqual(wire.frame(short_ack=True), (1, 1, 0, b''))  # ACK della ricerca

    def test_sdk_status_map(self):
        expected = {0: 9, 2: 2, 3: 1, 4: 2, 5: 13, 6: 6, 7: 4, 8: 15, 9: 16, 10: 16, 11: 20, 12: 19, 13: 23, 14: 11, 15: 18, 16: 22,
                    17: 14, 18: 5, 19: 19, 20: 20, 21: 21, 22: 48, 23: 49, 24: 24, 25: 25, 30: 47, 34: 55}
        self.assertEqual({s: errors.sdk_status_error(s) for s in expected}, expected)
        self.assertEqual([errors.sdk_status_error(s) for s in (99, 150, 151, 152, 153, 200, 1000, 26, 300)],
                         [99, 150, 151, 152, 153, 200, 1000, None, None])

    def test_read_with_status_other_than_1_and_a_body_is_an_error(self):
        session = hand_session()
        fake = Socket(frame(40, 5, 13, 0, struct.pack('!6I', 2026, 1, 1, 0, 0, 0)))
        with patch.object(native.socket, 'create_connection', return_value=fake), self.assertRaises(native.NativeStatusError) as raised:
            session.clock()
        self.assertEqual((raised.exception.status, raised.exception.sdk_error), (13, 23))

    def test_151_is_a_session_problem_never_unsupported(self):
        for context in (errors.READ, errors.ABILITY):
            self.assertEqual(errors.status_outcome(151, 0, context), errors.SESSION_INVALID)
        self.assertEqual(errors.status_outcome(13, 0, errors.ABILITY), errors.UNSUPPORTED)
        translated = errors.translate(native.NativeSessionInvalid(native.SESSION_INVALID_MESSAGE, 151), errors.READ)
        self.assertIsInstance(translated, sd.RetryableRecordingError); self.assertNotIsInstance(translated, errors.UnsupportedReply)
        saved = errors.translate(native.NativeSessionInvalid(native.SESSION_INVALID_MESSAGE, 151), errors.SAVE)
        self.assertNotIsInstance(saved, sd.RetryableRecordingError)  # un SET non si ripete


class Identity(unittest.TestCase):
    """R11: seriale del login (4:52) contro quello registrato nella riga."""
    SERIAL = b'CS-C6N-A0-1C2WFR20201011AAWRF12345678'

    def test_registered_serial(self):
        for registered, accepted in (('', True), ('F12345678', True), ('f12345678', True), (self.SERIAL.decode(), True),
                                     ('F99999999', False)):
            with self.subTest(registered=registered), FakeCamera(serial=self.SERIAL) as camera:
                if accepted:
                    session = native.Session(dict(ROW, serial=registered)).login()
                    self.assertEqual(session.login_serial, self.SERIAL); session.close()
                else:
                    with self.assertRaises(native.NativeIdentityError) as raised:
                        native.Session(dict(ROW, serial=registered)).login()
                    self.assertEqual(str(raised.exception), 'La telecamera a questo indirizzo non è quella configurata.')
                    self.assertEqual(camera.logouts, 1)  # la sessione aperta viene chiusa
                    self.assertEqual(errors.native_outcome(raised.exception), errors.WRONG_DEVICE)
                    self.assertNotIsInstance(errors.translate(raised.exception, errors.LOGIN), sd.RetryableRecordingError)

    def test_long_42_character_login_serial(self):
        """The H8c answers a 42-character serial (model, date, serial; physical check with
        pyEzvizApi 2026-11-27): the registered 9-character EZVIZ serial is its suffix."""
        long_serial = b'CS-H8c-R100-1J5WKFL4G20230601CCWRBA1234567'
        self.assertEqual(len(long_serial), 42)
        for registered, accepted in (('BA1234567', True), ('ba1234567', True), (long_serial.decode(), True),
                                     ('BA1234568', False), ('CS-H8c-R100', False)):
            with self.subTest(registered=registered), FakeCamera(serial=long_serial):
                if accepted:
                    session = native.Session(dict(ROW, serial=registered)).login()
                    self.assertEqual(session.login_serial, long_serial); session.close()
                else:
                    with self.assertRaises(native.NativeIdentityError):
                        native.Session(dict(ROW, serial=registered)).login()

    def test_invalid_registered_serial_is_a_configuration_error(self):
        for value in ('x' * 49, 'a\nb', 5):
            with self.subTest(value=value), self.assertRaisesRegex(native.NativeError, 'non configurato'):
                native.Session(dict(ROW, serial=value))

    def test_microsd_path_with_session_v2_checks_the_serial(self):
        files = {1: []}
        with sd_support.LoopbackCamera(files, b'') as camera:
            with self.assertRaisesRegex(sd.RecordingError, 'non è quella configurata'):
                recordings.list_events(dict(sd_support.ROW, serial='F12345678'), datetime(2026, 1, 1).astimezone(), datetime(2026, 1, 1, 1).astimezone())
            self.assertIn(0x10100, camera.records['commands'])
            self.assertNotIn(0x111040, camera.records['commands'])


if __name__ == '__main__':
    unittest.main()
