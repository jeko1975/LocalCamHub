# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Priority-1 preview / playback / alarm functions against the SDK capture (sections
'record_label', 'file_by_name_v50', 'realplay_legacy', 'legacy_entry_points',
'message_callback_v30', 'file_outputs', 'es_callback', 'rtsp_special' and 'ps_mux' of test_rest_functions_sdk_fixtures.json).

The fixture was recorded by tools/rest_functions_sdk_capture.py from HCNetSDK V6.1.9.4 on
loopback fake devices with synthetic data. These tests never load the DLL.
"""
from datetime import datetime
import hashlib
import json
from pathlib import Path
import random
import struct
import sys
import time
import unittest

from localcamhub_app.cameras.hikvision import camera_native_playback as wire
from localcamhub_app.cameras.hikvision import camera_native_playback_rest as rest
from localcamhub_app.cameras.hikvision import camera_native_preview_ext as ext

ROOT = Path(__file__).resolve().parents[1]
FIXTURE_DIR = Path(__file__).resolve().parent / 'fixtures'
sys.path.insert(0, str(ROOT / 'tools'))
import rest_functions_sdk_capture as capture  # noqa: E402
import sdk_oracle as oracle  # noqa: E402

SECTIONS = json.loads((FIXTURE_DIR / 'test_rest_functions_sdk_fixtures.json').read_text(encoding='utf-8'))['sections']
START = datetime(2026, 5, 4, 10, 0, 0)  # pe.START of the capture


class RecordingTransfer:
    """Stands for an open playback Transfer: records what is sent, has nothing to read."""
    def __init__(self):
        self.sent = []

    def _send(self, command, tail):
        self.sent.append((command, tail))


class InsertRecordLabel(unittest.TestCase):
    SECTION = SECTIONS['record_label']

    def test_requests_and_result_match_the_sdk(self):
        self.assertEqual(len(self.SECTION['cases']), len(capture.LABEL_CASES))
        for label, row in self.SECTION['cases'].items():
            with self.subTest(case=label):
                self.assertTrue(row['handle_ok'])
                # Whatever the device answered, the SDK returned TRUE and zeroed 64 bytes.
                self.assertEqual(row['result'], {'err': 0, 'ret': 1})
                identify = bytes.fromhex(row['identify_hex'])
                self.assertEqual(identify[:64], bytes(64)); self.assertEqual(identify[64:], b'\xee' * (len(identify) - 64))
                first, second = row['requests']
                token = bytes.fromhex(first['tail_hex'])[:16]
                transfer = RecordingTransfer()
                result = rest.insert_record_label(transfer, START, b'label', token=token, _allow_write=True)
                self.assertEqual(result, {'ok': True, 'identify': bytes(64), 'device_state_verified': False})
                self.assertEqual([(command, tail.hex()) for command, tail in transfer.sent],
                                 [(first['command'], first['tail_hex']), (second['command'], second['tail_hex'])])
                self.assertEqual([first['size'], second['size']], [32 + len(t) for _, t in transfer.sent])

    def test_write_opt_in_first(self):
        with self.assertRaises(wire.WriteBlocked):
            rest.insert_record_label(None, None, None)
        transfer = RecordingTransfer()
        result = rest.insert_record_label(transfer, START, b'x', _allow_write=True)
        self.assertTrue(rest.is_label_token(transfer.sent[0][1][:16])); self.assertTrue(result['ok'])


class FileByNameV50(unittest.TestCase):
    SECTION = SECTIONS['file_by_name_v50']

    def test_open_request_matches_the_sdk(self):
        for label, row in self.SECTION['names'].items():
            name = capture.V50_NAMES[label]
            with self.subTest(name=label):
                self.assertTrue(row['v50']['handle_ok'])
                sdk = row['v50']['requests'][0]
                self.assertEqual(sdk['command'], wire.OPEN_BY_NAME)
                self.assertEqual(bytes.fromhex(sdk['tail_hex']), name[:rest.V50_NAME_LIMIT])
                if len(name) <= 32:  # the native catalog limit (as GetFileByName)
                    self.assertEqual(row['v50']['requests'], row['legacy']['requests'])
                    self.assertEqual(wire.open_by_name_tail(name[:rest.V50_NAME_LIMIT]).hex(), sdk['tail_hex'])
                else:
                    with self.assertRaises(wire.PlaybackError):
                        wire.open_by_name_tail(name[:rest.V50_NAME_LIMIT])

    def test_rest_of_the_structure(self):
        fills = self.SECTION['fills']; typical = self.SECTION['names']['typical']['v50']['requests']
        for label in ('rest_01', 'rest_ff'):
            self.assertEqual((fills[label]['handle_ok'], fills[label]['requests']), (True, typical))
        for label in ('byte16_1', 'byte16_ff'):
            self.assertEqual((fills[label]['handle_ok'], fills[label]['err'], fills[label]['requests']), (False, 7, []))
        with self.assertRaises(wire.PlaybackError):
            rest.get_file_by_name_v50(None, b'ch01_0001.mp4', 'x.mp4', byte16=1)
        for label in ('null_local', 'null_name'):
            self.assertEqual(self.SECTION['nulls'][label], {'err': 17, 'handle_ok': False, 'requests': 0})
        with self.assertRaises(rest.PlaybackRestRefused) as caught:
            rest.get_file_by_name_v50(None, None, 'x.mp4')
        self.assertEqual(caught.exception.sdk_error, 17)
        self.assertEqual(self.SECTION['busy'], {'legacy': {'err': 5, 'handle_ok': False}, 'v50': {'err': 5, 'handle_ok': False}})

    def test_download_equals_get_file_by_name(self):
        v50, legacy = self.SECTION['downloads']['v50'], self.SECTION['downloads']['legacy']
        self.assertTrue(v50['file_is_header_plus_media'])
        for key in ('handle_ok', 'start_ok', 'stop_ok', 'positions_tail', 'file_len', 'file_sha256', 'requests'):
            self.assertEqual(v50[key], legacy[key], key)

    def test_native_uses_the_get_file_by_name_download(self):
        calls = []
        original = rest.session_api.get_file_by_name
        rest.session_api.get_file_by_name = lambda session, name, path, **options: calls.append((name, path, options)) or 'done'
        try:
            self.assertEqual(rest.get_file_by_name_v50('s', b'ch01_0001.mp4', 'out.mp4', idle=5), 'done')
            rest.get_file_by_name_v50('s', b'e' * 120, 'out.mp4')
        finally:
            rest.session_api.get_file_by_name = original
        self.assertEqual(calls[0], (b'ch01_0001.mp4', 'out.mp4', {'idle': 5}))
        self.assertEqual(len(calls[1][0]), rest.V50_NAME_LIMIT)


class RealPlayLegacy(unittest.TestCase):
    SECTION = SECTIONS['realplay_legacy']

    def test_tcp_open_matches_the_sdk(self):
        from localcamhub_app.cameras.hikvision import camera_native_preview as preview
        for form, rows in self.SECTION.items():
            for (channel, mode) in capture.LEGACY_LINKS:
                row = rows['%d/%#x' % (channel, mode)]
                with self.subTest(form=form, channel=channel, mode=mode):
                    sdk = row['requests'][0]
                    if mode & 0x7FFFFFFF == 0:
                        self.assertTrue(row['handle_ok'])
                        self.assertEqual((sdk['command'], sdk['bytes30_32']), (preview.OPEN_TCP, '0000'))
                        self.assertEqual(preview.open_tail(preview.legacy_link(channel, mode)).hex(), sdk['tail_hex'])
                    else:
                        self.assertNotEqual(sdk['command'], preview.OPEN_TCP)
                        with self.assertRaises(preview.PreviewNotSent):
                            preview.legacy_link(channel, mode)


class LegacyEntryPoints(unittest.TestCase):
    """The legacy entry points behave as their SDK-compared V40 forms (same stream)."""
    SECTION = SECTIONS['legacy_entry_points']

    def test_callbacks_deliver_the_same_data(self):
        rows = self.SECTION['preview_callbacks']
        a, b = rows['NET_DVR_SetRealDataCallBack'], rows['NET_DVR_SetRealDataCallBackEx']
        self.assertEqual((a['set'], b['set']), (1, 1)); self.assertGreater(a['data']['calls'], 0)
        self.assertEqual(a['data'], b['data'])
        rows = self.SECTION['playback_callbacks']
        a, b = rows['NET_DVR_SetPlayDataCallBack_V40'], rows['NET_DVR_SetPlayDataCallBack']
        self.assertGreater(a['data']['calls'], 0)
        for key in ('calls', 'kinds', 'bytes_sha256', 'first_hex'):
            self.assertEqual(a['data'][key], b['data'][key], key)
        self.assertEqual(b['data']['users'], [0x55])

    def test_controls_match_v40(self):
        legacy, v40 = self.SECTION['controls']['legacy'], self.SECTION['controls']['v40']
        self.assertEqual([s['code'] for s in legacy], [code for code, _ in capture.LEGACY_CONTROLS])
        self.assertEqual(legacy, v40)
        self.assertEqual({s['code']: [r['command'] for r in s['requests']] for s in legacy if s['requests']},
                         {wire.PLAYSTART: [0x30103], wire.PLAYPAUSE: [0x30107], wire.PLAYRESTART: [0x30108]})

class MessageCallbackV30(unittest.TestCase):
    SECTION = SECTIONS['message_callback_v30']

    def masked(self, form, event):
        alarmer = bytearray(bytes.fromhex(event['alarmer'])); buffer = bytearray(bytes.fromhex(event['buffer']))
        run = self.SECTION[form]
        self.assertEqual(alarmer[8], run['login_id']); self.assertEqual(struct.unpack_from('<H', alarmer, 102)[0], run['device_port'])
        alarmer[8] = 0; alarmer[102:104] = bytes(2)
        if event['command'] == 0x4007:
            self.assertNotEqual(buffer[152:160], bytes(8)); buffer[152:160] = bytes(8)  # pAlarmData pointer
        return dict(event, alarmer=bytes(alarmer).hex(), buffer=bytes(buffer).hex())

    def test_v30_delivers_what_v31_delivers(self):
        self.assertEqual((self.SECTION['V30']['set'], self.SECTION['V31']['set']), (1, 1))
        for name in capture.MESSAGE_PUSHES:
            v30, v31 = self.SECTION['V30']['pushes'][name], self.SECTION['V31']['pushes'][name]
            with self.subTest(push=name):
                self.assertEqual(len(v30), 0 if name == 'heartbeat' else 1)
                self.assertEqual([self.masked('V30', e) for e in v30], [self.masked('V31', e) for e in v31])
                self.assertTrue(all(e['user'] == 0x66 for e in v30))

class FileOutputs(unittest.TestCase):
    """Files written from the same loopback streams (section 'file_outputs')."""
    SECTION = SECTIONS['file_outputs']

    def test_playback_save_equals_the_sdk_file(self):
        import hashlib
        import tempfile
        from unittest import mock
        from localcamhub_app.cameras.hikvision import camera_native_playback_session as playback
        import test_native_playback_session as fake
        import playback_sdk_capture as ps
        sdk = self.SECTION['playback']['before_start']
        self.assertEqual((sdk['save']['ret'], sdk['stop']['ret'], sdk['stop_again']), (1, 1, {'err': 12, 'ret': 0}))
        self.assertTrue(sdk['file']['equals_reference'])
        with tempfile.TemporaryDirectory() as folder, mock.patch.object(fake, 'SYSTEM', ps.SYSTEM):
            saved = Path(folder) / 'saved.bin'
            with fake.FakeCamera(media=ps.MEDIA):
                handle = playback.play_back_by_time(fake.session(), 1, START, START.replace(minute=5))
                handle.save(saved)  # before START, as in the SDK case
                handle.start(); self.assertEqual(handle.run(), 'complete'); handle.stop_save()
            data = saved.read_bytes()
        self.assertEqual((len(data), hashlib.sha256(data).hexdigest()), (sdk['file']['size'], sdk['file']['sha256']))
        # Saving after the stream already passed: the SDK wrote the system header only.
        late = self.SECTION['playback']['after_start']['file']
        self.assertEqual(bytes.fromhex(late['head_hex']), ps.SYSTEM); self.assertEqual(late['size'], len(ps.SYSTEM))

    def test_capture_jpeg_file_equals_the_sdk_file(self):
        import hashlib
        import tempfile
        from localcamhub_app.cameras.hikvision import camera_native_preview as preview
        import test_native_preview as fake
        jpeg = bytes.fromhex(self.SECTION['jpeg_hex'])
        sdk = self.SECTION['capture_jpeg']['jpeg/none']
        self.assertTrue(sdk['file']['equals_reference'])
        with tempfile.TemporaryDirectory() as folder:
            with fake.PreviewCamera(replies={preview.JPEG_COMMAND: fake.support.frame(1, 1, jpeg)}) as camera:
                device = fake.Base.session(None, camera)
                target = preview.capture_jpeg_file(device, 1, Path(folder) / 'a.jpg')
                sent = camera.sent(preview.JPEG_COMMAND)[0][32:].hex()
            data = target.read_bytes()
        self.assertEqual((len(data), hashlib.sha256(data).hexdigest()), (sdk['file']['size'], sdk['file']['sha256']))
        self.assertEqual(sent, sdk['requests'][0]['tail_hex'])
        for label, code in (('status0', 9), ('status2', 2), ('close', 9)):
            with self.subTest(reply=label):
                row = self.SECTION['capture_jpeg']['%s/existing' % label]
                self.assertEqual((row['ok'], row['err']), (0, code))
                self.assertEqual(row['file']['size'], 5000)  # the existing file is left alone
                reply = 'close' if label == 'close' else struct.pack('!4I', 16, 1, 0 if label == 'status0' else 2, 0)
                with tempfile.TemporaryDirectory() as folder, fake.PreviewCamera(replies={preview.JPEG_COMMAND: reply}) as camera:
                    with self.assertRaises(preview.PreviewRefused) as caught:
                        preview.capture_jpeg_file(fake.Base.session(None, camera), 1, Path(folder) / 'b.jpg')
                    self.assertEqual(caught.exception.sdk_error, code)
                    self.assertFalse((Path(folder) / 'b.jpg').exists())
    def test_stop_playback_save_follows_the_sdk(self):
        import tempfile
        from unittest import mock
        from localcamhub_app.cameras.hikvision import camera_native_playback_session as playback
        import test_native_playback_session as fake
        import playback_sdk_capture as ps
        rows = self.SECTION['playback']
        self.assertEqual(rows['before_start']['stop'], {'err': 0, 'ret': 1})
        self.assertEqual(rows['before_start']['stop_again'], {'err': 12, 'ret': 0})
        self.assertEqual(rows['never_saved']['stop'], {'err': 12, 'ret': 0})
        with tempfile.TemporaryDirectory() as folder, mock.patch.object(fake, 'SYSTEM', ps.SYSTEM):
            with fake.FakeCamera(media=ps.MEDIA):
                handle = playback.play_back_by_time(fake.session(), 1, START, START.replace(minute=5))
                with self.assertRaises(playback.SaveNotActive) as caught:
                    handle.stop_save()  # never saved
                self.assertEqual(caught.exception.sdk_error, 12)
                handle.save(Path(folder) / 's.bin'); handle.start(); handle.run()
                self.assertIs(handle.stop_save(), True)
                with self.assertRaises(playback.SaveNotActive) as caught:
                    handle.stop_save()  # second stop
                self.assertEqual(caught.exception.sdk_error, 12)

    def test_capture_jpeg_status13_gives_23(self):
        import tempfile
        from localcamhub_app.cameras.hikvision import camera_native_preview as preview
        import test_native_preview as fake
        self.assertEqual(self.SECTION['capture_jpeg']['status13/none'], dict(self.SECTION['capture_jpeg']['status13/none'], ok=0, err=23))
        for label in ('status13', 'status13_with_body'):
            self.assertEqual(self.SECTION['capture_jpeg_new'][label]['err'], 23)
        for reply in (struct.pack('!4I', 16, 1, 13, 0), struct.pack('!4I', 19, 1, 13, 0) + b'xyz'):
            with self.subTest(reply=reply.hex()), tempfile.TemporaryDirectory() as folder:
                with fake.PreviewCamera(replies={preview.JPEG_COMMAND: reply}) as camera:
                    with self.assertRaises(preview.PreviewRefused) as caught:
                        preview.capture_jpeg(fake.Base.session(None, camera), 1)
                    self.assertEqual((caught.exception.status, caught.exception.sdk_error), (13, 23))
                    with self.assertRaises(preview.PreviewRefused) as caught:
                        preview.capture_jpeg_file(fake.Base.session(None, camera), 1, Path(folder) / 'c.jpg')
                    self.assertEqual(caught.exception.sdk_error, 23); self.assertFalse((Path(folder) / 'c.jpg').exists())

    def test_save_real_data_was_not_comparable(self):
        rows = self.SECTION['preview']
        for label in ('nowindow_after_header', 'window_after_header', 'window_before_header', 'window_v30_type0', 'window_v30_type1'):
            self.assertEqual(rows[label]['save'], {'err': 0, 'ret': 0}, label)
            self.assertEqual(rows[label]['file']['size'], 0, label)
        self.assertEqual(rows['existing_file']['save']['err'], 34); self.assertEqual(rows['existing_file']['file']['size'], 0)

class EsCallback(unittest.TestCase):
    """SetESCallBack on a RealPlaySpecial session (section 'es_callback'): the native
    EsDelivery fed with the same packs must make the same callbacks, byte for byte."""
    SECTION = SECTIONS['es_callback']['cases']

    def run_native(self, case):
        delivery = ext.EsDelivery(capture.ES_IMKH)
        for pack in case['before']:
            self.assertEqual(delivery.feed(pack), [])
        got = delivery.register()
        for pack in case['after']:
            got += delivery.feed(pack)
        return got

    def test_matches_the_sdk(self):
        cases = capture.es_callback_cases()
        self.assertEqual(sorted(cases), sorted(self.SECTION))
        self.assertGreaterEqual(sum(label.startswith('random_') for label in cases), 8)
        for label, case in cases.items():
            row = self.SECTION[label]
            with self.subTest(case=label):
                self.assertTrue(row['handle_ok']); self.assertEqual(row['set'], [1, 0])
                self.assertTrue(row['first_is_handle']); self.assertTrue(row['user_back'])
                self.assertEqual(row['header_hex'], capture.ES_IMKH.hex())
                self.assertEqual(row['rtsp_methods'][:3], ['DESCRIBE', 'SETUP', 'PLAY'])
                if case.get('split'):
                    # A pack split over two RTP packets: the SDK delivered the header only;
                    # natively such a payload is not a complete pack and is refused.
                    self.assertEqual([c[0] for c in row['callbacks']], [ext.ES_HEADER])
                    with self.assertRaises(ext.EsShapeError):
                        ext.EsDelivery(capture.ES_IMKH).feed(case['after'][0][:len(case['after'][0]) // 2])
                    continue
                got = self.run_native(case)
                self.assertEqual([[kind, len(data), hashlib.sha256(data).hexdigest()] for kind, data in got], row['callbacks'])

    def test_delivery_rules(self):
        es = b'\0\0\0\1' + capture.es_slice(random.Random(1), 0x41, 2, 50)
        pack = capture.es_pack([es])
        self.assertEqual(ext.es_pack_deliveries(pack), [(ext.ES_FRAME_I, es * 2)])
        self.assertEqual(ext.es_pack_deliveries(capture.es_pack([es], headers='m')), [(ext.ES_FRAME_I, es * 3)])
        self.assertEqual(ext.es_pack_deliveries(capture.es_pack([es[:9], es[9:]])), [(ext.ES_FRAME_I, es + es + es[9:])])
        audio = bytes(range(1, 255)) + b'xy'
        self.assertEqual(ext.es_pack_deliveries(capture.es_pack([audio], 0xC0, pts=90)), [(ext.ES_AUDIO, audio)] * 2)
        self.assertEqual(ext.es_pack_deliveries(capture.es_pack([audio], 0xC0)), [(ext.ES_AUDIO, audio[252:])] * 2)
        self.assertEqual(ext.es_pack_deliveries(capture.es_pack([audio[:252]], 0xC0)), [])
        delivery = ext.EsDelivery(capture.ES_IMKH)
        self.assertEqual(delivery.feed(pack), [])  # before registration: dropped
        self.assertEqual(delivery.register(), [(ext.ES_HEADER, capture.ES_IMKH)])
        self.assertEqual(delivery.feed(pack), [])  # held until the next pack
        self.assertEqual(delivery.feed(pack), [(ext.ES_FRAME_I, es * 2)])

    def test_unmeasured_shapes_are_refused(self):
        slice_nal = capture.es_slice(random.Random(2), 0x41, 0, 40)
        es = b'\0\0\0\1' + slice_nal
        refused = {
            'three_byte_start': capture.es_pack([b'\0\0\1' + slice_nal]),
            'no_start_code': capture.es_pack([slice_nal]),
            'nal_2_before_slice': capture.es_pack([b'\0\0\0\1\x62\x88\x99' + es]),
            'other_stream': capture.es_pack([es], 0xE1),
            'audio_two_pes': capture.es_pack([b'abc', b'def'], 0xC0),
            'mixed': capture.es_pack([es]) + capture.es_pes(0xC0, b'abc'),
            'other_map': capture.es_pack([es])[:14] + capture.ES_MAP_UNIT[:-1] + b'\1' + capture.es_pes(0xE0, es),
            'pes_stuffing': capture.es_pack([])[:14] + b'\0\0\1\xe0' + struct.pack('!H', 6 + len(es)) + b'\x80\x00\x03\xff\xff\xff' + es,
            'truncated': capture.es_pack([es])[:-3],
            'not_a_pack': es,
        }
        for label, pack in refused.items():
            with self.subTest(case=label):
                delivery = ext.EsDelivery(capture.ES_IMKH); delivery.register()
                with self.assertRaises(ext.EsShapeError):
                    delivery.feed(pack)
                with self.assertRaises(ext.EsShapeError):  # nothing more after a refused shape
                    delivery.feed(capture.es_pack([es]))
        for header in (capture.ES_IMKH[:8] + b'\4\0' + capture.ES_IMKH[10:], capture.ES_IMKH[:10] + b'\5\0' + capture.ES_IMKH[12:], capture.ES_IMKH[:39]):
            with self.assertRaises(ext.EsShapeError):
                ext.EsDelivery(header)


class RealPlaySpecialRtsp(unittest.TestCase):
    """RealPlaySpecial on the loopback RTSP fake (section 'rtsp_special'): the native session
    must send the SDK's requests byte for byte and give SetESCallBack the same callbacks."""
    SECTION = SECTIONS['rtsp_special']['cases']
    CREDENTIALS = (b'synthetic', b'synthetic-only')  # the synthetic bench login of tools/sdk_oracle.py

    def run_native(self, case, row):
        fake = capture.RtspSpecialFake(case); got = []
        heartbeats = sum(text.startswith('HEARTBEAT ') for text in row['requests'])
        try:
            if case.get('no_server'):
                with self.assertRaises(ext.SpecialError) as caught:
                    ext.RealPlaySpecialSession('rtsp://127.0.0.1:9/x', self.CREDENTIALS)
                return caught.exception.sdk_error, fake, got
            try:
                session = ext.RealPlaySpecialSession(fake.url(), self.CREDENTIALS, heartbeat_seconds=.4 if heartbeats else 60,
                                                     _connect_address=(oracle.LOOPBACK, fake.port))
            except ext.SpecialError as failure:
                time.sleep(.1)
                return failure.sdk_error, fake, got
            session.set_es_callback(lambda handle, kind, data, user: got.append([kind, len(data), hashlib.sha256(data).hexdigest()]), 0x1234)
            fake.go.set(); fake.packs_sent.wait(20); time.sleep(.4)
            deadline = time.monotonic() + 10
            while sum(data.startswith(b'HEARTBEAT ') for data in session.sent) < heartbeats and time.monotonic() < deadline:
                time.sleep(.01)
            session.stop(); time.sleep(.2)
            self.assertIsNone(session.error)
            return 0, fake, got
        finally:
            fake.close()

    def test_requests_and_es_callbacks_match_the_sdk(self):
        cases = capture.rtsp_special_cases()
        self.assertEqual(sorted(cases), sorted(self.SECTION))
        for label, case in cases.items():
            row = self.SECTION[label]
            with self.subTest(case=label):
                self.assertEqual(row['queries'], [ext.RTSP_PORT_QUERY_TAIL.hex()])  # sent, reply ignored
                error, fake, got = self.run_native(case, row)
                self.assertEqual(error, row['sdk_error'])
                requests = [text.replace(':%d/' % fake.port, ':{port}/') for _, text in fake.requests]
                self.assertEqual(requests, row['requests'])
                if row['handle_ok']:
                    self.assertEqual(row['set_es'], [1, 0])
                    self.assertEqual(got, row['es_callbacks'])

    def test_heartbeat_every_five_seconds(self):
        for label in ('session_plain_heartbeat', 'digest_heartbeat'):
            row = self.SECTION[label]
            times = [t for t, text in zip(row['after_play_s'], row['requests']) if text.startswith('HEARTBEAT ')]
            self.assertEqual(times, [ext.SPECIAL_HEARTBEAT_SECONDS, 2 * ext.SPECIAL_HEARTBEAT_SECONDS], label)

    def test_data_callback_is_not_silent_in_the_sdk(self):
        # The SDK re-multiplexes the stream for the RealPlaySpecial data callback (type 1
        # header, then type 2 blocks) once a PSM goes by: PsMux, compared in PsMuxDataCallback.
        called = [label for label, row in self.SECTION.items() if row['data_calls']]
        self.assertTrue(called)
        for label in called:
            kinds = [kind for kind, _ in self.SECTION[label]['data_calls']]
            self.assertEqual(kinds[0], ext.PS_MUX_HEADER); self.assertEqual(set(kinds[1:]), {ext.PS_MUX_DATA})
            self.assertEqual(self.SECTION[label]['data_calls'][0][1], 40)

    def test_request_texts(self):
        url = 'rtsp://127.0.0.1/Streaming/Channels/101'
        digest = ('digest', b'synthetic', b'synthetic-only', 'Synthetic', capture.SPECIAL_NONCE)
        line = ext.special_authorization(digest, 'SETUP', url)
        ha1 = hashlib.md5(b'synthetic:Synthetic:synthetic-only').hexdigest()
        expected = hashlib.md5(('%s:%s:%s' % (ha1, capture.SPECIAL_NONCE, hashlib.md5(('SETUP:' + url).encode()).hexdigest())).encode()).hexdigest()
        self.assertTrue(line.endswith('uri="%s", response="%s"' % (url, expected)))
        self.assertEqual(ext.special_target('rtsp://u:p@cam.example:8554/x'), ('cam.example', 8554))
        self.assertEqual(ext.special_target('rtsp://cam.example/x'), ('cam.example', 554))
        for bad in ('http://x/', 'rtsp://x:0/', 'rtsp://x:99999/', 'rtsp://x/a b', 7):
            with self.assertRaises(ext.SpecialError):
                ext.special_target(bad)
        with self.assertRaises(ext.SpecialError):
            ext.special_challenge([('www-authenticate', 'Digest realm="r", nonce="n", algorithm="SHA-256"')])
        self.assertEqual(ext.special_challenge([]), ('basic',))


def map_clock(time_hex):
    """Wall-clock seconds the SDK used for its first PSM (decoded from its 7 time bytes)."""
    bits = ''.join(format(byte, '08b') for byte in bytes.fromhex(time_hex)); fields = []; pos = 3
    for width in (5, 4, 5, 5, 6, 6):
        fields.append(int(bits[pos:pos + width], 2)); pos += width
    year, month, day, hour, minute, second = fields
    return int(time.mktime((2000 + year, month, day, hour, minute, second, 0, 0, -1)))


class PsMuxDataCallback(unittest.TestCase):
    """The RealPlaySpecial data callback (section 'ps_mux'): PsMux fed with the same packs
    must make the same callbacks as the SDK, byte for byte (SHA-256), the PSM time taken
    from the SDK's own first PSM (its wall clock)."""
    SECTION = SECTIONS['ps_mux']['cases']

    def native(self, case, row):
        start = map_clock(row['first_map_time_hex'])
        mux = ext.PsMux(case.get('imkh', capture.ES_IMKH), clock=lambda: start); got = []
        for pack in case['packs']:
            got += mux.feed(pack)
        return got

    def test_matches_the_sdk(self):
        cases = capture.ps_mux_cases()
        self.assertEqual(sorted(cases), sorted(self.SECTION))
        self.assertGreaterEqual(sum(label.startswith('random_') for label in cases), 6)
        for label, case in cases.items():
            row = self.SECTION[label]
            with self.subTest(case=label):
                self.assertTrue(row['handle_ok'])
                got = self.native(case, row)
                self.assertEqual([[kind, len(data), hashlib.sha256(data).hexdigest()] for kind, data in got], row['callbacks'])

    def test_session_delivers_the_same_blocks(self):
        # End to end on the loopback fake: the native RTSP session feeds PsMux.
        for label in ('frame_types', 'random_0'):
            case = capture.ps_mux_cases()[label]; row = self.SECTION[label]
            fake = capture.RtspSpecialFake(case); got = []
            try:
                session = ext.RealPlaySpecialSession(fake.url(), RealPlaySpecialRtsp.CREDENTIALS,
                                                     lambda handle, kind, data, user: got.append([kind, len(data), hashlib.sha256(data).hexdigest()]),
                                                     0x77, clock=lambda: map_clock(row['first_map_time_hex']),
                                                     _connect_address=(oracle.LOOPBACK, fake.port))
                fake.go.set(); fake.packs_sent.wait(30); time.sleep(.4); session.stop()
                self.assertIsNone(session.error)
            finally:
                fake.close()
            self.assertEqual(got, row['callbacks'], label)

    def test_rules(self):
        self.assertEqual(ext.ps_mux_media_header(capture.ES_IMKH)[:12], b'IMKH\x03\x01\x00\x00\x02\x00\x00\x01')
        self.assertEqual(ext.ps_mux_pack_header(40, 2), bytes.fromhex('000001ba440004708401000003feffff00000002'))
        self.assertEqual(ext._sps_size(capture.es_sps(1920, 1080)), (1920, 1088))
        mux = ext.PsMux(capture.ES_IMKH, clock=lambda: 0)
        self.assertEqual(mux.feed(capture.ps_mux_frame(random.Random(1), 'P', 0)), [])  # before any PSM: dropped
        mux.feed(capture.es_pack([b'\0\0\0\1' + capture.es_slice(random.Random(2), 0x41, 3, 50)], headers='m', pts=3600))
        with self.assertRaises(ext.PsMuxShapeError):  # slice type 3 (SP) was not measured: refused when emitted
            mux.feed(capture.ps_mux_frame(random.Random(3), 'P', 7200))
        with self.assertRaises(ext.PsMuxShapeError):
            ext.PsMux(capture.ES_IMKH).feed(b'\0\0\1\xba' + bytes(10) + bytes(ext.PS_MUX_MAX_PACK))


class CoverageFile(unittest.TestCase):
    def test_entries_are_backed_by_sections(self):
        rows = json.loads((ROOT / 'docs' / 'coverage' / 'fn_p1_rest.json').read_text(encoding='utf-8'))
        names = [row['name'] for row in rows]
        self.assertEqual(len(names), len(set(names)))
        self.assertFalse(set(capture.P1_ENTRIES) & set(capture.P1_LIMITS))  # compared entries carry no "not compared" limit
        self.assertTrue(set(capture.P1_ENTRIES) | set(capture.P1_OPEN) <= set(names))
        for row in rows:
            if row['name'] in capture.P1_LIMITS:
                self.assertNotEqual(row['status'], 'sdk_compared'); self.assertTrue(row['blocker'].startswith('Not SDK-compared: '))
                self.assertTrue(row['evidence']); continue
            if row['name'] in capture.P1_OPEN:
                self.assertEqual(row['status'], 'not_done'); self.assertTrue(row['blocker']); continue
            section = capture.P1_ENTRIES[row['name']][0]
            self.assertIn(section, SECTIONS); self.assertEqual(row['status'], 'sdk_compared'); self.assertIn(section, row['evidence'])


if __name__ == '__main__':
    unittest.main()
