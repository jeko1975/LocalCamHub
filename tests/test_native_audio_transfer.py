# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Audio prompt upload/download data phase against the SDK fixture and a loopback peer.

test_audio_transfer_sdk_fixtures.json was written by tools/audio_transfer_sdk_capture.py
(original SDK, loopback fake device, synthetic WAVs). No DLL, no camera, no audio.
"""
import json
from pathlib import Path
import socket
import struct
import threading
import time
import unittest
from localcamhub_app.cameras.hikvision import camera_native_audio_files as files
from test_native_voicetalk import LoopbackDevice, _exact

DATA = json.loads((Path(__file__).resolve().parent / 'fixtures' / 'test_audio_transfer_sdk_fixtures.json').read_text(encoding='utf-8'))


class ScriptPeer:
    """ACK the transfer start, play the device ``script`` (bytes, in order, each after
    the previous SDK/native reaction window) and record what the client sends."""
    def __init__(self, script, ack=struct.pack('!4I', 16, 1, 1, 0), gap=.05):
        self.script, self.ack, self.gap, self.start, self.stream = script, ack, gap, None, bytearray()
        self.listener = socket.socket(); self.listener.bind(('127.0.0.1', 0)); self.listener.listen(2)
        self.port = self.listener.getsockname()[1]; self.done = threading.Event()
        threading.Thread(target=self._serve, daemon=True).start()

    def _serve(self):
        conn, _ = self.listener.accept(); conn.settimeout(3)
        try:
            head = _exact(conn, 16); self.start = head + _exact(conn, struct.unpack_from('!I', head)[0] - 16)
            conn.sendall(self.ack)
            for item in self.script:
                time.sleep(self.gap); conn.sendall(item)
            conn.settimeout(.3)
            while True:
                try:
                    chunk = conn.recv(65536)
                except OSError:
                    break
                if not chunk:
                    break
                self.stream.extend(chunk)
        except OSError:
            pass  # the client closed the connection after an unmeasured message
        finally:
            conn.close(); self.listener.close(); self.done.set()


def scripted(row):
    return [bytes.fromhex(item) for item in row['script_hex']]


class UploadAgainstSdk(unittest.TestCase):
    def test_chunking_matches_the_sdk_for_every_captured_upload(self):
        for name, row in DATA['upload'].items():
            wav = bytes.fromhex(row['wav_hex'])
            ready = sum(1 for item in scripted(row) if struct.unpack_from('!I', item, 4)[0] == 3 and len(item) in (8, 12))
            expected = [len(c) - 4 for c in files.upload_chunks(wav)][:ready if row['chunk_sizes'] or ready else 0]
            with self.subTest(scenario=name):
                if row['chunks_concatenate_to_file']:
                    self.assertEqual(row['chunk_sizes'], [len(c) - 4 for c in files.upload_chunks(wav)])
                else:
                    self.assertEqual(row['chunk_sizes'], expected[:len(row['chunk_sizes'])])

    def test_progress_formula_matches_the_sdk_values(self):
        for name, row in DATA['upload'].items():
            total = len(bytes.fromhex(row['wav_hex'])); sizes = files.upload_chunks(bytes.fromhex(row['wav_hex']))
            allowed = {files.progress_percent(sum(len(c) - 4 for c in sizes[:n]), total) for n in range(len(sizes) + 1)}
            with self.subTest(scenario=name):
                self.assertTrue(set(row['progress']) <= allowed)
                self.assertEqual(row['progress_after_stop'], -1); self.assertTrue(row['stop']); self.assertFalse(row['stop_again'])
                self.assertEqual(row['stop_again_error'], 12)

    def test_native_upload_sends_the_sdk_stream(self):
        row = DATA['upload']['ready_x3']; wav = bytes.fromhex(row['wav_hex'])
        peer = ScriptPeer(scripted(row))
        transfer = files.start_upload(LoopbackDevice(peer.port), 6, wav, _allow_write=True)
        self.assertEqual(transfer.progress(), 0)
        result = transfer.run(); peer.done.wait(5)
        self.assertEqual(result['sent_bytes'], len(wav)); self.assertEqual(result['progress'], 100)
        self.assertIsNone(result['device_confirmation'])
        self.assertEqual(peer.start[32:].hex(), row['requests_after_start'][0]['tail_hex'])
        self.assertEqual(bytes(peer.stream), b''.join(files.upload_chunks(wav)))
        self.assertEqual(b''.join(bytes(peer.stream)[o + 4:o + n] for o, n in _offsets(peer.stream)), wav)
        self.assertTrue(transfer.stop()); self.assertFalse(transfer.stop()); self.assertEqual(transfer.last_error, 12)
        self.assertEqual(transfer.progress(), -1)

    def test_unmeasured_device_message_stops_the_upload_without_retry(self):
        for name in ('ready_then_kind1', 'kind0_first', 'header_only_frame'):
            row = DATA['upload'][name]; wav = bytes.fromhex(row['wav_hex'])
            peer = ScriptPeer(scripted(row))
            transfer = files.start_upload(LoopbackDevice(peer.port), 6, wav, _allow_write=True)
            with self.subTest(scenario=name), self.assertRaises(files.AudioFileError) as caught:
                transfer.run()
            peer.done.wait(5)
            self.assertEqual(caught.exception.sent_bytes, sum(row['chunk_sizes']))
            self.assertEqual(len(peer.stream), sum(n + 4 for n in row['chunk_sizes']))

    def test_ready_block_with_four_byte_payload_is_accepted_like_the_sdk(self):
        row = DATA['upload']['ready_with_payload']; wav = bytes.fromhex(row['wav_hex'])
        self.assertEqual(row['chunk_sizes'], [1024])
        script = scripted(row) * 3
        peer = ScriptPeer(script)
        result = files.start_upload(LoopbackDevice(peer.port), 6, wav, _allow_write=True).run(); peer.done.wait(5)
        self.assertEqual(result['sent_bytes'], len(wav))

    def test_upload_gate_is_checked_before_any_argument(self):
        class NoIO:
            def __getattr__(self, name):
                raise AssertionError('device touched')
        for value in (False, 1, None, 'yes'):
            with self.subTest(value=value), self.assertRaises(files.AudioFileError):
                files.start_upload(NoIO(), object(), None, _allow_write=value)


def _offsets(stream):
    offset = 0
    while offset + 4 <= len(stream):
        size = struct.unpack_from('!I', stream, offset)[0]
        yield offset, size; offset += size


class DownloadAgainstSdk(unittest.TestCase):
    def test_native_download_keeps_what_the_sdk_writes(self):
        data = bytes.fromhex(DATA['download_data_hex'])
        for name, row in DATA['download'].items():
            peer = ScriptPeer(scripted(row), gap=.02)
            transfer = files.start_download(LoopbackDevice(peer.port), 6, idle=1)
            with self.subTest(scenario=name):
                self.assertEqual(transfer.progress(), 0)
                self.assertTrue(set(row['progress']) == {0})
                sdk_file = bytes.fromhex(row['file_hex'])
                if sdk_file:
                    result = transfer.run()
                    self.assertEqual(result['data'], sdk_file); self.assertEqual(sdk_file, data)
                    self.assertFalse(result['complete_confirmed'])
                else:
                    with self.assertRaises(files.AudioFileError):
                        transfer.run()
            peer.done.wait(5)
            self.assertEqual(peer.start[32:].hex(), row['requests_after_start'][0]['tail_hex'])
            self.assertEqual(bytes(peer.stream), b'')  # nothing is sent after the start

    def test_download_bound_and_invalid_handle(self):
        row = DATA['download']['data_blocks']
        peer = ScriptPeer(scripted(row), gap=.02)
        with self.assertRaises(files.AudioFileError):
            files.start_download(LoopbackDevice(peer.port), 6, idle=1, max_bytes=1000).run()
        peer.done.wait(5)
        self.assertEqual((DATA['invalid_handle']['progress'], DATA['invalid_handle']['progress_error']), (-1, 12))
        self.assertEqual((DATA['invalid_handle']['stop'], DATA['invalid_handle']['stop_error']), (False, 12))

    def test_capture_metadata(self):
        self.assertTrue(DATA['loopback_peer_only']); self.assertFalse(DATA['camera_contacted']); self.assertTrue(DATA['synthetic_only'])


if __name__ == '__main__':
    unittest.main()
