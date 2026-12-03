# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""AudioCtrl / audio upload-download request tests: SDK-captured fixtures and a
loopback TCP fake peer. No DLL, no camera, no audio emission."""
import json
from pathlib import Path
import socket
import struct
import threading
import unittest
from localcamhub_app.cameras.hikvision import camera_native_audio_files as files
from test_native_voicetalk import LoopbackDevice, _exact

FIXTURES = json.loads((Path(__file__).resolve().parent / 'fixtures' / 'test_audio_codec_sdk_fixtures.json').read_text(encoding='utf-8'))
CAPTURE = FIXTURES['voice']['audio_files']


class OneShotPeer:
    def __init__(self, reply):
        self.reply, self.requests = reply, []
        self.listener = socket.socket(); self.listener.bind(('127.0.0.1', 0)); self.listener.listen(2)
        self.port = self.listener.getsockname()[1]
        self.thread = threading.Thread(target=self._serve, daemon=True); self.thread.start()

    def _serve(self):
        conn, _ = self.listener.accept()
        conn.settimeout(5)
        with conn:
            head = _exact(conn, 16)
            self.requests.append(head + _exact(conn, struct.unpack_from('!I', head)[0] - 16))
            conn.sendall(self.reply)
        self.listener.close()


class Serializers(unittest.TestCase):
    def test_audio_ctrl_matches_sdk(self):
        for entry in CAPTURE['audio_ctrl']:
            request = entry['requests'][0]
            self.assertEqual(request['command'], '0x%x' % files.AUDIO_CTRL)
            self.assertEqual(request['tail_hex'], files.audio_ctrl_request(entry['audio_num'], entry['ctrl_param']).hex())
            self.assertTrue(entry['ok'])

    def test_upload_and_download_start_match_sdk(self):
        for entry in CAPTURE['upload']:
            request = entry['requests'][0]
            self.assertEqual(request['command'], '0x%x' % files.UPLOAD_AUDIO)
            self.assertEqual(request['tail_hex'], files.upload_request(entry['audio_num'], bytes.fromhex(entry['wav_hex'])).hex())
        for entry in CAPTURE['download']:
            request = entry['requests'][0]
            self.assertEqual(request['command'], '0x%x' % files.DOWNLOAD_AUDIO)
            self.assertEqual(request['tail_hex'], files.download_request(entry['audio_num']).hex())

    def test_invalid_inputs_are_refused(self):
        for bad in ((0, 1), (11, 1), (1, 0), (1, 3), (True, 1), ('1', 1)):
            with self.assertRaises(files.AudioFileError):
                files.audio_ctrl_request(*bad)
        wav = bytes.fromhex(CAPTURE['upload'][0]['wav_hex'])
        for bad in (b'', wav[:40], b'RIFX' + wav[4:], wav[:20] + b'\3\0' + wav[22:]):
            with self.assertRaises(files.AudioFileError):
                files.upload_request(6, bad)
        with self.assertRaises(files.AudioFileError):
            files.upload_request(7, wav)
        with self.assertRaises(files.AudioFileError):
            files.upload_request(6, wav, audio_type=1)
        with self.assertRaises(files.AudioFileError):
            files.download_request(0)


class Transport(unittest.TestCase):
    def test_gate_checked_before_arguments(self):
        for bad in (False, None, 1):
            with self.assertRaises(files.AudioFileError):
                files.audio_ctrl(object(), 'x', 'y', _allow_audio_output=bad)

    def test_loopback_ack_and_failures(self):
        peer = OneShotPeer(struct.pack('!4I', 16, 1, 1, 0))
        self.assertTrue(files.audio_ctrl(LoopbackDevice(peer.port), 6, 2, _allow_audio_output=True))
        peer.thread.join(5)
        self.assertEqual(struct.unpack_from('!I', peer.requests[0], 12)[0], files.AUDIO_CTRL)
        self.assertEqual(peer.requests[0][32:], files.audio_ctrl_request(6, 2))
        for reply in (struct.pack('!4I', 16, 1, 0, 0), struct.pack('!4I', 20, 1, 1, 0) + b'\0' * 4):
            peer = OneShotPeer(reply)
            with self.assertRaises(files.AudioFileError):
                files.audio_ctrl(LoopbackDevice(peer.port), 1, 1, _allow_audio_output=True)
            peer.thread.join(5)
            self.assertEqual(len(peer.requests), 1)


if __name__ == '__main__':
    unittest.main()
