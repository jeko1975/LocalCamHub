# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Transparent parameters, VoiceRequest, backup progress and local-output playback against the SDK capture.

test_rest_functions_sdk_fixtures.json was recorded by tools/rest_functions_sdk_capture.py
from HCNetSDK V6.1.9.4 on loopback fake devices with synthetic data. These tests never
load the DLL and never contact a camera: they rebuild the native requests, feed the
native code the replies the SDK got and compare outcomes, on stubs and loopback sockets.
Also covers the loopback-only / atomic-write rules of the capture tools.
"""
from contextlib import contextmanager
from datetime import datetime
import json
from pathlib import Path
import socket
import struct
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

from localcamhub_app.cameras.hikvision import camera_native as native
from localcamhub_app.cameras.hikvision import camera_native_devfam as devfam
from localcamhub_app.cameras.hikvision import camera_native_playback as native_playback
from localcamhub_app.cameras.hikvision import camera_native_playback_rest as rest
from localcamhub_app.cameras.hikvision import camera_native_serial as serial
from localcamhub_app.cameras.hikvision import camera_native_voicecom as voicecom

ROOT = Path(__file__).resolve().parents[1]
FIXTURE_DIR = Path(__file__).resolve().parent / 'fixtures'
sys.path.insert(0, str(ROOT / 'tools'))
import devfam_functions_sdk_capture as devfam_capture  # noqa: E402  (pure helpers only; no SDK is loaded)
import devfam_picture_sdk_capture as picture_capture  # noqa: E402
import rest_functions_sdk_capture as rest_capture  # noqa: E402

DATA = json.loads((FIXTURE_DIR / 'test_rest_functions_sdk_fixtures.json').read_text(encoding='utf-8'))
SECTIONS = DATA['sections']
FAMILY = 0x63000000


class Stub:
    """Header framing of camera_native.Session.command; replies scripted per connection."""
    def __init__(self, replies=()):
        self.replies = list(replies); self.sent = []

    def command(self, number, tail=b''):
        return struct.pack('!4I', 32 + len(tail), FAMILY, 0, number) + bytes(16) + tail

    @contextmanager
    def wire(self, idle=8):
        stub = self

        class Wire:
            def send(self, packet):
                stub.sent.append(packet)

            def frame(self):
                item = stub.replies.pop(0)
                if item == 'close':
                    raise native.NativeNetworkError('closed')
                return item
        yield Wire()


def reply_for(label):
    """(family, status, command word, body) the SDK got for a capture reply label."""
    if label == 'close':
        return 'close'
    if label == 'ack':
        return (1, 1, 0, b'')
    if label.startswith('body'):
        import random
        size = int(label[4:]); return (1, 1, 0, random.Random(size).randbytes(size))
    return (1, int(label[1:]), 0, b'')


class Fixture(unittest.TestCase):
    def test_fixture_is_synthetic_and_loopback(self):
        self.assertTrue(DATA['loopback_peer_only']); self.assertTrue(DATA['synthetic_only']); self.assertTrue(DATA['no_camera_contacted'])
        self.assertEqual(set(SECTIONS), set(rest_capture.SECTIONS))


class TransparentParam(unittest.TestCase):
    def test_requests_carry_the_input_verbatim(self):
        for key, function, command in (('get', lambda d, data: serial.get_transparent_param(d, data, 4096), serial.TRANSPARENT_GET),
                                       ('set', lambda d, data: serial.set_transparent_param(d, data, _allow_write=True), serial.TRANSPARENT_SET)):
            for row in SECTIONS['transparent'][key]['input_sizes']:
                data = bytes((k * 7 + 3) & 255 for k in range(row['in_size']))
                with self.subTest(key=key, size=row['in_size']):
                    if not row['result'].get('ret'):
                        self.assertEqual(row['result']['err'], 17)
                        with self.assertRaises(serial.SerialError) as caught:
                            function(Stub(), data)
                        self.assertEqual(caught.exception.sdk_error, 17)
                        continue
                    stub = Stub([(1, 1, 0, b'')]); function(stub, data)
                    sdk = row['requests'][0]; packet = stub.sent[0]
                    self.assertTrue(sdk['tail_equals_input']); self.assertEqual(packet[32:], data)
                    self.assertEqual(struct.unpack_from('!I', packet, 12)[0], sdk['command']); self.assertEqual(sdk['command'], command)
                    self.assertEqual(struct.unpack_from('!I', packet, 4)[0], sdk['family']); self.assertEqual(len(packet), sdk['size'])
                    self.assertEqual(packet[30:32].hex(), sdk['bytes30_32'])

    def test_replies_like_the_sdk(self):
        for key in ('get', 'set'):
            for label, sdk in SECTIONS['transparent'][key]['replies'].items():
                reply = reply_for(label)
                with self.subTest(key=key, reply=label):
                    stub = Stub([reply])
                    call = (lambda: serial.get_transparent_param(stub, bytes(8), 4096)) if key == 'get' else \
                        (lambda: serial.set_transparent_param(stub, bytes(8), _allow_write=True))
                    if sdk['ret']:
                        result = call()
                        if key == 'get':
                            self.assertTrue(sdk['out_equals_body']); self.assertEqual(result, reply[3])
                    else:
                        with self.assertRaises(serial.SerialError) as caught:
                            call()
                        self.assertEqual(caught.exception.sdk_error, sdk['err'])
        for case, sdk in SECTIONS['transparent']['get']['out_size_vs_body'].items():
            out_size, size = map(int, case.split('/'))
            body = reply_for('body%d' % size)[3] if size else b''
            with self.subTest(case=case):
                stub = Stub([(1, 1, 0, body)])
                if sdk['ret']:
                    self.assertEqual(serial.get_transparent_param(stub, bytes(8), out_size), body)
                else:
                    with self.assertRaises(serial.SerialError) as caught:
                        serial.get_transparent_param(stub, bytes(8), out_size)
                    self.assertEqual(caught.exception.sdk_error, sdk['err'])
        self.assertEqual(SECTIONS['transparent']['get']['out_size_0']['err'], 17)
        with self.assertRaises(serial.SerialError) as caught:
            serial.get_transparent_param(Stub(), bytes(8), 0)
        self.assertEqual(caught.exception.sdk_error, 17)

    def test_set_needs_opt_in_before_anything(self):
        with self.assertRaises(serial.SerialError):
            serial.set_transparent_param(object(), object())


class VoiceRequest(unittest.TestCase):
    def test_tail_matches_the_sdk(self):
        compared = 0
        rows = list(SECTIONS['voice']['patterns'].values()) + list(SECTIONS['voice']['first_byte_sweep'].values())
        for row in rows:
            data = bytes.fromhex(row['input_hex'])
            sdk = row['requests'][0]
            stub = Stub([(1, 1, 0, b'')])
            self.assertTrue(voicecom.voice_request(stub, data, _allow_audio_output=True))
            packet = stub.sent[0]
            self.assertEqual(packet[32:].hex(), sdk['tail_hex']); self.assertEqual(len(packet), sdk['size'])
            self.assertEqual(struct.unpack_from('!I', packet, 12)[0], sdk['command']); self.assertEqual(packet[30:32].hex(), sdk['bytes30_32'])
            compared += 1
        self.assertGreater(compared, 15)

    def test_replies_and_guards(self):
        for label, sdk in SECTIONS['voice']['replies'].items():
            with self.subTest(reply=label):
                stub = Stub([reply_for(label)])
                if sdk['ret']:
                    self.assertTrue(voicecom.voice_request(stub, bytes(160), _allow_audio_output=True))
                else:
                    with self.assertRaises(voicecom.VoiceComError) as caught:
                        voicecom.voice_request(stub, bytes(160), _allow_audio_output=True)
                    self.assertEqual(caught.exception.sdk_error, sdk['err'])
        with self.assertRaises(voicecom.VoiceComError):
            voicecom.voice_request(object(), object())
        with self.assertRaises(voicecom.VoiceComError):
            voicecom.voice_request(Stub(), bytes(149), _allow_audio_output=True)
        self.assertEqual(SECTIONS['voice']['connections_per_call'], 1.0)


class LoopWire(native.Wire):
    def __init__(self, sock):
        self.deadline = time.monotonic() + 30; self.stop = None; self.idle = 30; self.last = time.monotonic()
        self.sock = sock; self.on_tick = None; sock.settimeout(1)


class BackupDevice(Stub):
    def __init__(self):
        super().__init__(); self.peer = None; self.ready = threading.Event()

    @contextmanager
    def wire(self, idle=8):
        mine, peer = socket.socketpair(); self.peer = peer
        transport = LoopWire(mine)
        stub = self
        original = transport.send

        def send(packet):
            stub.sent.append(packet); original(packet)
        transport.send = send
        self.ready.set()
        try:
            yield transport
        finally:
            transport.close()


class BackupProgress(unittest.TestCase):
    def run_scenario(self, frames, close_after):
        device = BackupDevice()
        structure = bytes(120)
        result = {}

        def serve():
            device.ready.wait(5); peer = device.peer
            size = struct.unpack('!I', peer.recv(4))[0]; data = b''
            while len(data) < size - 4:
                data += peer.recv(size - 4 - len(data))
            peer.sendall(struct.pack('!4I', 16, 1, 1, 0))
            states = []
            for item in frames:
                time.sleep(.05); peer.sendall(item); time.sleep(.1); states.append(job.progress())
            if close_after:
                peer.close(); time.sleep(.2); states.append(job.progress())
            result['states'] = states
        thread = threading.Thread(target=serve, daemon=True)
        thread.start()
        job = rest.BackupJob(device, 'NET_DVR_BackupByTime', structure, _allow_write=True)
        thread.join(10)
        return job, device, result['states']

    def test_progress_follows_pushed_frames_like_the_sdk(self):
        for label, frames_hex in ((k, v['frames_hex']) for k, v in SECTIONS['backup_progress'].items()):
            sdk = SECTIONS['backup_progress'][label]
            frames = [bytes.fromhex(f) if '...' not in f else struct.pack('!2I', 8 + 5000, 60) + bytes(5000) for f in frames_hex]
            with self.subTest(scenario=label):
                job, device, states = self.run_scenario(frames, label == 'closed')
                sdk_states = []
                for row in sdk['states']:
                    if not sdk_states or sdk_states[-1] != row[2]:
                        sdk_states.append(row[2])
                native_states = [0]
                for state in states:
                    if native_states[-1] != state:
                        native_states.append(state)
                self.assertEqual(native_states, sdk_states)
                self.assertTrue(job.stop()); self.assertTrue(sdk['stop']['ret'])
                self.assertEqual(sdk['stop_again']['err'], 12)
                with self.assertRaises(devfam.DevfamError) as caught:
                    job.stop()
                self.assertEqual(caught.exception.sdk_error, 12)
                self.assertEqual(sdk['requests_after_open'], [])  # StopBackup sends nothing
                self.assertEqual(len(device.sent), 1)

    def test_backup_needs_opt_in(self):
        with self.assertRaises(devfam.OptInRequired):
            rest.BackupJob(object(), 'NET_DVR_BackupByTime', object())
        for name in rest.BACKUP_NAMES:
            self.assertIn(name, devfam.FUNCTIONS, name)
            self.assertEqual(devfam.FUNCTIONS[name]['access'], 'write', name)


class ResponseCallbacks(unittest.TestCase):
    def test_setters_accept_anything_and_never_call_back_like_the_sdk(self):
        from localcamhub_app.cameras.hikvision import camera_native_preview_ext as preview_ext
        section = SECTIONS['response_callbacks']
        for setter, holder in (('NET_DVR_SetPreviewResponseCallBack', preview_ext.PreviewResponseCallbacks()),
                               ('NET_DVR_SetPlaybackResponseCallBack', rest.PlaybackResponseCallbacks())):
            row = section[setter]
            with self.subTest(setter=setter):
                for label in ('(user, cb, user data)', '(user, null, 0)', '(unknown user, cb, 0)', '(-1, cb, 0)', 'no arguments'):
                    self.assertEqual(row[label], {'err': 0, 'ret': 1})
                self.assertEqual(row['request_after_set']['ret'] >= 0, True)
                self.assertEqual((row['callbacks_after_request'], row['callbacks_after_handle_set'], row['sent_by_setters']), (0, 0, []))
                calls = []
                self.assertIs(holder.set(lambda *a: calls.append(a), 0x77), True); self.assertIs(holder.set(), True)
                self.assertEqual(calls, [])

    def test_preview_request_packet_comes_from_the_compared_layout(self):
        from localcamhub_app.cameras.hikvision import camera_native_preview_ext as preview_ext
        packet = preview_ext.preview_request(Stub(), 1, bytes(1024))
        self.assertEqual(struct.unpack_from('!I', packet, 12)[0], 0x30000)
        self.assertEqual(len(packet), 32 + devfam.FUNCTIONS['NET_DVR_PreviewRequest']['request']['out_size'] - 2)
        with self.assertRaises(devfam.NotMeasured):
            preview_ext.preview_request(Stub(), 1, b'\x01' * 1024)  # pointer fields must stay zero


class PassiveRequests(unittest.TestCase):
    """PreviewRequest / PlaybackRequest after the ACK: no stream, only the request token."""
    def calls(self):
        from localcamhub_app.cameras.hikvision import camera_native_preview_ext as preview_ext
        playback = lambda form: bytes(devfam_capture.base_virtual(devfam_capture.SPECS['NET_DVR_PlaybackRequest:%d' % form][2]))
        return {'NET_DVR_PreviewRequest': lambda stub, **o: preview_ext.send_preview_request(stub, 1, bytes(1024), **o),
                'NET_DVR_PlaybackRequest:1': lambda stub, **o: rest.playback_request(stub, playback(1), **o),
                'NET_DVR_PlaybackRequest:2': lambda stub, **o: rest.playback_request(stub, playback(2), **o)}

    def test_measured_behaviour_after_the_ack(self):
        section = SECTIONS['passive_requests']
        self.assertEqual(set(section), set(devfam.PASSIVE_REQUESTS))
        for name, row in section.items():
            with self.subTest(name=name):
                self.assertEqual(row['result'], {'err': 0, 'ret': 1})
                self.assertEqual(row['after_ack'][0][0], 'sdk_reset')  # the SDK drops the connection at once
                self.assertEqual((row['new_tcp_listen'], row['new_udp']), ([], []))
                if ':' in name:
                    self.assertTrue(row['request_252_le_equals_tick']); self.assertEqual(row['request_bytes_changed'], [252, 253, 254, 255])
                else:
                    self.assertTrue(row['output0_148_le_equals_tick']); self.assertEqual(row['output_bytes_written'], [[0, k] for k in range(148, 152)])

    def test_native_returns_the_token_and_maps_replies_like_the_sdk(self):
        for name, call in self.calls().items():
            for label, sdk in SECTIONS['passive_requests'][name]['replies'].items():
                with self.subTest(name=name, reply=label):
                    stub = Stub([reply_for(label)])
                    if sdk['ret']:
                        self.assertTrue(sdk['token_written'])
                        result = call(stub, _allow_control=True)
                        start = 30 + devfam.FUNCTIONS[name]['request']['volatile'][0][0]
                        self.assertEqual(result, {'accepted': True, 'token': struct.unpack_from('!I', stub.sent[0], start)[0]})
                    else:
                        self.assertFalse(sdk['token_written'])
                        with self.assertRaises(devfam.DevfamError) as caught:
                            call(stub, _allow_control=True)
                        self.assertEqual(caught.exception.sdk_error, sdk['err'])
                    self.assertEqual(len(stub.sent), sdk['requests'])
                    self.assertEqual(struct.unpack_from('!I', stub.sent[0], 12)[0], devfam.FUNCTIONS[name]['wire'])

    def test_opt_in_and_unmeasured_forms_are_refused_before_io(self):
        for name, call in self.calls().items():
            with self.subTest(name=name), self.assertRaises(devfam.OptInRequired):
                call(NoIO())
        with self.assertRaises(devfam.NotMeasured):
            rest.playback_request(NoIO(), b'\x03' + bytes(1023), _allow_control=True)


class RtspDataPlane(unittest.TestCase):
    def test_no_framing_tried_reached_a_callback(self):
        cases = SECTIONS['rtsp_data_plane']
        self.assertGreaterEqual(len(cases), 40)
        for label, row in cases.items():
            with self.subTest(case=label):
                self.assertEqual(row['callbacks'], 0)
                self.assertEqual(row['client_transport'], 'RTP/AVP/TCP;unicast;client_port=N-N+1;ssrc=0')
                if label.startswith('control_interleaved'):
                    # interleaved SETUP replies: the SDK never sends PLAY and fails with 424
                    self.assertEqual((row['handle_ok'], row['sdk_error'], row['rtsp_methods']), (False, 424, ['DESCRIBE', 'SETUP']))
                else:
                    self.assertTrue(row['handle_ok'])
                    self.assertEqual(row['data_first_hex'], struct.pack('!I', 12345678).hex())  # session number BE32
                    self.assertEqual(row['standard_set'], [1, 0])  # TRUE on an RTSP handle (FALSE/12 on TCP/UDP)
                    self.assertEqual(row['rtsp_methods'], ['DESCRIBE', 'SETUP', 'PLAY', 'TEARDOWN'])
                if label.startswith('udp'):
                    self.assertEqual(row['sdk_udp_bound'], 0)



class ClientRenderWindowless(unittest.TestCase):
    """The nine client-render calls without a play window, as the SDK answered on the bench."""
    def test_windowless_answers_match_the_sdk(self):
        from localcamhub_app.cameras.hikvision import camera_native_render_client as render
        section = SECTIONS['client_render_windowless']
        compared = 0
        for case, kind in (('preview_no_window', 'preview'), ('playback_no_window', 'playback'), ('unknown_handle', None)):
            calls = section[case] if kind is None else section[case]['calls']
            if kind is not None:
                self.assertTrue(section[case]['handle_ok']); self.assertEqual(section[case]['requests_during_calls'], [])
            for label, _name, _args in rest_capture.RENDER_CALLS:
                name = 'NET_DVR_' + label.split('(')[0]
                with self.subTest(case=case, call=label):
                    sdk = calls[label]
                    self.assertEqual(render.windowless(name, kind), (sdk['ret'], sdk['err']))
                    self.assertEqual(sdk.get('osd_written', []), [])  # no output written without a window
                    compared += 1
        self.assertEqual(compared, 3 * len(rest_capture.RENDER_CALLS))
        # The windowed path goes through PlayCtrl and answers differently: not reproduced natively.
        windowed = section['preview_hidden_window']['calls']
        self.assertEqual((windowed['GetRealPlayerIndex']['ret'], windowed['GetRealPlayerIndex']['err']), (0, 0))
        self.assertNotEqual((windowed['GetRealPlayerIndex']['ret'], windowed['GetRealPlayerIndex']['err']),
                            render.get_real_player_index('preview'))
        wrappers = {render.get_real_player_index: 'NET_DVR_GetRealPlayerIndex', render.get_playback_player_index: 'NET_DVR_GetPlayBackPlayerIndex',
                    render.get_real_play_osd_time: 'NET_DVR_GetRealPlayOsdTime', render.get_playback_osd_time: 'NET_DVR_GetPlayBackOsdTime',
                    render.refresh_play: 'NET_DVR_RefreshPlay', render.real_play_surface_changed: 'NET_DVR_RealPlaySurfaceChanged',
                    render.playback_surface_changed: 'NET_DVR_PlayBackSurfaceChanged', render.render_private_data: 'NET_DVR_RenderPrivateData',
                    render.render_private_data_ex: 'NET_DVR_RenderPrivateDataEx'}
        for function, name in wrappers.items():
            for kind in render.HANDLE_KINDS:
                self.assertEqual(function(kind), render.windowless(name, kind))
        with self.assertRaises(render.RenderError):
            render.windowless('NET_DVR_RefreshPlay', 'window')

    def test_private_data_is_extracted_without_drawing(self):
        from localcamhub_app.cameras.hikvision import camera_native_render_client as render
        pack = b'\x00\x00\x01\xba' + bytes((0x44, 0, 4, 0, 4, 1, 0, 0, 3, 0xF8))
        pts = 90000
        stamp = bytes((0x21 | ((pts >> 29) & 0x0E), (pts >> 22) & 0xFF, ((pts >> 14) & 0xFE) | 1, (pts >> 7) & 0xFF, ((pts << 1) & 0xFE) | 1))
        body = b'\x80\x80\x05' + stamp + b'private-bytes'
        private = b'\x00\x00\x01\xbd' + struct.pack('!H', len(body)) + body
        video = b'\x00\x00\x01\xe0\x00\x0d\x80\x80\x05\x21\x00\x01\x00\x01' + b'\x00\x00\x00\x01\x65'
        stream = pack + video + private + pack
        self.assertEqual(render.private_data([stream[:20], stream[20:]]), [(pts, b'private-bytes')])



class HandleCalls(unittest.TestCase):
    """Secret keys, playback NPQ, standard / transparent callbacks on native handle kinds."""
    KINDS = (('preview_tcp', 'preview'), ('preview_udp', 'preview'), ('playback', 'playback'), ('unknown_handle', None))

    def test_answers_match_the_sdk_for_every_native_handle_kind(self):
        from localcamhub_app.cameras.hikvision import camera_native_preview_ext as ext
        section = SECTIONS['handle_calls']; compared = 0
        for case, kind in self.KINDS:
            self.assertEqual(section[case]['handle_ok'], kind is not None)
            for label, sdk in section[case]['calls'].items():
                if not isinstance(sdk, dict) or label.startswith('transparent_callback'):
                    continue
                name = 'NET_DVR_' + label.split('(')[0]
                if name not in ext.HANDLE_CALLS:
                    continue  # GetNPQStat / SetNPQNotifyParam (preview) are covered elsewhere; SetESCallBack: EsDelivery (test_native_p1_rest)
                with self.subTest(case=case, call=label):
                    self.assertEqual(sdk.get('requests', []), [])  # nothing sent to the device
                    null = name in ext.NPQ_CALLS and label.endswith('NULL)')
                    self.assertEqual(ext.handle_call(name, kind, null_structure=null), (sdk['ret'], sdk['err']))
                    compared += 1
        self.assertGreaterEqual(compared, 4 * 21)
        with self.assertRaises(ext.HandleError):
            ext.handle_call('NET_DVR_SetESCallBack', 'preview')

    def test_transparent_callback_delivers_every_byte_as_type_2(self):
        from localcamhub_app.cameras.hikvision import camera_native_preview as preview
        from localcamhub_app.cameras.hikvision import camera_native_preview_ext as ext
        sdk = SECTIONS['handle_calls']['transparent_from_start']
        self.assertEqual(sdk['set'], {'err': 0, 'ret': 1}); self.assertTrue(sdk['received_equals_sent'])
        self.assertEqual({c[0] for c in sdk['calls']}, {2}); self.assertEqual(sdk['user_values'], [0x55])
        shape = SECTIONS['handle_calls']['preview_tcp']['calls']['transparent_callback_args']
        self.assertEqual((shape['handle_at'], shape['user_at'], shape['types']), ([0], [4], [2]))
        handle = preview.RealPlay.__new__(preview.RealPlay)
        handle._lock = threading.Lock(); handle._data = None; handle._es = None; handle._save = None
        handle._header_done = False; handle._prefix = bytearray(); handle.header = None; handle.retain_bytes = 0
        got = []
        self.assertEqual(ext.set_transparent_data_callback(handle, lambda h, kind, data, user: got.append((kind, data, user)), 0x55), (1, 0))
        header = bytes.fromhex(sdk['calls'][0][2])
        handle._deliver(header); handle._deliver(b'\x00\x00\x01\xba' + bytes(10))
        self.assertEqual(got, [(2, header, 0x55), (2, b'\x00\x00\x01\xba' + bytes(10), 0x55)])
        self.assertEqual(ext.set_transparent_data_callback(object(), lambda *a: None), (0, 12))  # playback / unknown handles
        udp = ext.UdpRealPlay.__new__(ext.UdpRealPlay)
        self.assertEqual(ext.set_transparent_data_callback(udp, print, 7), (1, 0)); self.assertEqual((udp.callback, udp.user), (print, 7))

    def test_es_callback_never_fired_on_the_bench(self):
        section = SECTIONS['handle_calls']
        self.assertEqual(section['es_h264_stream']['set'], {'err': 0, 'ret': 1}); self.assertEqual(section['es_h264_stream']['es_callbacks'], 0)


class ReadStub(Stub):
    """Short-connection framing (transport.read(16)) for the local-output playback calls."""
    @contextmanager
    def wire(self, idle=8):
        stub = self

        class Wire:
            def send(self, packet):
                stub.sent.append(packet)

            def read(self, size):
                item = stub.replies.pop(0)
                if item == 'close':
                    raise native.NativeNetworkError('closed')
                family, status, word, body = item
                return struct.pack('!4I', 16 + len(body), family, status, word)[:size]
        yield Wire()


LOC = SECTIONS['locdisplay']
LOC_START = datetime(2026, 11, 27, 10, 0, 0)
LOC_STOP = datetime(2026, 11, 27, 11, 0, 0)


def loc_times(words):
    return datetime(*words)


class LocDisplay(unittest.TestCase):
    """PlayBackByName/ByTimeLocDisplay, PlayControlLocDisplay, StopLocDisplayPlay."""
    def assert_request(self, packet, sdk):
        self.assertEqual(struct.unpack_from('!I', packet, 12)[0], sdk['command'])
        self.assertEqual(struct.unpack_from('!I', packet, 4)[0], sdk['family'])
        self.assertEqual(len(packet), sdk['size']); self.assertEqual(packet[30:32].hex(), sdk['bytes30_32'])
        self.assertTrue(packet[32:].hex().startswith(sdk['tail_hex']))

    def test_by_name_sends_the_name_bytes_like_the_sdk(self):
        for label, row in LOC['by_name']['names'].items():
            name = rest_capture.LOC_NAMES[label]
            with self.subTest(name=label):
                self.assertEqual(row['result'], {'err': 0, 'ret': 1})
                stub = ReadStub([(1, 1, 0, b'')])
                self.assertIs(rest.loc_display_by_name(stub, name, _allow_control=True), True)
                sdk = row['requests'][0]; self.assertTrue(sdk['tail_equals_name']); self.assertEqual(sdk['tail_len'], len(name))
                self.assert_request(stub.sent[0], sdk); self.assertEqual(stub.sent[0][32:], name)
        self.assertEqual(LOC['by_name']['connections_per_call'], 1.0)
        self.assertEqual(LOC['by_name']['null_name']['err'], 17)
        for bad in (None, 'text', b'a\0b', b'x' * (rest.LOC_DISPLAY_NAME_MAX + 1)):
            with self.assertRaises(rest.PlaybackRestRefused) as caught:
                rest.loc_display_by_name(NoIO(), bad, _allow_control=True)
            self.assertEqual(caught.exception.sdk_error, 17)

    def test_by_time_tail_and_local_checks_like_the_sdk(self):
        compared = refused = 0
        sdk = LOC['by_time']['replies']['ack']['requests'][0]
        stub = ReadStub([(1, 1, 0, b'')])
        self.assertIs(rest.loc_display_by_time(stub, 2, LOC_START, LOC_STOP, _allow_control=True), True)
        self.assertEqual(stub.sent[0][32:].hex(), sdk['tail_hex']); self.assert_request(stub.sent[0], sdk)
        cases = {
            'channel 0': (0, (2026, 11, 27, 10, 0, 0), (2026, 11, 27, 11, 0, 0)),
            'channel 0x10000': (0x10000, (2026, 11, 27, 10, 0, 0), (2026, 11, 27, 11, 0, 0)),
            'start equals stop': (1, (2026, 11, 27, 11, 0, 0), (2026, 11, 27, 11, 0, 0)),
            'year 1999': (1, (1999, 1, 1, 0, 0, 0), (1999, 1, 1, 1, 0, 0)),
            'year 2100': (1, (2100, 1, 1, 0, 0, 0), (2100, 1, 1, 1, 0, 0)),
            'year 9999': (1, (9999, 1, 1, 0, 0, 0), (9999, 1, 1, 1, 0, 0)),
            'february 29 2024': (1, (2024, 2, 29, 10, 0, 0), (2024, 2, 29, 11, 0, 0)),
            'february 29 2000': (1, (2000, 2, 29, 10, 0, 0), (2000, 2, 29, 11, 0, 0)),
            'order: start one second earlier': (1, (2026, 11, 27, 10, 59, 59), (2026, 11, 27, 11, 0, 0)),
            'order: previous day later hour': (1, (2026, 11, 26, 23, 0, 0), (2026, 11, 27, 0, 0, 0)),
            'order: spans a year boundary': (1, (2026, 12, 31, 23, 0, 0), (2027, 1, 1, 1, 0, 0)),
            'start after stop': (1, (2026, 11, 27, 12, 0, 0), (2026, 11, 27, 11, 0, 0)),
            'order: start one second later': (1, (2026, 11, 27, 11, 0, 1), (2026, 11, 27, 11, 0, 0))}
        for label, (channel, start, stop) in cases.items():
            row = LOC['by_time']['validity'][label]
            with self.subTest(case=label):
                if row['ret']:
                    stub = ReadStub([(1, 1, 0, b'')]); rest.loc_display_by_time(stub, channel, loc_times(start), loc_times(stop), _allow_control=True)
                    self.assertEqual(stub.sent[0][32:].hex(), row['requests'][0]['tail_hex']); compared += 1
                else:
                    self.assertEqual(row['err'], 17)
                    with self.assertRaises(rest.PlaybackRestRefused) as caught:
                        rest.loc_display_by_time(NoIO(), channel, loc_times(start), loc_times(stop), _allow_control=True)
                    self.assertEqual(caught.exception.sdk_error, 17); refused += 1
        self.assertGreaterEqual(compared, 10); self.assertEqual(refused, 2)
        # Dates the SDK refused (17) cannot be built as datetime values at all.
        for label in ('february 29 2026', 'february 29 2100', 'april 31', 'day 31', 'day 32', 'day 0', 'month 0', 'month 13',
                      'hour 25', 'minute 60', 'second 60', 'null start', 'null stop'):
            self.assertEqual(LOC['by_time']['validity'][label]['err'], 17, label)
        for bad in (('2026-11-27', LOC_STOP), (LOC_START, None), (LOC_START.replace(microsecond=5), LOC_STOP)):
            with self.assertRaises(rest.PlaybackRestRefused):
                rest.loc_display_by_time(NoIO(), 1, *bad, _allow_control=True)

    def test_control_codes_like_the_sdk(self):
        scan = LOC['NET_DVR_PlayControlLocDisplay']['code_scan']
        for code, (ret, err, sent) in scan.items():
            code = int(code)
            with self.subTest(code=code):
                if ret:
                    stub = ReadStub([(1, 1, 0, b'')]); self.assertIs(rest.loc_display_control(stub, code, _allow_control=True), True)
                    self.assertEqual([[struct.unpack_from('!I', p, 12)[0], p[32:].hex()] for p in stub.sent], sent)
                else:
                    self.assertEqual(err, 17)
                    with self.assertRaises(rest.PlaybackRestRefused) as caught:
                        rest.loc_display_control(NoIO(), code, _allow_control=True)
                    self.assertEqual(caught.exception.sdk_error, 17)
        self.assertEqual(sorted(int(c) for c, row in scan.items() if row[0]), sorted(rest.LOC_DISPLAY_CONTROL))
        stub = ReadStub([(1, 1, 0, b'')]); rest.stop_loc_display(stub, _allow_control=True)
        self.assert_request(stub.sent[0], LOC['stop']['replies']['ack']['requests'][0])

    def test_replies_like_the_sdk(self):
        calls = {'by_name': lambda s: rest.loc_display_by_name(s, b'ch01', _allow_control=True),
                 'by_time': lambda s: rest.loc_display_by_time(s, 2, LOC_START, LOC_STOP, _allow_control=True),
                 'control': lambda s: rest.loc_display_control(s, 5, _allow_control=True),
                 'stop': lambda s: rest.stop_loc_display(s, _allow_control=True)}
        for key, call in calls.items():
            for label, sdk in LOC[key]['replies'].items():
                with self.subTest(call=key, reply=label):
                    stub = ReadStub([reply_for(label)])
                    if sdk['ret']:
                        self.assertIs(call(stub), True)
                    else:
                        with self.assertRaises(rest.PlaybackRestRefused) as caught:
                            call(stub)
                        self.assertEqual(caught.exception.sdk_error, sdk['err'])
                    self.assertEqual(len(stub.sent), 1)  # never retried
                    self.assert_request(stub.sent[0], sdk['requests'][0])
        with self.assertRaises(native_playback.UnmeasuredReply):
            rest.stop_loc_display(ReadStub([(1, 23, 0, b'')]), _allow_control=True)

    def test_opt_in_is_checked_before_anything(self):
        for call in (lambda: rest.loc_display_by_name(NoIO(), object()), lambda: rest.loc_display_by_time(NoIO(), None, None, None),
                     lambda: rest.loc_display_control(NoIO(), object()), lambda: rest.stop_loc_display(NoIO()),
                     lambda: rest.loc_display_control(NoIO(), 5, _allow_control=1)):
            with self.assertRaises(native_playback.WriteBlocked):
                call()


class NoIO:
    def command(self, *_args):
        raise AssertionError('no request may be built')

    def wire(self):
        raise AssertionError('no connection may be opened')


class CaptureToolRules(unittest.TestCase):
    """(b) and (c): loopback-only parsers, exit code on login failure, atomic fixtures."""
    def test_parsers_offer_no_relay_login(self):
        for module in (picture_capture, rest_capture):
            with self.subTest(tool=module.__name__), mock.patch('sys.stderr'):
                with self.assertRaises(SystemExit):
                    module.build_parser().parse_args(['capture', '--sdk-dir', 'x', '--relay-go-ahead'])
                with self.assertRaises(SystemExit):
                    module.build_parser().parse_args(['capture', '--sdk-dir', 'x', '--relay-ini', 'a.ini', '--relay-camera', 'c'])
            args = module.build_parser().parse_args(['capture', '--sdk-dir', 'x', '--sdk-log-dir', 'y'])
            self.assertEqual(args.sdk_log_dir, 'y')

    def test_login_failure_exits_nonzero_and_keeps_the_fixture(self):
        with tempfile.TemporaryDirectory() as folder:
            target = Path(folder) / 'fixture.json'; target.write_text('{"old": true}', encoding='utf-8')
            args = rest_capture.build_parser().parse_args(['capture', '--sdk-dir', 'x', '--out', str(target)])
            with mock.patch.object(rest_capture, '_child', return_value={'login_unavailable': 'synthetic refusal'}), mock.patch('builtins.print'):
                self.assertEqual(rest_capture.capture(args), 2)
            with mock.patch.object(rest_capture, '_child', return_value={'error': 'sdk_crashed'}), mock.patch('builtins.print'):
                self.assertEqual(rest_capture.capture(args), 1)
            self.assertEqual(target.read_text(encoding='utf-8'), '{"old": true}')
            args = type('Args', (), {'only': 'NET_DVR_GetVCAVersion', 'out': str(target), 'workers': 1, 'sdk_dir': 'x'})()
            with mock.patch.object(devfam_capture, '_child', return_value={'login_unavailable': 'synthetic refusal'}), mock.patch('builtins.print'):
                target.write_text(json.dumps({'functions': {}, 'DLL_sha256': None}), encoding='utf-8')
                before = target.read_text(encoding='utf-8')
                self.assertEqual(devfam_capture.capture(args), 2)
            self.assertEqual(target.read_text(encoding='utf-8'), before)

    def test_playback_tools_exit_nonzero_on_login_failure_and_keep_the_fixture(self):
        import playback_config_sdk_capture as playback_config
        import playback_ext_sdk_capture as playback_ext
        import playback_sdk_capture as playback

        @contextmanager
        def refused(*_args, **_kwargs):
            raise playback.oracle.LoginUnavailable('synthetic refusal')
            yield  # pragma: no cover
        with tempfile.TemporaryDirectory() as folder:
            target = Path(folder) / 'fixture.json'
            for module in (playback, playback_ext):
                target.write_text('{"old": true}', encoding='utf-8')
                args = type('Args', (), {'out': str(target), 'sdk_dir': 'x'})()
                with self.subTest(tool=module.__name__), mock.patch.object(module.oracle, 'bench', refused), mock.patch('builtins.print'):
                    self.assertEqual(module.capture(args), 2)
                self.assertEqual(target.read_text(encoding='utf-8'), '{"old": true}')
            args = type('Args', (), {'out': str(target), 'sdk_dir': 'x', 'only': None})()
            with mock.patch.object(playback_config, '_child', return_value={'login_unavailable': 'synthetic refusal'}), mock.patch('builtins.print'):
                self.assertEqual(playback_config.capture(args), 2)
            self.assertEqual(target.read_text(encoding='utf-8'), '{"old": true}')
            for module in (playback, playback_ext, playback_config):
                module.cio.write_text_atomic(target, '{"new": 1}\n')
                self.assertEqual(json.loads(target.read_text(encoding='utf-8')), {'new': 1})
                self.assertEqual(sorted(p.name for p in Path(folder).iterdir()), ['fixture.json'])

    def test_atomic_writers_leave_no_partial_file(self):
        with tempfile.TemporaryDirectory() as folder:
            target = Path(folder) / 'f.json'
            rest_capture.write_fixture(target, {'a': 1}); picture_capture.write_fixture(target, {'b': 2})
            devfam_capture.write_text_atomic(target, '{"c": 3}\n')
            self.assertEqual(json.loads(target.read_text(encoding='utf-8')), {'c': 3})
            self.assertEqual(sorted(p.name for p in Path(folder).iterdir()), ['f.json'])
            self.assertNotIn(b'\r\n', target.read_bytes())


if __name__ == '__main__':
    unittest.main()
