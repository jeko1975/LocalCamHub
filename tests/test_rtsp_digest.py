# Copyright (C) 2026 LocalCamHub contributors; SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Prova collegamento RTSP: finto server locale su 127.0.0.1, credenziali fittizie."""
import asyncio
import hashlib
import unittest
from localcamhub_app.cameras import ip_cameras

NONCE = '59b2a881d5638aa9a111ee8e5b2ebfe0'
REALM = 'TP-Link IP-Camera'
SDP = b'v=0\r\nm=video 0 RTP/AVP 96\r\na=rtpmap:96 H264/90000\r\n'


def md5(text):
    return hashlib.md5(text.encode()).hexdigest()


class FakeCamera:
    """Answers like a Tapo: Basic and Digest challenges, strict about unrequested parameters."""
    def __init__(self, challenges, user='fixture-local', password='Fixture!Pass1', strict=True):
        self.challenges = challenges; self.user = user; self.password = password; self.strict = strict; self.auth = []

    async def handle(self, reader, writer):
        while True:
            try:
                head = (await reader.readuntil(b'\r\n\r\n')).decode('latin1')
            except (asyncio.IncompleteReadError, ConnectionError):
                break
            lines = head.split('\r\n'); method, uri = lines[0].split()[:2]
            cseq = next(l.split(':', 1)[1].strip() for l in lines if l.lower().startswith('cseq'))
            auth = next((l.split(':', 1)[1].strip() for l in lines if l.lower().startswith('authorization')), '')
            self.auth.append(auth)
            ok = False
            if auth.startswith('Digest '):
                fields = dict(part.strip().split('=', 1) for part in auth[7:].split(', '))
                fields = {k: v.strip('"') for k, v in fields.items()}
                expected = md5(md5(f'{self.user}:{REALM}:{self.password}') + ':' + NONCE + ':' + md5(f'{method}:{uri}'))
                ok = fields.get('username') == self.user and fields.get('response') == expected and not (self.strict and 'algorithm' in fields)
            if ok:
                writer.write(f'RTSP/1.0 200 OK\r\nCSeq: {cseq}\r\nContent-Type: application/sdp\r\nContent-Length: {len(SDP)}\r\n\r\n'.encode() + SDP)
            else:
                writer.write((f'RTSP/1.0 401 Unauthorized\r\nCSeq: {cseq}\r\n' + ''.join(f'WWW-Authenticate: {c}\r\n' for c in self.challenges) + '\r\n').encode())
            await writer.drain()
        writer.close()


class Digest(unittest.IsolatedAsyncioTestCase):
    async def probe(self, camera, password='Fixture!Pass1'):
        server = await asyncio.start_server(camera.handle, '127.0.0.1', 0)
        port = server.sockets[0].getsockname()[1]
        async with server:
            return await ip_cameras.describe({'host': '127.0.0.1', 'port': str(port), 'username': 'fixture-local', 'password': password}, '/stream1')

    async def test_tapo_basic_then_digest_uses_digest_without_unrequested_algorithm(self):
        camera = FakeCamera([f'Basic realm="{REALM}"', f'Digest realm="{REALM}", nonce="{NONCE}"'])
        result = await self.probe(camera)
        self.assertTrue(result['ok'], result); self.assertEqual(result['codecs'], ['H264'])
        self.assertTrue(camera.auth[-1].startswith('Digest ')); self.assertNotIn('algorithm', camera.auth[-1])

    async def test_digest_is_preferred_whatever_the_order(self):
        camera = FakeCamera([f'Digest realm="{REALM}", nonce="{NONCE}"', f'Basic realm="{REALM}"'])
        self.assertTrue((await self.probe(camera))['ok'])
        self.assertTrue(camera.auth[-1].startswith('Digest '))

    async def test_requested_algorithm_is_echoed(self):
        camera = FakeCamera([f'Digest realm="{REALM}", nonce="{NONCE}", algorithm=MD5'], strict=False)
        self.assertTrue((await self.probe(camera))['ok'])
        self.assertIn('algorithm=MD5', camera.auth[-1])

    async def test_wrong_password_is_reported_once(self):
        camera = FakeCamera([f'Digest realm="{REALM}", nonce="{NONCE}"'])
        result = await self.probe(camera, password='fixture-wrong')
        self.assertEqual(result, {'ok': False, 'message': 'Credenziali rifiutate.'})
        self.assertEqual(len([a for a in camera.auth if a]), 1)


if __name__ == '__main__':
    unittest.main()
