# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""The loopback ISAPI fake of tools/isapi_login_bench.py, exercised without the vendor SDK."""
import http.client
import socket
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'tools'))
import isapi_login_bench as bench


class IsapiFake(unittest.TestCase):
    def setUp(self):
        self.device = bench.IsapiDevice(bench.BASE)
        self.addCleanup(self.device.close)

    def request(self, method, path, body=None):
        conn = http.client.HTTPConnection(bench.LOOPBACK, self.device.port, timeout=5)
        try:
            conn.request(method, path, body=body)
            answer = conn.getresponse()
            return answer.status, dict(answer.getheaders()), answer.read().decode()
        finally:
            conn.close()

    def test_listens_on_loopback_only(self):
        self.assertEqual(self.device.server.getsockname()[0], '127.0.0.1')

    def test_login_sequence_carries_session_id(self):
        code, _, text = self.request('GET', '/ISAPI/Security/sessionLogin/capabilities?username=synthetic&random=1')
        self.assertEqual(code, 200)
        self.assertIn('<challenge>%s</challenge>' % bench.CHALLENGE, text)
        self.assertNotIn('sessionIDVersion', text)
        code, headers, text = self.request('POST', '/ISAPI/Security/sessionLogin?timeStamp=1', b'<SessionLogin/>')
        self.assertEqual(code, 200)
        self.assertIn('<sessionID>%s</sessionID>' % bench.SESSION_ID, text)
        self.assertEqual(headers.get('Set-Cookie'), bench.COOKIE)
        log = self.device.take()
        self.assertEqual([(e['method'], e['path'].split('?')[0]) for e in log],
                         [('GET', '/ISAPI/Security/sessionLogin/capabilities'), ('POST', '/ISAPI/Security/sessionLogin')])
        self.assertEqual(log[1]['blen'], len(b'<SessionLogin/>'))

    def test_unknown_path_and_catch_all(self):
        code, _, text = self.request('GET', '/ISAPI/System/Video/inputs/channels')
        self.assertEqual(code, 404)
        self.assertIn('notSupport', text)
        self.device.routes = bench.ok_everywhere()
        code, _, text = self.request('GET', '/ISAPI/System/Video/inputs/channels')
        self.assertEqual(code, 200)
        self.assertIn('<statusCode>1</statusCode>', text)

    def test_binary_frames_are_recorded(self):
        with socket.create_connection((bench.LOOPBACK, self.device.port), timeout=5) as raw:
            raw.sendall(bytes([0, 0, 0, 32]) + bytes(28))
            raw.settimeout(5)
            self.assertEqual(raw.recv(16), b'')
        self.assertEqual(self.device.take(), [{'binary': (bytes([0, 0, 0, 32]) + bytes(28)).hex()}])

    def test_synthetic_values_only(self):
        for text in (bench.CAPABILITIES, bench.SESSION_LOGIN, bench.DEVICE_INFO):
            self.assertNotRegex(text, r'\b(?:192\.168|10\.\d+\.\d+)\.')
        self.assertIn('02:00:00:00:00:01', bench.DEVICE_INFO)   # locally administered placeholder MAC


if __name__ == '__main__':
    unittest.main()
