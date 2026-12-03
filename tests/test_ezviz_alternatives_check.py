# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""tools/ezviz_alternatives_check.py on loopback only: read-only guard, plan, stop rules
and reports without values or identities. The owner runs the tool on a camera only
after an explicit go-ahead; this suite never does."""
import contextlib
import importlib.util
import io
import json
from pathlib import Path
import socket
import struct
import tempfile
import unittest
from localcamhub_app.cameras.hikvision import camera_native_ezviz_isapi as ez
from native_control_test_support import ROW, frame
from test_native_config import ConfigCamera

HERE = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location('ezviz_alternatives_check', HERE / 'tools' / 'ezviz_alternatives_check.py')
tool = importlib.util.module_from_spec(SPEC); SPEC.loader.exec_module(tool)


def descriptor(payload):
    return struct.pack('<3I', 12 + len(payload), 0, 1) + payload


def packet(command, tail=b''):
    return struct.pack('!4I', 32 + len(tail), 0x63000000, 0, command) + bytes(16) + tail


def services(body):
    line = body[16 + 20:].decode('ascii').rstrip('\r\n')
    if line == 'GET ' + ez.BY_NAME['services_switch'].path:
        return frame(7, 1, descriptor(b'{"servicesSwitch":{"hiksdk":1,"web":1,"rtsp":1}}'))
    if line == 'GET /ISAPI/Smart/capabilities':
        return frame(7, 1, descriptor(b'<SmartCap><isSupportIntrusion>true</isSupportIntrusion></SmartCap>'))
    return frame(0, 13)


class Guard(unittest.TestCase):
    def test_allowlist_is_disjoint_from_every_write_or_control_word(self):
        self.assertFalse(tool.ALLOWED & tool.DENIED)
        self.assertEqual(tool.TAILS, ez.known_tails())
        for word in (0x117001, 0x117002, 0x117003, 0x30200, 0x30203, 0x111020, 0x30102):
            self.assertIn(word, tool.DENIED)

    def test_packets_outside_the_allowlist_are_refused(self):
        tool.check_packet(packet(0x117000, ez.request_tail('smart_capabilities')))
        tool.check_packet(packet(0x20220, struct.pack('!i', 1)))
        for bad in (packet(0x117000, b'\0' * 8 + b'GET /ISAPI/Security/users\r\n'), packet(0x117001, b''),
                    packet(0x111097), packet(0x30200), packet(0x10200)):
            with self.subTest(bad=bad[12:16].hex()), self.assertRaises(tool.GuardRefused):
                tool.check_packet(bad)

    def test_only_port_8000_and_whole_packets(self):
        opened = []
        original = socket.create_connection
        socket.create_connection = lambda address, *a, **k: opened.append(address) or self.fail('connected')
        try:
            with tool.Guard():
                with self.assertRaises(tool.GuardRefused):
                    socket.create_connection(('192.0.2.1', 80))
            self.assertIsNot(socket.create_connection, original)
        finally:
            socket.create_connection = original
        self.assertEqual(opened, [])
        guarded = tool._GuardedSocket(object(), [])
        with self.assertRaises(tool.GuardRefused):
            guarded.sendall(b'\0' * 10)


class Plan(unittest.TestCase):
    def test_plan_order_and_lens_filter(self):
        full = tool.plan(2)
        self.assertEqual(full[0], ('isapi', 'services_switch', 1))
        single = tool.plan(1)
        self.assertFalse([s for s in single if s[0] == 'isapi' and s[2] == 2])
        self.assertIn(('config', 'ccd_lens_select', (1,)), single)
        self.assertIn(('config', 'ccd_lens_select', (1, 2)), full)
        self.assertTrue(all(step[0] == 'config' for step in tool.plan(2, ('config',))))

    def test_cli_refuses_captures_inside_the_repo_and_short_pauses(self):
        with contextlib.redirect_stderr(io.StringIO()):
            self._refusals()

    def _refusals(self):
        with self.assertRaises(SystemExit):
            tool.main(['run', '--ini', 'x', '--camera', 'y', '--captures', str(HERE)])
        with tempfile.TemporaryDirectory() as folder, self.assertRaises(SystemExit):
            tool.main(['run', '--ini', 'x', '--camera', 'y', '--captures', folder, '--pause', '0.2'])
        with self.assertRaises(SystemExit):
            tool.main(['plan', '--only', 'isapi,write'])


class Run(unittest.TestCase):
    def test_full_run_on_a_two_lens_fake_reports_classes_only(self):
        lines = []
        replies = {0x117000: services, 0x20220: frame(7, 1, struct.pack('!I', 268) + bytes(264)), 0x11301d: 'close'}
        with ConfigCamera(model='C90', count=2, replies=replies) as camera:
            report = tool.probe_camera(dict(ROW, model='CS-C90-R100'), sleep=lambda s: None, echo=lines.append)
            commands = {struct.unpack_from('!I', p, 12)[0] for p in camera.packets}
        self.assertEqual(report['result'], 'complete'); self.assertEqual(report['family'], 'C90')
        self.assertEqual(report['lens_count'], 2)
        self.assertTrue(commands <= tool.ALLOWED)
        self.assertTrue({int(word, 16) for word in report['commands_sent']} <= tool.ALLOWED)
        by_name = {r['name']: r for r in report['results']}
        self.assertEqual(by_name['smart_capabilities']['children'], ['isSupportIntrusion'])
        self.assertEqual(by_name['record_track_201']['outcome'], 'wire_refused')
        self.assertIn(by_name['record_legacy']['lens_verdict'], ('same', 'differs', 'volatile'))
        self.assertEqual(by_name['preset_num']['shapes'][0]['outcome'], 'no_reply_closed')
        text = json.dumps(report)
        for secret in (ROW['host'], ROW['username'], ROW['password']):
            self.assertNotIn(secret, text)
        self.assertNotIn('payload', text); self.assertNotIn('digest', text)
        self.assertEqual(len(lines), len(tool.plan(2)))

    def test_guard_refusal_aborts_the_run_instead_of_becoming_an_outcome(self):
        from unittest.mock import patch
        tails = tool.TAILS - {ez.request_tail('smart_capabilities')}
        with ConfigCamera(replies={0x117000: services}) as camera, patch.object(tool, 'TAILS', tails):
            with self.assertRaises(tool.GuardRefused):
                tool.probe_camera(dict(ROW), only=('isapi',), sleep=lambda s: None, echo=lambda line: None)
            self.assertNotIn(ez.request_tail('smart_capabilities'), [p[32:] for p in camera.sent(0x117000)])
            self.assertIn(0x10100, camera.commands())  # logged out anyway

    def test_stops_when_the_control_sample_does_not_answer(self):
        with ConfigCamera(replies={0x117000: frame(0, 13)}) as camera:
            report = tool.probe_camera(dict(ROW), sleep=lambda s: None, echo=lambda line: None)
            tunnel = camera.sent(0x117000)
        self.assertEqual(report['result'], 'stopped'); self.assertEqual(len(tunnel), 1)
        self.assertEqual([r['outcome'] for r in report['results']], ['wire_refused'])

    def test_login_failure_sends_nothing_else(self):
        with ConfigCamera(password='other') as camera:
            report = tool.probe_camera(dict(ROW), sleep=lambda s: None, echo=lambda line: None)
            self.assertEqual(camera.sent(0x117000), [])
        self.assertEqual(report['result'], 'login_failed')

    def test_pause_is_enforced_between_requests(self):
        pauses = []
        with ConfigCamera(replies={0x117000: services}) as _camera:
            report = tool.probe_camera(dict(ROW), only=('isapi',), sleep=pauses.append, echo=lambda line: None,
                                       pause_seconds=1.5)
        self.assertEqual(report['result'], 'complete')
        self.assertEqual(pauses, [1.5] * (len(report['results']) - 1))

    def test_summarize_keeps_outcomes_only(self):
        report = {'family': 'C6N', 'results': [
            {'kind': 'isapi', 'name': 'smart_capabilities', 'lens': 1, 'gap': 'vca', 'outcome': 'answered_xml', 'children': ['a']},
            {'kind': 'config', 'name': 'record_legacy', 'gap': 'c90_recording', 'lens_verdict': 'same', 'shapes': []}]}
        with tempfile.TemporaryDirectory() as folder:
            day = Path(folder) / 'ezviz_alternatives_20261201'; day.mkdir()
            (day / 'report_C6N_101010.json').write_text(json.dumps(report), encoding='utf-8')
            audit = Path(folder) / 'audit.json'
            document = tool.summarize(folder, '2026-12-01', audit)
        results = document['models']['C6N']['results']
        self.assertEqual(results['isapi smart_capabilities lens1'], {'outcome': 'answered_xml', 'names': ['a'], 'gap': 'vca'})
        self.assertEqual(results['config record_legacy']['outcome'], 'same')


if __name__ == '__main__':
    unittest.main()
