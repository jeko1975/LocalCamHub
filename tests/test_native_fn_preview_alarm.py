# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Remaining preview, client-render, alarm, serial and playback functions.

Contract part: compares the native serializers/decoders with
test_fn_preview_alarm_sdk_fixtures.json (tools/fn_preview_alarm_sdk_capture.py, original SDK
on loopback fakes, synthetic data). Loopback part: native behaviour on fake peers. Never a
real camera, never the DLL; UDP goes to 127.0.0.1 only.
"""
from datetime import datetime
from io import BytesIO
import json
from pathlib import Path
import socket
import struct
import threading
import time
import unittest
from PIL import Image
from localcamhub_app.cameras.hikvision import camera_native as native
from localcamhub_app.cameras.hikvision import camera_native_alarm as alarm
from localcamhub_app.cameras.hikvision import camera_native_alarm_listen as listen
from localcamhub_app.cameras.hikvision import camera_native_playback_rest as rest
from localcamhub_app.cameras.hikvision import camera_native_preview as preview
from localcamhub_app.cameras.hikvision import camera_native_preview_ext as ext
from localcamhub_app.cameras.hikvision import camera_native_render_client as render
from localcamhub_app.cameras.hikvision.camera_native_auth import auth_word
import native_control_test_support as support
from runtime_test_support import RUNTIME_SOURCES, runtime_source

FIXTURE = Path(__file__).resolve().parent / 'fixtures' / 'test_fn_preview_alarm_sdk_fixtures.json'
ACK = struct.pack('!4I', 16, 1, 1, 0)


def device():
    session = native.Session({'host': '192.0.2.55', 'username': 'synthetic', 'password': 'synthetic-only'})
    session.session_id = b'\1\2\3\4'; session.seed = 12345678; session.key = b'0123456789abcdef'
    session.local_ip = bytes((1, 0, 0, 127))
    session.login_info = bytes(252)  # second login reply: every arming login gate clear
    return session


def view(packet):
    return {'command': int.from_bytes(packet[12:16], 'big'), 'size': len(packet), 'tail_hex': packet[32:].hex()}


def wait(predicate, seconds=3):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if predicate():
            return True
        time.sleep(.01)
    return predicate()


@unittest.skipUnless(FIXTURE.is_file(), 'SDK fixture not captured (run tools/fn_preview_alarm_sdk_capture.py).')
class Contract(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.data = json.loads(FIXTURE.read_text(encoding='utf-8'))

    # -- preview transports
    def test_udp_reply_and_stream(self):
        udp = self.data['preview_udp']
        self.assertEqual({int(k): v['handle_ok'] for k, v in udp['reply_body_sizes'].items()}, {0: False, 4: False, 16: False, 48: False, 52: True, 56: False, 64: False})
        self.assertEqual({k: v['sdk_error'] for k, v in udp['reply_body_sizes'].items() if k in ('16', '56')}, {'16': ext.SDK_ERROR_RECV, '56': ext.SDK_ERROR_BUFFER})
        accepted = [int(k) for k, v in udp['port_offset'].items() if v['handle_ok']]
        self.assertEqual(accepted, [ext.UDP_PORT_OFFSET])
        self.assertEqual(udp['port_offset'][str(ext.UDP_PORT_OFFSET)]['punch_hex'], [ext.PUNCH.hex()])
        for stream in udp['streams']:
            with self.subTest(link=stream['link_mode'], proto=stream['proto_type']):
                info = preview.PreviewInfo(1, 0)
                open_request = [r for r in stream['requests'] if r['command'] != preview.HEARTBEAT]
                self.assertEqual([{k: r[k] for k in ('command', 'size', 'tail_hex')} for r in open_request], [view(ext.open_udp_packet(device(), info, stream['link_mode']))])
                self.assertEqual(stream['callbacks'], [[preview.NET_DVR_STREAMDATA, d] for d in stream['sent_datagrams_hex']])
                beats = [r['t'] for r in stream['requests'] if r['command'] == preview.HEARTBEAT]
                self.assertGreaterEqual(len(beats), 2)
                self.assertTrue(all(abs(b - a - preview.HEARTBEAT_SECONDS) < .6 for a, b in zip(beats, beats[1:])))
                self.assertTrue(stream['punch_from_client_ephemeral_port'])
                body = bytearray(52); body[50:52] = b'\x12\x34'
                self.assertEqual(ext.udp_reply_port((68, 1, 1, 0), bytes(body)), 0x1234)

    def test_multicast(self):
        cases = {c['name']: c for c in self.data['preview_multicast']}
        self.assertEqual([r['command'] for r in cases['ack']['requests']], [ext.OPEN_MULTICAST, ext.NETWORK_GET])
        self.assertEqual(cases['ack']['requests'][0]['tail_hex'], preview.open_tail(preview.PreviewInfo(1, 0)).hex())
        self.assertTrue(cases['port_46']['bound_47003']); self.assertFalse(cases['port_50']['bound_47004'])
        self.assertEqual(cases['group_zero']['sdk_error'], ext.SDK_ERROR_MULTICAST_ADDRESS)
        self.assertEqual(cases['ack']['loopback_unicast_delivered'][0][0], preview.NET_DVR_STREAMDATA)
        raw = bytearray(492); raw[0:4] = struct.pack('!I', 492); raw[340:344] = bytes((9, 8, 7, 239))
        self.assertEqual(ext.multicast_group(bytes(raw)), '239.7.8.9')
        with self.assertRaises(preview.PreviewRefused) as error:
            ext.multicast_group(bytes(raw[:340]) + bytes(4) + bytes(raw[344:]))
        self.assertEqual(error.exception.sdk_error, ext.SDK_ERROR_MULTICAST_ADDRESS)

    def test_rtsp_requests(self):
        rtsp = self.data['preview_rtsp']
        for size, case in rtsp['port_query'].items():
            self.assertEqual([r['tail_hex'] for r in case['requests'] if r['command'] == ext.RTSP_PORT_QUERY], [ext.RTSP_PORT_QUERY_TAIL.hex()])
        ok = {int(k) for k, v in rtsp['port_query'].items() if v['rtsp_requests']}
        self.assertEqual(ok, {8, 60})
        first = rtsp['port_query']['8']['rtsp_requests']
        url = first[0].split(' ')[1]; port = int(url.split(':')[2].split('/')[0])
        self.assertEqual(url, ext.rtsp_url('127.0.0.1', port))
        self.assertEqual(first[0] + '\r\n\r\n', ext.rtsp_describe(url, 0).decode())
        self.assertEqual(first[1] + '\r\n\r\n', ext.rtsp_describe(url, 1, ('synthetic', 'synthetic-only')).decode())
        session = rtsp['sessions']['server_port']; requests = [e[1] for e in session['rtsp'] if e[0] == 'request']
        self.assertTrue(session['handle_ok'])
        url = requests[0].split(' ')[1]; port = int(url.split(':')[2].split('/')[0])
        plan = ext.rtsp_session_plan(url.replace(str(port), 'PORT'), '12345678;timeout=60', client_ports=_client_ports(requests[1]))
        self.assertEqual([r.replace(str(port), 'PORT') + '\r\n\r\n' for r in requests], [p.decode() for p in plan])
        self.assertEqual(session['data_connection'][1], ['recv', ext.rtsp_data_greeting('12345678').hex()])
        self.assertEqual(session['callback_count'], 0)
        self.assertEqual(rtsp['link5']['sdk_error'], 17)

    def test_real_play_special(self):
        cases = {c['name']: c for c in self.data['preview_special']}
        for name in ('rtsp_url', 'url_with_credentials', 'link4'):
            case = cases[name]
            self.assertEqual([r['tail_hex'] for r in case['requests']], [ext.RTSP_PORT_QUERY_TAIL.hex()])
            self.assertTrue(case['rtsp_requests'][0].startswith('DESCRIBE ' + _port_masked(case['url']) + ' RTSP/1.0'))

    def test_handle_calls(self):
        handle = self.data['preview_handle']
        pause = handle['pause_restart']
        self.assertEqual(pause['pause'], [1, 0]); self.assertEqual(pause['restart'], [1, 0])
        self.assertGreater(pause['callbacks_during_pause'], 5)  # data keeps flowing while paused
        self.assertEqual(handle['pause_restart_requests'], []); self.assertEqual(handle['pause_invalid_handle'], [0, 12, 0, 12])
        self.assertEqual(handle['npq'], [0, 0, 0, 0]); self.assertEqual(handle['npq_requests'], [])
        self.assertEqual(handle['secret_key'], [[t, -1, 12] for t in (0, 1, 2)])
        self.assertEqual(handle['standard_callback'][:4], [0, 12, 0, 12])
        self.assertEqual(handle['save_real_data_media_header']['result'], [0, 0])
        self.assertEqual(handle['save_real_data_media_header']['file_bytes'], 0)
        self.assertEqual(handle['save_real_data_media_header_callback_types'], [preview.NET_DVR_STREAMDATA])

    def test_device_calls(self):
        calls = self.data['preview_device_calls']
        for name, command in (('NET_DVR_Preview', ext.PREVIEW_COMMAND), ('NET_DVR_PreviewOne', ext.PREVIEW_ONE_COMMAND),
                              ('NET_DVR_ClosePreview', ext.CLOSE_PREVIEW_COMMAND)):
            for case in calls[name]['cases']:
                self.assertEqual(case['requests'], [view(device().command(command, ext.value_tail(case['args'][0])))])
            self.assertEqual(calls[name]['replies'], {'s0': [0, 9], 's2': [0, 2], 's13': calls[name]['replies']['s13'], 's23': [0, 49], 'body': [0, 43], 'close': [0, 9]})
        self.assertEqual(calls['NET_DVR_PreviewRequest']['zero_buffer'], [0, 17]); self.assertEqual(calls['NET_DVR_PreviewRequest']['requests'], [])
        spring = calls['NET_DVR_SpringJPEGPicture']
        for case in spring['cases']:
            packet = device().command(ext.SPRING_JPEG_COMMAND, ext.spring_jpeg_tail(case['channel'], case['pic_size'], case['pic_quality']))
            self.assertEqual(case['requests'], [view(packet)]); self.assertEqual((case['ok'], case['returned']), (1, 0))
        self.assertEqual(spring['replies']['jpeg'][:2], [0, 43]); self.assertEqual(spring['replies']['sized'][:2], [0, 43])

    # -- alarm
    def test_listen_frame_form(self):
        data = self.data['alarm_listen']
        self.assertEqual(data['size_word_after_4_more_bytes'], {'be_108': 'reset', 'le_8': 'reset', 'le_12': 'alive', 'le_300': 'alive'})
        self.assertEqual({k: v[0] for k, v in data['read_exactly_size'].items()}, {'12': 'reset', '32': 'reset', '100': 'reset'})
        self.assertEqual({k: v[1] for k, v in data['read_exactly_size'].items()}, {'12': 12, '32': 32, '100': 100})
        self.assertEqual({int(k, 16): v['commands'] for k, v in data['selector'].items()},
                         {k: [hex(c)] for k, c in listen.SELECTOR_COMMANDS.items()})
        marked = bytes.fromhex(data['marked_header_hex']); sdk = bytes.fromhex(data['marked_alarmer_hex'])
        frame = listen.listen_frame(3, marked, bytes(24))
        mine = listen.parse_listen_frame(frame, '127.0.0.1')[0].abi()
        self.assertEqual(mine[:364], sdk[:364]); self.assertEqual(mine[366:], sdk[366:])

    def test_listen_records(self):
        for case in self.data['alarm_listen']['records']:
            with self.subTest(selector=case['selector']):
                frame = listen.listen_frame(case['selector'], bytes(124), bytes.fromhex(case['payload_hex']))
                _, messages = listen.parse_listen_frame(frame, '127.0.0.1')
                self.assertEqual([(m.command, m.buffer.hex()) for m in messages], [(e['command'], e['buffer_hex']) for e in case['events']])

    def test_listen_comm_alarm_bits(self):
        zero = listen.decode_comm_alarm(bytes(24))[0]
        for bit, changes in self.data['alarm_listen']['comm_alarm_bits'].items():
            record = bytearray(24); record[int(bit) >> 3] |= 1 << (int(bit) & 7)
            buffer = listen.decode_comm_alarm(bytes(record))[0]
            self.assertEqual([[j, buffer[j]] for j in range(len(buffer)) if buffer[j] != zero[j]], changes, bit)

    def test_alarm_functions(self):
        data = self.data['alarm_functions']; payload = bytes.fromhex(data['push_payload_hex'])
        expected = alarm.decode_alarm(104, payload).buffer.hex()
        legacy = data['legacy']
        self.assertEqual(legacy['NET_DVR_SetDVRMessCallBack']['events'], [{'command': 0x4000, 'ip': '127.0.0.1', 'length': 268, 'buffer_hex': expected}])
        self.assertTrue(legacy['NET_DVR_SetDVRMessCallBack_EX']['events'][0]['user_id_is_login_handle'])
        self.assertTrue(legacy['NET_DVR_SetDVRMessCallBack_NEW']['events'][0]['port_is_device_port'])
        self.assertEqual(legacy['NET_DVR_SetDVRMessageCallBack']['events'][0]['user'], 0x1234)
        self.assertEqual(data['global_slot'], {'v31_then_mess': ['mess'], 'mess_then_v31': ['v31'], 'with_v50_slot': ['v50']})
        self.assertEqual({int(k): v for k, v in data['v51_index'].items()}, {-1: [0, 17], 0: [1, 0], 3: [1, 0], 15: [1, 0], 16: [0, 17]})
        self.assertEqual(len(data['v51_fanout']), 3)
        setup = data['NET_DVR_AlarmSetupRequest']
        self.assertEqual(setup['null'][:2], [0, 17]); self.assertEqual(setup['null'][2], [])
        self.assertTrue(all(p[1:3] == [1, 0] and p[3] == [listen.SETUP_REQUEST_TAIL.hex()] for p in setup['perturbed']))
        self.assertEqual(setup['replies'], {'ack': [1, 0, 'closed_by_sdk'], 'body8': [0, 43, None], 's0': [0, 9, None], 's2': [0, 2, None], 'close': [0, 10, None]})
        self.assertEqual(data['NET_DVR_SetAlarmSetupResponseCallBack']['set'], [1, 0])
        joined = data['NET_DVR_AlarmJoinedRecord']
        for case in joined['cases']:
            args = [int(a, 16) for a in case['args']]
            self.assertEqual(case['requests'], [view(device().command(listen.JOINED_RECORD_COMMAND, listen.joined_record_tail(*args)))])
        replies = joined['replies']
        self.assertEqual({k: replies[k] for k in ('s0', 's2', 's13', 'body', 'close')}, {'s0': [0, 9], 's2': [0, 2], 's13': [0, 23], 'body': [0, 43], 'close': [0, 10]})

    def test_rearm_intervals(self):
        runs = {r['scenario']: r for r in self.data.get('alarm_rearm', [])}
        if not runs:
            self.skipTest('re-arming runs not captured (--with-rearm)')
        gaps = lambda r: [round(b - a) for a, b in zip(r['arms_at_s'], r['arms_at_s'][1:])]  # noqa: E731
        self.assertTrue(all(g == listen.REARM_IDLE_SECONDS for g in gaps(runs['ack'])), gaps(runs['ack']))
        self.assertEqual(gaps(runs['refused'])[0], listen.REARM_IDLE_SECONDS)
        self.assertTrue(all(g == listen.REARM_RETRY_REFUSED for g in gaps(runs['refused'])[1:]))
        self.assertTrue(all(g == listen.REARM_RETRY_CLOSED for g in gaps(runs['closed'])[1:]))
        self.assertEqual(len(runs['heartbeat']['arms_at_s']), 1)
        kinds = [k for _, k in runs['ack']['exceptions']]
        self.assertEqual(kinds[:2], [listen.EXCEPTION_ALARM_RECONNECT, listen.EXCEPTION_ALARM_RECONNECT_SUCCESS])
        self.assertEqual({k for _, k in runs['refused']['exceptions']}, {listen.EXCEPTION_ALARM_RECONNECT})

    # -- serial and playback
    def test_serial_receive(self):
        serial = self.data['serial_receive']
        self.assertEqual(serial['type_scan_delivered'], [20])
        for session in serial['sessions']:
            lengths = [e['length'] for e in session['events']]
            # the little-endian frame announced ~218 MB (read as big endian): the SDK kept waiting, so the last frame never arrived
            self.assertEqual(lengths, [0, 1, 1024, 4000, 70000])
            if session['shape'] == 'v40':
                self.assertEqual({e['channel'] for e in session['events']}, {session['serial_type']})
            else:
                self.assertEqual({e['user'] for e in session['events']}, {0x55})

    def test_playback_rest(self):
        data = self.data['playback']
        for case in data['NET_DVR_PlayBackByTime_NEW']['cases']:
            tail = rest.by_time_new_tail(case['channel'], datetime(*case['start']), datetime(*case['end']), case['arg5'], case['arg6'])
            self.assertEqual(case['requests'], [view(device().command(rest.PLAYBACK_BY_TIME_NEW, tail))])
        self.assertEqual(data['NET_DVR_PlayBackByTime_NEW']['replies'], {'s0': [False, 9], 's2': [False, 2], 'close': [False, 9]})
        close = data['NET_DVR_ClosePlayBack']
        for case in close['cases']:
            self.assertEqual(case['requests'], [view(device().command(rest.CLOSE_PLAYBACK, rest.close_playback_tail(case['value'])))])
        self.assertEqual({k: close['replies'][k] for k in ('s0', 's2', 's23', 'body', 'close')}, {'s0': [0, 9], 's2': [0, 2], 's23': [0, 49], 'body': [0, 43], 'close': [0, 9]})
        self.assertEqual(close['bad_user'], [0, 47])
        tokens = set()
        for case in data['NET_DVR_InsertRecordLabel']:
            first, second = case['requests']
            token = bytes.fromhex(first['tail_hex'])[:16]; tokens.add(token)
            self.assertTrue(rest.is_label_token(token))
            mine = rest.insert_label_tails(token, datetime(*case['time']), case['name'].encode(), quick_add=case['quick_add'])
            self.assertEqual([first['tail_hex'], second['tail_hex']], [mine[0].hex(), mine[1].hex()])
            self.assertEqual([first['command'], second['command']], [rest.LABEL_INSERT, rest.LABEL_INSERT_COMMIT])
        self.assertEqual(len(tokens), 3)
        self.assertTrue(rest.is_label_token(rest.label_token()))


def _client_ports(setup):
    part = setup.split('client_port=')[1].split(';')[0]
    return tuple(int(x) for x in part.split('-'))


def _port_masked(url):
    from urllib.parse import urlsplit
    port = urlsplit(url).port
    return url.replace(':%d/' % port, ':PORT/')


# --------------------------------------------------------------------------- loopback behaviour
class UdpCamera(support.FakeCamera):
    """FakeCamera answering the UDP OPEN with the measured 52-byte body; pushes datagrams to the punch source."""
    def __init__(self, datagrams=(), **options):
        super().__init__(**options); self.datagrams = list(datagrams); self.udp = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.udp.bind(('127.0.0.1', 0)); self.udp.settimeout(2); self.beats = []; self.punch = None

    def __exit__(self, *args):
        self.udp.close(); super().__exit__(*args)

    def _serve(self, sock):
        sock.settimeout(10)
        try:
            while True:
                packet = self._packet(sock)
                if packet is None:
                    return
                family, auth, command, body = packet
                if command == 0x10000:
                    sock.sendall(self._login(body)); continue
                if command == preview.HEARTBEAT:
                    self.beats.append(time.monotonic()); continue
                if command == ext.OPEN_UDP:
                    reply = bytearray(52); reply[50:52] = struct.pack('!H', self.udp.getsockname()[1])
                    sock.sendall(struct.pack('!4I', 68, 1, 1, 0) + bytes(reply))
                    data, source = self.udp.recvfrom(16); self.punch = data
                    for item in self.datagrams:
                        self.udp.sendto(item, source)
                    continue
                reply = self._command(family, auth, command, body)
                if reply is None:
                    return
                sock.sendall(reply)
        except OSError:
            return


class LoopbackUdp:
    """UDP socket bound to loopback whose sendto is redirected to loopback (never the synthetic host)."""
    def __init__(self, bind_address, port):
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM); self.sock.bind(('127.0.0.1', port)); self.sock.settimeout(.2)
        self.port = None

    def sendto(self, data, address):
        return self.sock.sendto(data, ('127.0.0.1', LoopbackUdp.target))

    def __getattr__(self, name):
        return getattr(self.sock, name)


class UdpPreview(unittest.TestCase):
    def test_udp_open_punch_and_verbatim_datagrams(self):
        got = []
        with UdpCamera(datagrams=[b'IMKH' + bytes(36), b'\0\0\1\xba' + bytes(10)]) as camera:
            LoopbackUdp.target = camera.udp.getsockname()[1]
            session = native.Session(support.ROW, deadline=time.monotonic() + 60).login()
            try:
                handle = ext.real_play_udp(session, 1, callback=lambda h, kind, data, user: got.append((kind, data)), _udp_factory=LoopbackUdp)
                self.assertTrue(wait(lambda: len(got) == 2)); self.assertEqual(camera.punch, ext.PUNCH)
                self.assertEqual(got, [(preview.NET_DVR_STREAMDATA, b'IMKH' + bytes(36)), (preview.NET_DVR_STREAMDATA, b'\0\0\1\xba' + bytes(10))])
                self.assertTrue(ext.real_play_pause(handle)); self.assertTrue(ext.real_play_restart(handle))
                self.assertFalse(ext.get_npq_stat(handle))
                with self.assertRaises(ext.HandleError) as error:
                    ext.set_real_play_secret_key(handle, 1, b'k')
                self.assertEqual(error.exception.sdk_error, 12)
                self.assertEqual(handle.stop(), 'stopped')
            finally:
                session.close()

    def test_udp_reply_outcomes(self):
        with self.assertRaises(preview.PreviewRefused) as error:
            ext.udp_reply_port((32, 1, 1, 0), bytes(16))
        self.assertEqual(error.exception.sdk_error, 9)
        with self.assertRaises(preview.PreviewRefused) as error:
            ext.udp_reply_port((72, 1, 1, 0), bytes(56))
        self.assertEqual(error.exception.sdk_error, 43)
        with self.assertRaises(preview.PreviewRefused):
            ext.udp_reply_port((68, 1, 1, 0), bytes(52))
        with self.assertRaises(ext.HandleError):
            ext.real_play_pause(object())
        with self.assertRaises(preview.PreviewNotSent):
            ext.real_play_rtsp()
        with self.assertRaises(preview.PreviewBlocked):
            ext.preview_local(device(), 1)


class Listen(unittest.TestCase):
    def test_push_listener_delivers_and_resets(self):
        callbacks = listen.LegacyCallbacks(); got = []
        callbacks.set_mess(lambda command, ip, buffer, length: got.append((command, ip, length)))
        registry = listen.PushListenRegistry()
        handle = registry.start('127.0.0.1', 0, callbacks, allowed_sources=['127.0.0.1'])
        port = registry.listeners[handle].port
        header = listen.listen_header(serial=b'SYNTHETIC-SERIAL', device_ip='192.0.2.9', link_port=8000)
        record = struct.pack('<6I', 3, 1 << 2, 0, 0, 1 << 1, 0)
        conn = socket.create_connection(('127.0.0.1', port), timeout=3); conn.sendall(listen.listen_frame(3, header, record * 2))
        conn.settimeout(2)
        try:
            closed = conn.recv(10) == b''
        except OSError:
            closed = True
        conn.close()
        self.assertTrue(closed); self.assertTrue(wait(lambda: len(got) == 2))
        self.assertEqual(got[0], (alarm.COMM_ALARM, '192.0.2.9', 216))
        registry.stop(handle)

    def test_frame_errors(self):
        with self.assertRaises(alarm.AlarmFrameError):
            listen.parse_listen_frame(struct.pack('<II', 12, 3 << 16) + bytes(4), '127.0.0.1')
        with self.assertRaises(alarm.AlarmFrameError) as error:
            listen.parse_listen_frame(listen.listen_frame(0x1e, bytes(124), bytes(88)), '127.0.0.1')
        self.assertEqual(error.exception.kind, 'unsupported')
        with self.assertRaises(alarm.AlarmFrameError) as error:
            listen.parse_listen_frame(listen.listen_frame(0x77, bytes(124), bytes(88)), '127.0.0.1')
        self.assertEqual(error.exception.kind, 'unknown_type')

    def test_legacy_shapes_and_v51(self):
        callbacks = listen.LegacyCallbacks(); seen = []
        alarmer = alarm.Alarmer(user_id=4, device_ip='192.0.2.1', link_port=8001)
        message = alarm.decode_alarm(104, bytes(100))
        callbacks.set_mess_new(lambda *a: seen.append(('new',) + a[:2] + a[3:]))
        callbacks.dispatch(message, alarmer)
        callbacks.set_message(lambda *a: seen.append(('message',) + a[:2] + a[3:]), 0x1234); callbacks.dispatch(message, alarmer)
        callbacks.set_mess_ex(lambda *a: seen.append(('ex',) + a[:2] + a[3:])); callbacks.dispatch(message, alarmer)
        callbacks.set_v51(2, lambda *a: seen.append(('v51',))); callbacks.dispatch(message, alarmer)
        self.assertEqual(seen, [('new', 0x4000, '192.0.2.1', 268, 8001), ('message', 0x4000, '192.0.2.1', 268, 0x1234), ('ex', 0x4000, 4, 268), ('v51',)])
        with self.assertRaises(alarm.AlarmError):
            callbacks.set_v51(16, print)


class FakeArm:
    """connect() factory: scripted replies per arming connection, never a network address."""
    def __init__(self, script):
        self.script = list(script); self.requests = []; self.conns = []

    def __call__(self, host, timeout):
        mine, theirs = socket.socketpair(); action = self.script.pop(0) if self.script else 'ack'
        def serve():
            try:
                head = mine.recv(16); size = struct.unpack('!I', head[:4])[0]; rest_ = mine.recv(size - 16) if size > 16 else b''
                self.requests.append(head + rest_)
                if action == 'ack':
                    mine.sendall(ACK); time.sleep(.3)
                elif action == 'refuse':
                    mine.sendall(struct.pack('!4I', 16, 1, 0, 0))
                mine.close()
            except OSError:
                pass
        threading.Thread(target=serve, daemon=True).start()
        return theirs


class SetupAndRearm(unittest.TestCase):
    def test_setup_request_and_joined_record(self):
        fake = FakeArm(['ack'])
        self.assertTrue(listen.alarm_setup_request(device(), b'param', _allow_arming=True, _connect=fake))
        self.assertEqual(fake.requests[0][32:], bytes(32))
        with self.assertRaises(alarm.AlarmError):
            listen.alarm_setup_request(device(), b'param')
        with self.assertRaises(alarm.AlarmError) as error:
            listen.alarm_setup_request(device(), None, _allow_arming=True, _connect=fake)
        self.assertEqual(error.exception.sdk_error, 17)
        fake = FakeArm(['refuse'])
        with self.assertRaises(alarm.AlarmError) as error:
            listen.alarm_joined_record(device(), 1, 2, 3, 4, _allow_control=True, _connect=fake)
        self.assertEqual(error.exception.sdk_error, 9)
        self.assertEqual(fake.requests[0][32:], struct.pack('!4I', 1, 2, 3, 4))
        self.assertTrue(listen.SetupResponseCallbacks().set(print))

    def test_rearm_after_drop_with_retries(self):
        fake = FakeArm(['ack', 'refuse', 'ack']); kinds = []; sleeps = []
        channel = listen.ReArmingAlarmChannel(device(), alarm.MessageCallbacks(), exception_callback=kinds.append, _allow_arming=True,
                                              _connect=fake, _sleep=sleeps.append, idle_seconds=1)
        channel.open()
        self.assertTrue(wait(lambda: channel.rearms == 1, 6))
        channel.close()
        self.assertEqual(kinds[:3], [0x8006, 0x8006, 0x8016]); self.assertEqual(sleeps[:1], [5])
        with self.assertRaises(alarm.AlarmError):
            listen.ReArmingAlarmChannel(device(), alarm.MessageCallbacks())


class RenderClient(unittest.TestCase):
    def test_sound_modes_volume_and_mix(self):
        mixer = render.SoundMixer()
        pes = lambda payload: b'\0\0\1\xc0' + struct.pack('!H', 3 + len(payload)) + b'\x80\x00\x00' + payload  # noqa: E731
        psm = b'\0\0\1\xbc' + struct.pack('!H', 14) + b'\x80\x01' + struct.pack('!H', 0) + struct.pack('!H', 4) + b'\x90\xc0\x00\x00' + bytes(4)
        pack = b'\0\0\1\xba' + bytes((0x44, 0, 4, 0, 4, 1, 0, 0, 3, 0xF8))
        a, b = object(), object()
        mixer.feed(a, pack + psm + pes(b'\xd5' * 8)); mixer.feed(b, pack + psm + pes(b'\x55' * 8))
        self.assertTrue(mixer.open_sound(a)); self.assertEqual(mixer.audible(), [a])
        out = mixer.mix(); self.assertEqual(len(out), 16)
        with self.assertRaises(render.RenderError):
            mixer.open_sound_share(b)
        mixer.set_audio_mode(render.AUDIO_MODE_SHARE); mixer.open_sound_share(a); mixer.open_sound_share(b)
        mixer.volume(a, 0); mixer.feed(a, pes(b'\xd5' * 8)); mixer.feed(b, pes(b'\xd5' * 8))
        self.assertEqual(mixer.mix(), render.g711.decode_pcm16(b'\xd5' * 8, 'alaw'))
        with self.assertRaises(render.RenderError):
            mixer.volume(a, 0x10000)

    def test_effects_draw_decode_settings_and_clock(self):
        effects = render.VideoEffects(); self.assertEqual(effects.get(1), (6, 6, 6, 6))
        effects.set(1, 7, 6, 6, 6); self.assertTrue(effects.ffmpeg_filter(1).startswith('eq=brightness=0.10'))
        with self.assertRaises(render.RenderError):
            effects.set(1, 0, 6, 6, 6)
        out = BytesIO(); Image.new('RGB', (8, 8), (0, 0, 0)).save(out, format='JPEG')
        drawn = render.draw_frame(out.getvalue(), lambda h, d, u: d.rectangle((0, 0, 7, 7), fill=(255, 255, 255)))
        with Image.open(BytesIO(drawn)) as image:
            self.assertGreater(image.convert('L').getpixel((4, 4)), 200)
        settings = render.DecodeSettings(); settings.throw_b_frame(2); self.assertEqual(settings.ffmpeg_arguments(), ['-skip_frame', 'bidir'])
        clock = render.OsdClock(datetime(2026, 5, 4, 10, 0, 0), 90000)
        self.assertEqual(clock.time_of(90000 * 3), datetime(2026, 5, 4, 10, 0, 2))
        seen = []
        on_data = render.es_adapter(lambda h, packet, u: seen.append(packet.stream_id))
        on_data(1, b'IMKH' + bytes(36)); on_data(2, b'\0\0\1\xba' + bytes((0x44, 0, 4, 0, 4, 1, 0, 0, 3, 0xF8)) + b'\0\0\1\xe0\0\x03\x80\x00\x00')
        on_data(2, b'\0\0\1\xba' + bytes((0x44, 0, 4, 0, 4, 1, 0, 0, 3, 0xF8)))
        self.assertEqual(seen, [0xe0])


class PlaybackRest(unittest.TestCase):
    def test_tails_and_gates(self):
        tail = rest.by_time_new_tail(1, datetime(2026, 5, 4, 10, 0, 0), datetime(2026, 5, 4, 10, 5, 0), 0x11223344, 0x55667788)
        self.assertEqual(len(tail), 60); self.assertEqual(tail[-8:], bytes.fromhex('1122334455667788'))
        with self.assertRaises(rest.wire.WriteBlocked):
            rest.close_play_back(device(), 1)
        with self.assertRaises(rest.wire.PlaybackError):
            rest.insert_label_tails(bytes(16), datetime(2026, 5, 4), b'x')


class Isolation(unittest.TestCase):
    def test_new_modules_do_not_load_the_sdk_and_no_route_imports_them(self):
        names = ('camera_native_preview_ext', 'camera_native_render_client', 'camera_native_alarm_listen', 'camera_native_playback_rest')
        for name in names:
            source = runtime_source(name).read_text(encoding='utf-8')
            self.assertNotIn('ctypes', source); self.assertNotIn('sd_recordings_sdk', source); self.assertNotIn('HCNetSDK.dll', source)
        for path in RUNTIME_SOURCES:
            if path.name.startswith(('test_', 'camera_native_')):
                continue
            text = path.read_text(encoding='utf-8', errors='replace')
            for name in names:
                self.assertNotIn(name, text, path.name)


if __name__ == '__main__':
    unittest.main()
