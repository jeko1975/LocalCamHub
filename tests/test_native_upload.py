# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Picture upload against the SDK capture (section 'pic_upload').

test_rest_functions_sdk_fixtures.json was recorded by tools/rest_functions_sdk_capture.py
from HCNetSDK V6.1.9.4 on a loopback fake device with a synthetic JPEG-shaped file. These
tests never load the DLL: they rebuild the request tails, then replay the device side of
each scenario on a socket pair and compare the bytes sent and the state / progress.
"""
import json
from pathlib import Path
import struct
import sys
import threading
import time
import unittest

from localcamhub_app.cameras.hikvision import camera_native_upload as upload
from test_native_t1 import Device

ROOT = Path(__file__).resolve().parents[1]
FIXTURE_DIR = Path(__file__).resolve().parent / 'fixtures'
sys.path.insert(0, str(ROOT / 'tools'))
import rest_functions_sdk_capture as capture  # noqa: E402

SECTION = json.loads((FIXTURE_DIR / 'test_rest_functions_sdk_fixtures.json').read_text(encoding='utf-8'))['sections']['pic_upload']
ACK = struct.pack('!4I', 16, 1, 1, 0)
REPLIES = {'ack': ACK, 's0': struct.pack('!4I', 16, 1, 0, 0), 's2': struct.pack('!4I', 16, 1, 2, 0), 's13': struct.pack('!4I', 16, 1, 13, 0),
           'body8': struct.pack('!4I', 24, 1, 1, 0) + bytes(8)}


def parameter(hex_text):
    data = bytearray(bytes.fromhex(hex_text)); struct.pack_into('<I', data, 0, 80); return bytes(data)


def run(case_reply, parameter_bytes):
    first, _, tail = case_reply.partition('_')
    device = Device(); got = {'data': b''}

    def serve():
        device.ready.wait(5); peer = device.peer
        size = struct.unpack('!I', peer.recv(4))[0]; data = b''
        while len(data) < size - 4:
            data += peer.recv(size - 4 - len(data))
        if first == 'close':
            peer.close(); return
        peer.sendall(REPLIES[first]); peer.settimeout(2)
        try:
            while len(got['data']) < len(capture.UPLOAD_JPEG) + 4:
                chunk = peer.recv(65536)
                if not chunk:
                    break
                got['data'] += chunk
        except OSError:
            pass
        if tail == 'ack':
            peer.sendall(ACK)
        elif tail == 's0':
            peer.sendall(REPLIES['s0'])
        elif tail == 'close':
            peer.close(); return
        time.sleep(1.0)
    thread = threading.Thread(target=serve, daemon=True); thread.start()
    return device, thread, got


class PicUpload(unittest.TestCase):
    def test_request_tails_match_the_sdk(self):
        for label, row in SECTION['cases'].items():
            with self.subTest(case=label):
                tail = upload.upload_tail(parameter(row['parameter_hex']), SECTION['file_bytes'])
                self.assertEqual(tail.hex(), row['requests'][0]['tail_hex']); self.assertEqual(len(tail) + 32, row['requests'][0]['size'])
        for size, sdk in SECTION['size_word_scan'].items():
            data = bytearray(80); struct.pack_into('<I', data, 0, int(size))
            if sdk['ret'] >= 0:
                upload.upload_tail(bytes(data), 10)
            else:
                with self.assertRaises(upload.UploadError) as caught:
                    upload.upload_tail(bytes(data), 10)
                self.assertEqual(caught.exception.sdk_error, sdk['err'])
        self.assertEqual(SECTION['missing_file']['err'], 35)

    def test_upload_states_follow_the_sdk(self):
        reply_of = {'zero_ack': 'ack', 'ones_ack': 'ack', 'index_ack': 'ack', 'high_ack': 'ack', 'zero_ack_then_ack': 'ack_ack',
                    'zero_ack_then_s0': 'ack_s0', 'zero_ack_then_close': 'ack_close', 'zero_s0': 's0', 'zero_s2': 's2', 'zero_s13': 's13',
                    'zero_body8': 'body8', 'zero_close': 'close'}
        for label, row in SECTION['cases'].items():
            with self.subTest(case=label):
                device, thread, got = run(reply_of[label], None)
                if row['open']['ret'] < 0:
                    with self.assertRaises(upload.UploadError) as caught:
                        upload.PicUpload(device, capture.UPLOAD_JPEG, parameter(row['parameter_hex']), _allow_write=True)
                    self.assertEqual(caught.exception.sdk_error, row['open']['err'])
                    thread.join(5); continue
                job = upload.PicUpload(device, capture.UPLOAD_JPEG, parameter(row['parameter_hex']), _allow_write=True)
                time.sleep(.6)
                self.assertEqual([job.state(), job.progress()], row['states'][-1])
                self.assertEqual(row['after_reply_len'], len(capture.UPLOAD_JPEG) + 4)
                self.assertEqual(got['data'], struct.pack('!I', len(capture.UPLOAD_JPEG) + 4) + capture.UPLOAD_JPEG)
                self.assertEqual(got['data'][:16].hex(), row['after_reply_head_hex'][:32])
                self.assertEqual(row['close'], {'err': 12, 'ret': 0})  # NET_DVR_UploadClose does not close these handles
                job.close(); thread.join(5)

    def test_write_opt_in_first(self):
        with self.assertRaises(upload.UploadBlocked):
            upload.PicUpload(object(), b'x', b'')
        with self.assertRaises(upload.UploadError) as caught:
            upload.PicUpload(object(), b'', bytes(80), _allow_write=True)
        self.assertEqual(caught.exception.sdk_error, 35)


if __name__ == '__main__':
    unittest.main()
