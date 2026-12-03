# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""TLS connection handling: original SDK (byHttps=1, fixture captured on the loopback bench
by tools/session_tls_conn_bench.py) vs camera_native_session_tls.SessionTls and the
proposed SDK-like close, on the same loopback fake TLS device. No DLL, no camera; the
self-signed certificate is generated in a temporary folder."""
import json
from pathlib import Path
import socket
import ssl
import sys
import tempfile
import time
import unittest

ROOT = Path(__file__).resolve().parents[1]
FIXTURE_DIR = Path(__file__).resolve().parent / 'fixtures'
sys.path.insert(0, str(ROOT / 'tools'))
from localcamhub_app.cameras.hikvision import camera_native as native  # noqa: E402
from localcamhub_app.cameras.hikvision import camera_native_session_tls as tls  # noqa: E402
import session_tls_conn_bench as bench  # noqa: E402
import session_tls_check as check  # noqa: E402

FIXTURE = json.loads((FIXTURE_DIR / 'test_session_tls_conn_sdk_fixtures.json').read_text(encoding='utf-8'))
SDK = FIXTURE['sdk']
ROW = {'host': bench.SYNTHETIC_HOST, 'username': 'synthetic', 'password': 'synthetic-only'}
# True once the diff proposed in docs/integration/pyezvizapi-session.md ("Connessioni TLS")
# is applied (TlsWire.close resets as the SDK); the tests below then expect the SDK picture.
SDK_LIKE_CLOSE = tls.TlsWire.close is not native.Wire.close
TODAY_CLOSE = 'reset_without_close_notify' if SDK_LIKE_CLOSE else 'fin_without_close_notify'


def get_cases(block):
    return {name: case for name, case in block.items() if isinstance(case, dict) and 'connections' in case}


class SdkTlsConnectionsOnTheBench(unittest.TestCase):
    """What HCNetSDK V6.1.9.4 did over TLS on the loopback bench (fixture)."""

    def test_one_connection_at_a_time_login_connection_not_reused(self):
        for name in ('baseline_tls12', 'baseline_tls13'):
            with self.subTest(case=name):
                case = SDK[name]; summary = case['summary']
                self.assertTrue(case['steps']['login']['ok'] and case['steps']['logout']['ok'])
                self.assertTrue(all(step['ok'] for step in case['steps']['burst']))
                self.assertEqual(summary['max_open_at_once'], 1)
                self.assertFalse(summary['login_connection_reused'])
                # login (2 exchanges), 5 GETs, GET after the pause, TestDVRAlive, logout
                self.assertEqual(summary['requests_per_connection'], [2, 1, 1, 1, 1, 1, 1, 1, 1])
                self.assertTrue(all(gap >= 0 for gap in summary['gaps_between_connections']))
                self.assertLess(max(summary['gaps_between_connections'][:5]), .1)  # no pause between requests

    def test_no_tls_session_resumption(self):
        for name in ('baseline_tls12', 'baseline_tls13'):
            with self.subTest(case=name):
                summary = SDK[name]['summary']
                self.assertEqual(set(summary['session_reused']), {False})
                self.assertEqual(set(summary['ticket_offered_len']), {0})  # empty ticket extension only
                self.assertFalse(any(c['hello']['psk_ext'] for c in SDK[name]['connections']))

    def test_client_closes_first_with_a_reset_and_no_close_notify(self):
        for name in ('baseline_tls12', 'baseline_tls13'):
            with self.subTest(case=name):
                summary = SDK[name]['summary']
                self.assertEqual(set(summary['close_kinds']), {'reset_without_close_notify'})
                self.assertEqual(set(summary['closed_by']), {'client'})
                self.assertLess(max(summary['close_after_reply']), .1)
                self.assertTrue(all(c['post_reply_records'] == [] for c in SDK[name]['connections']))

    def test_handshake_timeout_follows_connect_time_and_no_retry(self):
        for tag in ('c3000_a1_r3000', 'c3000_a3_r3000', 'c5000_a1_r8000'):
            block = SDK[tag]; connect = block['timeouts']['connect_ms'] / 1000
            for name, case in get_cases(block).items():
                with self.subTest(block=tag, case=name):
                    connections = case['connections']
                    delay = float(name.rsplit('_', 1)[1]) if '_delay_' in name else None
                    result = case['get'] if name.startswith('get_') else case['login']
                    if name.startswith('get_'):
                        disturbed = connections[1]
                        # login, the disturbed GET connection, logout: never a second GET attempt
                        self.assertEqual([len(c['requests']) for c in connections], [2, int(result['ok']), 1])
                    else:
                        disturbed = connections[0]
                    if delay is not None and delay < connect:
                        self.assertTrue(result['ok'])
                    else:
                        self.assertFalse(result['ok']); self.assertEqual(result['error'], 159)
                    if delay is not None and delay > connect or name.endswith('_silent'):
                        self.assertAlmostEqual(disturbed['client_gave_up_after'], connect, delta=.3)
                        self.assertEqual(disturbed['close_kind'], 'reset_during_handshake')
                    if name.endswith(('_drop', '_reset', '_alert')):
                        self.assertLess(result['seconds'], .5)  # refusal reported at once
                    if name.startswith('login_'):
                        self.assertEqual(len(connections), 1 if not result['ok'] else 2)

    def test_default_handshake_timeout_without_retry(self):
        defaults = SDK['sdk_default_timeouts']
        login, get = defaults['login_handshake_silent'], defaults['get_handshake_silent']
        self.assertEqual(login['login']['error'], 159); self.assertEqual(get['get']['error'], 159)
        self.assertEqual(len(login['connections']), 1)  # no second login attempt
        self.assertEqual([len(c['requests']) for c in get['connections']], [2, 0, 1])  # login, stalled GET, logout
        for connection in (login['connections'][0], get['connections'][1]):
            self.assertAlmostEqual(connection['client_gave_up_after'], 3.5, delta=.3)
            self.assertEqual(connection['close_kind'], 'reset_during_handshake')

    def test_cipher_offer_and_negotiation(self):
        hello = SDK['baseline_tls12']['connections'][0]['hello']
        self.assertTrue(hello['offers_tls13'] and hello['extended_master_secret'])
        self.assertGreater(hello['rsa_key_exchange_suites'], 0)  # static RSA offered, unlike Python's default
        self.assertEqual(FIXTURE['session_tls']['baseline_tls12']['connections'][0]['hello']['rsa_key_exchange_suites'], 0)
        self.assertEqual(SDK['baseline_tls12']['connections'][0]['tls_version'], 'TLSv1.2')

    def test_emulated_one_slot_devices(self):
        # Hypotheses, not cameras: the SDK needs a device that frees its TLS worker on a reset.
        freed_by_notify = SDK['one_slot_freed_by_close_notify']['steps']
        self.assertTrue(freed_by_notify['login']['ok'])
        self.assertEqual({s['error'] for s in freed_by_notify['burst']}, {159})
        stuck_after_fin = SDK['one_slot_stuck_after_fin']['steps']
        self.assertTrue(all(s['ok'] for s in stuck_after_fin['burst']) and stuck_after_fin['get_after_pause']['ok'])


class Fixture(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.folder = tempfile.TemporaryDirectory()
        cls.cert, cls.key, cls.pin = bench.self_signed(cls.folder.name, 'tls-conn-test')

    @classmethod
    def tearDownClass(cls):
        cls.folder.cleanup()

    def device(self, **kwargs):
        return bench.TlsConnDevice(bench.server_context(self.cert, self.key), hold=5.0, **kwargs)

    def short_run(self, cls, device, gets=2):
        """login, ``gets`` GETs, logout; GET results (True or the error class name)."""
        results = []
        with bench.patch.object(tls.socket, 'create_connection', device.connect):
            session = cls(ROW, pin_sha256=self.pin); session.login(); session.deadline = float('inf')
            for _ in range(gets):
                try:
                    with session.wire() as wire:
                        wire.send(session.command(bench.TIME_GET)); results.append(wire.frame()[1] == 1)
                except native.NativeError as error:
                    results.append(type(error).__name__)
            session.close()
        time.sleep(.2); device.wait_idle()
        return results, device.report()


class SessionTlsAgainstTheSdk(Fixture):
    def test_current_session_tls_closes_with_fin_unlike_the_sdk(self):
        with self.device() as device:
            results, connections = self.short_run(tls.SessionTls, device)
        self.assertEqual(results, [True, True])
        summary = bench.connection_summary(connections)
        self.assertEqual(set(summary['close_kinds']), {TODAY_CLOSE})
        self.assertEqual(set(summary['close_kinds']) == set(SDK['baseline_tls12']['summary']['close_kinds']), SDK_LIKE_CLOSE)
        # what already matches the SDK: one at a time, login connection closed, no resumption
        self.assertEqual(summary['max_open_at_once'], 1); self.assertFalse(summary['login_connection_reused'])
        self.assertEqual(summary['requests_per_connection'], [2, 1, 1, 1])
        self.assertEqual(set(summary['session_reused']), {False}); self.assertEqual(set(summary['ticket_offered_len']), {0})

    def test_proposed_close_matches_the_sdk(self):
        for maximum in (ssl.TLSVersion.TLSv1_2, ssl.TLSVersion.TLSv1_3):
            with self.subTest(maximum=maximum), bench.TlsConnDevice(bench.server_context(self.cert, self.key, maximum)) as device:
                results, connections = self.short_run(bench.ProposedSessionTls, device)
                self.assertEqual(results, [True, True])
                summary = bench.connection_summary(connections)
                self.assertEqual(set(summary['close_kinds']), set(SDK['baseline_tls12']['summary']['close_kinds']))
                self.assertEqual(set(summary['closed_by']), {'client'})
                self.assertEqual(summary['max_open_at_once'], 1); self.assertEqual(set(summary['session_reused']), {False})

    def test_worker_stuck_after_fin_reproduces_the_c90_picture(self):
        # Emulated device: one TLS worker, freed at once by a reset or a close_notify, held
        # after a plain FIN. Current SessionTls: login ok, then every GET fails (as the C90).
        options = dict(slot=True, slot_release='reset_or_close_notify', slot_busy='reset')
        with self.device(**options) as device:
            results, _ = self.short_run(tls.SessionTls, device)
        self.assertEqual(results, [True, True] if SDK_LIKE_CLOSE else ['NativeNetworkError', 'NativeNetworkError'])
        with self.device(**options) as device:
            results, _ = self.short_run(bench.ProposedSessionTls, device)
        self.assertEqual(results, [True, True])  # as the SDK in the same emulation

    def test_handshake_timeout_of_session_tls(self):
        # SessionTls waits up to 5 s for the handshake (the SDK: its connect time, 3 s on the bench).
        with self.device(policy=lambda index, record: 'silent' if index == 1 else 'ok') as device:
            with bench.patch.object(tls.socket, 'create_connection', device.connect):
                session = tls.SessionTls(ROW, pin_sha256=self.pin); session.login()
                session.deadline = time.monotonic() + 1.0
                started = time.monotonic()
                with self.assertRaises(native.NativeNetworkError):
                    with session.wire() as wire:
                        wire.send(session.command(bench.TIME_GET)); wire.frame()
                self.assertLess(time.monotonic() - started, 2.0)  # bounded by the session deadline
            device.wait_idle()
        self.assertEqual(device.report()[1]['close_kind'], 'fin_during_handshake')


class PhysicalCheckCloseVariants(Fixture):
    def test_probe_closes_as_asked(self):
        expected = {'fin': 'fin_without_close_notify', 'reset': 'reset_without_close_notify', 'notify': 'close_notify_then_fin'}
        for close, kind in expected.items():
            with self.subTest(close=close), self.device() as device, \
                    check.destination(bench.SYNTHETIC_HOST, tls.DEFAULT_TLS_PORT, connect=device.connect):
                result = check.probe(bench.SYNTHETIC_HOST, tls.DEFAULT_TLS_PORT, close=close)
                self.assertTrue(result['tls_accepted']); self.assertEqual(result['certificate_sha256'], self.pin)
                time.sleep(.2); device.wait_idle()
                self.assertEqual(device.report()[0]['close_kind'], kind)

    def test_session_variants_through_the_guard(self):
        options = dict(slot=True, slot_release='reset_or_close_notify', slot_busy='reset')
        # 'fin' really closes the session connections with FIN (FinSessionTls): the emulated
        # one-worker device stays busy, as the C90 picture; 'reset' is the module as it is.
        for close, ok in (('fin', False), ('reset', True), ('notify', True)):
            log, events = [], []
            with self.subTest(close=close), self.device(**options) as device, \
                    check.destination(bench.SYNTHETIC_HOST, tls.DEFAULT_TLS_PORT, connect=device.connect, events=events):
                with self.assertRaises(check.Refused):
                    socket.create_connection((bench.SYNTHETIC_HOST, 8000))
                run = check.session_run(ROW, tls.DEFAULT_TLS_PORT, self.pin, (0, 1), sleep=lambda s: None, log=log,
                                        events=events, close=close)
                self.assertEqual(run['login'], {'ok': True}); self.assertEqual(run['close'], close)
                for item in run['checks']:
                    self.assertEqual(item['connects'], [True])
                    if ok:
                        self.assertEqual(item['get']['status'], 1); self.assertEqual(item['sent'], ['0x20500'])
                    else:
                        self.assertEqual(item['get'], {'error': 'NativeNetworkError'}); self.assertEqual(item['sent'], [])
                self.assertTrue(set(log) <= {('sent', c) for c in check.ALLOWED})
                device.wait_idle()

    def test_each_close_variant_closes_the_session_connections_as_named(self):
        expected = {'reset': 'reset_without_close_notify', 'fin': 'fin_without_close_notify',
                    'notify': 'close_notify_then_fin'}
        self.assertIs(check.SESSIONS['reset'], tls.SessionTls)
        for close, kind in expected.items():
            with self.subTest(close=close), self.device() as device:
                results, connections = self.short_run(check.SESSIONS[close], device)
                self.assertEqual(results, [True, True])
                self.assertEqual(set(bench.connection_summary(connections)['close_kinds']), {kind})

    def test_default_close_is_the_module(self):
        import inspect
        self.assertEqual(inspect.signature(check.probe).parameters['close'].default, 'reset')
        self.assertEqual(inspect.signature(check.session_run).parameters['close'].default, 'reset')

    def test_settle_and_close_arguments_are_bounded(self):
        out = str(Path(tempfile.gettempdir()) / 'tls_check_never_written.json')
        for extra in (['--close', 'abort'], ['--settle', '500']):
            with self.subTest(extra=extra), self.assertRaises(SystemExit):
                check.main(['--ini', 'missing.ini', '--camera', 'c', '--output', out, '--owner-go-ahead'] + extra)


class PartialBenchRun(unittest.TestCase):
    def test_fixture_session_tls_part_is_the_module_as_it_is(self):
        kinds = set(FIXTURE['session_tls']['baseline_tls12']['summary']['close_kinds'])
        self.assertEqual(kinds, {TODAY_CLOSE})
        self.assertEqual(set(FIXTURE['fin_close']['baseline_tls12']['summary']['close_kinds']), {'fin_without_close_notify'})

    def test_only_session_tls_keeps_the_sdk_part(self):
        fresh = {'source': 's', 'times': 't', 'device': 'd', 'captured_utc': 'NOW'}
        with tempfile.TemporaryDirectory() as folder:
            output = Path(folder) / 'fixture.json'
            self.assertIs(bench.partial_base(fresh, 'session_tls', output, 'NOW'), fresh)  # no file yet
            output.write_text(json.dumps({'sdk': {'x': 1}, 'dll_sha256': 'h', 'session_tls': {'old': 1},
                                          'captured_utc': 'THEN', 'source': 'old'}), encoding='utf-8')
            data = bench.partial_base(fresh, 'session_tls', output, 'NOW')
            self.assertEqual(data['sdk'], {'x': 1}); self.assertEqual(data['dll_sha256'], 'h')
            self.assertNotIn('session_tls', data); self.assertEqual(data['source'], 's')
            self.assertEqual(data['captured_utc_parts']['sdk'], 'THEN')
            self.assertEqual(data['captured_utc_parts']['session_tls'], 'NOW')
            data = bench.partial_base(fresh, 'sdk', output, 'NOW')
            self.assertNotIn('sdk', data); self.assertEqual(data['session_tls'], {'old': 1})
            self.assertEqual(bench.partial_base(fresh, None, output, 'NOW'), fresh)  # full run starts afresh


if __name__ == '__main__':
    unittest.main()
