# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""CloseUploadHandle, GetDownloadStateInfo and StopUpgrade against the SDK capture (sections
'close_upload_handle', 'download_state_info' and 'stop_upgrade_transfer' of
test_rest_functions_sdk_fixtures.json, recorded by tools/rest_functions_sdk_capture.py from
HCNetSDK V6.1.9.4 on loopback fake devices with synthetic data, 2026-12-01).

CloseUploadHandle closes PicUpload handles: the native PicUpload.close_upload_handle is
replayed on a socket pair for each phase and compared with the SDK results and with how
the device saw the connection end. GetDownloadStateInfo and StopUpgrade never returned
TRUE: the tests pin what the SDK did instead (no native sender exists for them)."""
import json
from pathlib import Path
import socket
import struct
import sys
import threading
import time
import unittest

from localcamhub_app.cameras.hikvision import camera_native_fn_files as files
from localcamhub_app.cameras.hikvision import camera_native_upload as upload
from test_native_t1 import Device

ROOT = Path(__file__).resolve().parents[1]
FIXTURE_DIR = Path(__file__).resolve().parent / 'fixtures'
sys.path.insert(0, str(ROOT / 'tools'))
import rest_functions_sdk_capture as capture  # noqa: E402

SECTIONS = json.loads((FIXTURE_DIR / 'test_rest_functions_sdk_fixtures.json').read_text(encoding='utf-8'))['sections']
ACK = struct.pack('!4I', 16, 1, 1, 0)
S0 = struct.pack('!4I', 16, 1, 0, 0)


def device_side(device, phase, seen):
    """The fake device of section_close_upload_handle, on the socket pair."""
    device.ready.wait(5); peer = device.peer
    size = struct.unpack('!I', peer.recv(4))[0]; request = b''
    while len(request) < size - 4:
        request += peer.recv(size - 4 - len(request))
    peer.sendall(ACK); peer.settimeout(.5); data = b''; started = time.monotonic()
    while len(data) < len(capture.UPLOAD_JPEG) + 4 and time.monotonic() - started < 2:
        try:
            chunk = peer.recv(65536)
        except socket.timeout:
            continue
        except OSError:
            break
        if not chunk:
            break
        data += chunk
    seen['data'] = data
    if phase == 'after_answer_s1':
        peer.sendall(ACK)
    elif phase == 'after_answer_s0':
        peer.sendall(S0)
    elif phase == 'after_device_close':
        seen['end'] = ('device_closed', time.monotonic()); peer.close(); return
    peer.settimeout(.1); started = time.monotonic()
    while time.monotonic() - started < 4:
        try:
            chunk = peer.recv(65536)
        except socket.timeout:
            continue
        except OSError:
            seen['end'] = ('reset', time.monotonic()); return
        if not chunk:
            seen['end'] = ('eof', time.monotonic()); return
    seen['end'] = ('open', time.monotonic())


class CloseUploadHandle(unittest.TestCase):
    SECTION = SECTIONS['close_upload_handle']

    def test_matches_the_sdk_in_every_phase(self):
        self.assertEqual(sorted(self.SECTION), sorted(capture.CLOSE_UPLOAD_PHASES))
        for phase in capture.CLOSE_UPLOAD_PHASES:
            row = self.SECTION[phase]
            with self.subTest(phase=phase):
                self.assertEqual(row['commands'], [upload.PIC_UPLOAD])  # nothing sent by the close
                device = Device(); seen = {}
                thread = threading.Thread(target=device_side, args=(device, phase, seen), daemon=True); thread.start()
                job = upload.PicUpload(device, capture.UPLOAD_JPEG, struct.pack('<I', 80) + bytes(76), _allow_write=True)
                if phase != 'immediately':
                    time.sleep(1.0)
                self.assertEqual([job.state(), job.progress()], [row['before'][0]['ret'], row['before'][1]['ret']])
                closed_at = time.monotonic()
                self.assertEqual(row['first_close'], {'err': 0, 'ret': 1}); self.assertTrue(job.close_upload_handle())
                self.assertEqual(row['second_close'], {'err': 12, 'ret': 0})
                for call, sdk in ((job.close_upload_handle, row['second_close']), (job.state, row['after']['state']), (job.progress, row['after']['progress'])):
                    with self.assertRaises(upload.UploadError) as caught:
                        call()
                    self.assertEqual(caught.exception.sdk_error, sdk['err'])
                self.assertEqual(row['after']['upload_close'], {'err': 12, 'ret': 0})
                thread.join(6)
                self.assertEqual(seen['end'][0], row['device_end'])
                if phase != 'immediately':  # the SDK ended the connection at the answer, or the close did
                    self.assertEqual(seen['end'][1] < closed_at, row['end_before_close'])
                    self.assertEqual(seen['data'] == struct.pack('!I', len(capture.UPLOAD_JPEG) + 4) + capture.UPLOAD_JPEG, row['data_equals_file'])


class DownloadStateInfo(unittest.TestCase):
    SECTION = SECTIONS['download_state_info']

    def test_never_true_and_only_zeroes_a_140_byte_structure(self):
        self.assertTrue(self.SECTION['handle_ok'])
        progress = [point['download_state'] for point in self.SECTION['points']]
        self.assertEqual(progress[0][0], 2); self.assertEqual(progress[-1], [1, 100])  # running, then done
        for point in self.SECTION['points']:
            for label, row in point['rows'].items():
                self.assertNotIn('violation', row, label)  # never read or written past the structure
                self.assertEqual((row['ret'], row['err']), (0, 0), label)
                if label in ('140', '140_in_1024', '140_dword_0'):
                    expected = [0, 140] if label != '140_dword_0' else None
                    self.assertEqual(row['written'], expected, label)
                    if expected:
                        self.assertEqual(row['written_values'], [0], label)
                else:
                    self.assertIsNone(row['written'], label)
        for download_type, row in self.SECTION['types'].items():
            self.assertTrue(row['handle_ok'], download_type)
            self.assertEqual((row['call']['ret'], row['call']['err'], row['call']['written']), (0, 0, [0, 140]), download_type)
        for label in ('after_stop', 'unknown_handle'):
            self.assertEqual((self.SECTION[label]['ret'], self.SECTION[label]['err'], self.SECTION[label]['written']), (0, 12, None))


class StopUpgradeDuringTransfer(unittest.TestCase):
    SECTION = SECTIONS['stop_upgrade_transfer']
    ERRORS = {'ack': 12, 'none': 10, 's0': 9, 's13': 23}

    def test_never_true_and_the_transfer_goes_on(self):
        self.assertEqual(sorted(self.SECTION), sorted('%s/%d' % (r, d) for r in capture.STOP_UPGRADE_REPLIES for d in (0, 1)))
        for label, row in self.SECTION.items():
            reply, dword = label.split('/')
            with self.subTest(case=label):
                self.assertTrue(row['transfer_handle_ok'])
                self.assertEqual((row['result'], row['error']), (0, self.ERRORS[reply]))  # error set by the SDK (primed to 17)
                self.assertTrue(row['transfer_went_on']); self.assertEqual(row['after'], [2, 0])
                self.assertEqual(row['transfer_end_after_close'], 'reset'); self.assertEqual(row['close_upgrade_handle'], 1)
                structure = struct.pack('<II', 56, int(dword)) + bytes(48)
                self.assertEqual(row['stop_tails'], [files.stop_upgrade_tail(structure).hex()])


if __name__ == '__main__':
    unittest.main()
