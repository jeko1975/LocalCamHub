# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Loopback ISAPI fake for the original SDK's ISAPI login mode (byLoginMode 1). Bench only.

NOT part of the runtime package and never imported by it. The fake listens on 127.0.0.1 only and
answers with synthetic values; no camera or other host is contacted. Used to find the
StartDownloadFile/StartUploadFile structure (tools/fn_maintenance_sdk_capture.py, case
``file_transfer``) and for the ISAPI notes of tools/fn_getset_capture.py.

Measured on HCNetSDK V6.1.9.4 (2026-11-28): with ``mode`` = 1 in NET_DVR_USER_LOGIN_INFO the SDK
sends ``GET /ISAPI/Security/sessionLogin/capabilities?username=...&random=...``, then
``POST /ISAPI/Security/sessionLogin`` with the hashed password; the login succeeds only when the
answer holds a ``<sessionID>`` element (without it: error 11), then the SDK reads a series of
ISAPI resources (security capabilities, /SDK/language, deviceInfo, I/O, channels...). A
SessionLoginCap with ``sessionIDVersion`` 2.1 or a session tag was refused. Functions that the
SDK implements over the private protocol still send private frames, to the HTTP port (they are
recorded as ``binary`` entries).

    python tools/isapi_login_bench.py --sdk-dir <SDK copy outside the repo>   # login, print the requests

    from isapi_login_bench import IsapiDevice, BASE, login
    device = IsapiDevice(BASE); uid = login(sdk, device)   # sdk = tools/sdk_oracle.Sdk
"""
from __future__ import annotations
import argparse
import ctypes as C
import re
import socket
import sys
import threading
import time
from pathlib import Path

LOOPBACK = '127.0.0.1'
NS = ' version="2.0" xmlns="http://www.isapi.org/ver20/XMLSchema"'
XML_HEAD = '<?xml version="1.0" encoding="UTF-8"?>\r\n'
# Synthetic values only (hex placeholders, invented names): nothing of a real device.
SESSION_ID, CHALLENGE, SALT = 'b2' * 32, 'a1' * 16, 'b2' * 32
CAPABILITIES = (XML_HEAD + '<SessionLoginCap%s>\r\n<sessionID>%s</sessionID>\r\n<challenge>%s</challenge>\r\n<iterations>100</iterations>\r\n'
                '<isIrreversible>true</isIrreversible>\r\n<salt>%s</salt>\r\n</SessionLoginCap>\r\n' % (NS, SESSION_ID, CHALLENGE, SALT))
SESSION_LOGIN = (XML_HEAD + '<SessionLogin%s>\r\n<statusValue>200</statusValue>\r\n<statusString>OK</statusString>\r\n'
                 '<isDefaultPassword>false</isDefaultPassword>\r\n<isRiskPassword>false</isRiskPassword>\r\n<isActivated>true</isActivated>\r\n'
                 '<sessionID>%s</sessionID>\r\n</SessionLogin>\r\n' % (NS, SESSION_ID))
DEVICE_INFO = (XML_HEAD + '<DeviceInfo%s>\r\n<deviceName>bench</deviceName>\r\n<deviceID>00000000-0000-0000-0000-000000000000</deviceID>\r\n'
               '<model>BENCH-0000</model>\r\n<serialNumber>BENCH0000000000000000</serialNumber>\r\n<macAddress>02:00:00:00:00:01</macAddress>\r\n'
               '<firmwareVersion>V5.7.0</firmwareVersion>\r\n<firmwareReleasedDate>build 220101</firmwareReleasedDate>\r\n'
               '<deviceType>IPCamera</deviceType>\r\n</DeviceInfo>\r\n' % NS)
COOKIE = 'WebSession_0123456789=%s; path=/;HttpOnly' % SESSION_ID
REASONS = {200: 'OK', 401: 'Unauthorized', 403: 'Forbidden', 404: 'Not Found'}


def status_xml(text='OK', sub='ok', code=1):
    return XML_HEAD + ('<ResponseStatus%s>\r\n<requestURL></requestURL>\r\n<statusCode>%d</statusCode>\r\n<statusString>%s</statusString>\r\n'
                       '<subStatusCode>%s</subStatusCode>\r\n</ResponseStatus>\r\n' % (NS, code, text, sub))


def xml(text, code=200, **headers):
    """Route handler answering ``text`` with ``code`` and extra headers."""
    return lambda method, path, request_headers, body: (code, 'application/xml', text, headers)


BASE = {
    ('GET', r'/ISAPI/Security/sessionLogin/capabilities'): xml(CAPABILITIES),
    ('POST', r'/ISAPI/Security/sessionLogin'): xml(SESSION_LOGIN, **{'Set-Cookie': COOKIE}),
    ('GET', r'/ISAPI/System/deviceInfo'): xml(DEVICE_INFO),
    ('PUT', r'/ISAPI/Security/sessionHeartbeat'): xml(status_xml()),
    ('PUT', r'/ISAPI/Security/sessionLogout'): xml(status_xml()),
}


def ok_everywhere(routes=BASE):
    """BASE plus a ResponseStatus OK for every other request."""
    out = dict(routes)
    out[('*', r'.*')] = xml(status_xml())
    return out


class IsapiDevice:
    """HTTP/1.1 fake on 127.0.0.1. ``routes`` maps (method or '*', path regex) to a handler
    ``(method, path, headers, body) -> (code, content type, body, headers)``, ``('raw', bytes)``
    (sent as is, the connection stays open) or None (close). Unknown paths get 404 with an
    'Invalid Operation' ResponseStatus. Every request is logged (method, path, headers, body
    length and its first 2,000 bytes); non-HTTP bytes are logged as ``binary``."""
    def __init__(self, routes=None):
        self.routes = dict(BASE if routes is None else routes)
        self.log, self.lock = [], threading.Lock()
        self.server = socket.socket(); self.server.bind((LOOPBACK, 0)); self.server.listen(16)
        self.port = self.server.getsockname()[1]
        threading.Thread(target=self._accept, daemon=True).start()

    def route(self, method, path):
        bare = path.split('?', 1)[0]
        for (want, pattern), handler in self.routes.items():
            if want in (method, '*') and re.fullmatch(pattern, bare):
                return handler
        return None

    def _accept(self):
        while True:
            try:
                conn, _ = self.server.accept()
            except OSError:
                return
            threading.Thread(target=self._serve, args=(conn,), daemon=True).start()

    def _record(self, entry):
        with self.lock:
            self.log.append(entry)

    def _serve(self, conn):
        conn.settimeout(8); data = b''
        try:
            while True:
                chunk = conn.recv(65536)
                if not chunk:
                    break
                data += chunk
                while b'\r\n\r\n' in data:
                    head, _, rest = data.partition(b'\r\n\r\n')
                    lines = head.decode('latin-1').split('\r\n')
                    parts = lines[0].split(' ')
                    if len(parts) < 2:
                        self._record({'binary': data[:64].hex()}); return
                    method, path = parts[:2]
                    headers = {}
                    for line in lines[1:]:
                        key, _, value = line.partition(':'); headers[key.strip().lower()] = value.strip()
                    length = int(headers.get('content-length', 0) or 0)
                    if len(rest) < length:
                        break
                    body, data = rest[:length], rest[length:]
                    self._record({'t': round(time.monotonic(), 3), 'method': method, 'path': path, 'headers': headers,
                                  'blen': len(body), 'body': body[:2000].decode('latin-1')})
                    handler = self.route(method, path)
                    if handler is None:
                        code, ctype, out, extra = 404, 'application/xml', status_xml('Invalid Operation', 'notSupport', 4), {}
                    else:
                        answer = handler(method, path, headers, body)
                        if answer is None:
                            return
                        if answer[0] == 'raw':
                            conn.sendall(answer[1]); continue
                        code, ctype, out, extra = answer
                    out = out.encode() if isinstance(out, str) else bytes(out)
                    reply = 'HTTP/1.1 %d %s\r\nContent-Type: %s\r\nContent-Length: %d\r\n' % (code, REASONS.get(code, 'OK'), ctype, len(out))
                    reply += ''.join('%s: %s\r\n' % item for item in extra.items())
                    conn.sendall(reply.encode() + b'\r\n' + out)
                if data and data[:1] not in b'GPDHO':
                    self._record({'binary': data[:64].hex()}); return
        except OSError as error:
            self._record({'error': type(error).__name__})
        finally:
            conn.close()

    def take(self):
        with self.lock:
            out, self.log = self.log, []
        return out

    def close(self):
        self.server.close()


def login(sdk, device, username=b'synthetic', password=b'synthetic-only', mode=1):
    """NET_DVR_Login_V40 in ISAPI login mode against ``device``; returns the user id or raises."""
    tools = Path(__file__).resolve().parent
    if str(tools.parent) not in sys.path:
        sys.path.insert(0, str(tools.parent))
    from localcamhub_app.cameras import sd_recordings_sdk as reference
    info = reference.Login(); info.address = LOOPBACK.encode('ascii'); info.port = device.port
    info.username, info.password, info.mode = username, password, mode
    out = C.create_string_buffer(1024)
    uid = sdk.fn('NET_DVR_Login_V40', [C.POINTER(reference.Login), C.c_void_p], C.c_int32)(C.byref(info), out)
    if uid < 0:
        raise RuntimeError('ISAPI bench login refused by the original SDK (error %d).' % sdk.last_error())
    return uid


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split('\n')[0])
    parser.add_argument('--sdk-dir', required=True, help='SDK copy outside the repository')
    args = parser.parse_args(argv)
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import sdk_oracle as oracle
    sdk = oracle.Sdk.load(args.sdk_dir)
    device = IsapiDevice(BASE)
    try:
        uid = login(sdk, device)
    except RuntimeError as error:
        print(error, file=sys.stderr)
        return 3
    time.sleep(.5)
    for entry in device.take():
        print(entry.get('method'), entry.get('path', '').split('?', 1)[0]) if 'method' in entry else print(entry)
    sdk.fn('NET_DVR_Logout', [C.c_int32], C.c_int32)(uid)
    device.close()
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
