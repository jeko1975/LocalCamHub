# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Device-family replies against the SDK capture (sections 'picture_file', 'picture_model',
'db_progress', 'vcalib_upgrade', 'link_addr', 'position_rule', 'position_rule_get', 'smart_picture',
'snap_picture', 'detect_image', 'sms_list',
'face_pictures', 'dial_param_set', 'picture_v50', 'addr_info', 'background_pic', 'face_match_alarm', 'verify_calibration', 'naked_data', 'register_server').

test_rest_functions_sdk_fixtures.json was recorded by tools/rest_functions_sdk_capture.py
from HCNetSDK V6.1.9.4 on a loopback fake device with synthetic data. These tests never
load the DLL: they replay the device side of every scenario on socket pairs and compare
what the native code sends, writes and reports with what the SDK did.
"""
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import socket
import struct
import sys
import tempfile
import threading
import time
import unittest

from localcamhub_app.cameras.hikvision import camera_native_devfam as devfam
from localcamhub_app.cameras.hikvision import camera_native_devfam_face as face
from localcamhub_app.cameras.hikvision import camera_native_devfam_misc as misc
from localcamhub_app.cameras.hikvision import camera_native_devfam_vca as vca
from test_native_t1 import FAMILY, LoopWire

ROOT = Path(__file__).resolve().parents[1]
FIXTURE_DIR = Path(__file__).resolve().parent / 'fixtures'
sys.path.insert(0, str(ROOT / 'tools'))
import rest_functions_sdk_capture as capture  # noqa: E402

SECTIONS = json.loads((FIXTURE_DIR / 'test_rest_functions_sdk_fixtures.json').read_text(encoding='utf-8'))['sections']
ACK = struct.pack('!4I', 16, 1, 1, 0)


def read_packet(peer):
    head = b''
    while len(head) < 4:
        chunk = peer.recv(4 - len(head))
        if not chunk:
            return None
        head += chunk
    size = struct.unpack('!I', head)[0]; data = head
    while len(data) < size:
        chunk = peer.recv(size - len(data))
        if not chunk:
            return None
        data += chunk
    return data


class ScriptDevice:
    """Each ``wire()`` is a socket pair whose far end runs the next handler(peer, packet)."""
    def __init__(self, *handlers):
        self.handlers = list(handlers); self.sent = []; self.peers = []; self.threads = []

    def command(self, number, tail=b''):
        return struct.pack('!4I', 32 + len(tail), FAMILY, 0, number) + bytes(16) + tail

    @contextmanager
    def wire(self, idle=8):
        mine, peer = socket.socketpair(); self.peers.append(peer)
        handler = self.handlers.pop(0)
        transport = LoopWire(mine); original = transport.send

        def send(packet):
            self.sent.append(packet); original(packet)
        transport.send = send

        def serve():
            peer.settimeout(10)
            try:
                packet = read_packet(peer)
                if packet is not None:
                    handler(peer, packet)
            except OSError:
                pass
        thread = threading.Thread(target=serve, daemon=True); thread.start(); self.threads.append(thread)
        try:
            yield transport
        finally:
            transport.close()

    def join(self):
        for thread in self.threads:
            thread.join(10)


def fields(packet):
    return {'command': struct.unpack_from('!I', packet, 12)[0], 'family': struct.unpack_from('!I', packet, 4)[0],
            'bytes30_32': packet[30:32].hex(), 'tail_hex': packet[32:].hex(), 'size': len(packet)}


def same_request(test, packet, sdk):
    mine = fields(packet)
    test.assertEqual({k: mine[k] for k in ('command', 'family', 'bytes30_32', 'tail_hex', 'size')},
                     {k: sdk[k] for k in ('command', 'family', 'bytes30_32', 'tail_hex', 'size')})


class PictureFile(unittest.TestCase):
    """NET_DVR_GetPicture: the picture written to a local file."""
    SECTION = SECTIONS['picture_file']

    def test_files_match_the_sdk(self):
        replies = dict(capture.PICTURE_FILE_REPLIES)
        folder = tempfile.mkdtemp(prefix='native-getpicture-')
        try:
            for key, row in self.SECTION['cases'].items():
                label, prior = key.split('/')
                with self.subTest(case=key):
                    reply = replies[label]
                    path = os.path.join(folder, 'picture.jpg')
                    if prior == 'longer':
                        with open(path, 'wb') as handle:
                            handle.write(b'\xab' * 5000)

                    def handler(peer, packet, reply=reply):
                        if reply == 'close':
                            peer.close()
                        else:
                            peer.sendall(reply)
                    device = ScriptDevice(handler)
                    if row['result']['ret'] == 1:
                        result = misc.get_picture_to_file(device, b'ch01_pic_0001.jpg', path)
                        self.assertEqual(result['written'], row['file']['size'])
                    else:
                        with self.assertRaises(devfam.DevfamError) as caught:
                            misc.get_picture_to_file(device, b'ch01_pic_0001.jpg', path)
                        self.assertEqual(caught.exception.sdk_error, row['result']['err'])
                    device.join()
                    same_request(self, device.sent[0], row['requests'][0])
                    if row['file'] is None:
                        self.assertFalse(os.path.exists(path))
                    else:
                        data = open(path, 'rb').read()
                        self.assertEqual((len(data), hashlib.sha256(data).hexdigest()), (row['file']['size'], row['file']['sha256']))
                    if os.path.exists(path):
                        os.remove(path)
            missing = os.path.join(folder, 'no_such_dir', 'x.jpg')
            device = ScriptDevice(lambda peer, packet: peer.sendall(replies['picture_1024']))
            with self.assertRaises(devfam.DevfamError) as caught:
                misc.get_picture_to_file(device, b'ch01_pic_0001.jpg', missing)
            self.assertEqual(caught.exception.sdk_error, self.SECTION['missing_folder']['result']['err'])
            self.assertEqual(len(device.sent), self.SECTION['missing_folder']['requests'])  # sent, then the file fails
        finally:
            os.rmdir(folder)

    def test_refusals_before_sending(self):
        self.assertEqual(self.SECTION['null_local_name'], {'requests': 0, 'result': {'err': 17, 'ret': 0}})
        device = ScriptDevice()
        with self.assertRaises(devfam.DevfamError) as caught:
            misc.get_picture_to_file(device, b'ch01_pic_0001.jpg', '')
        self.assertEqual((caught.exception.sdk_error, device.sent), (17, []))
        # The SDK sent an empty name and wrote the reply; the native side keeps the measured
        # 1..200-byte names of GetPicture_V30 and refuses an empty one before sending.
        self.assertEqual(self.SECTION['empty_device_name']['result']['ret'], 1)
        with self.assertRaises(ValueError):
            misc.get_picture_to_file(device, b'', 'x.jpg')


class PictureModel(unittest.TestCase):
    SECTION = SECTIONS['picture_model']

    def test_request_matches_the_sdk(self):
        structure = struct.pack('<2I', 0x01020304, 0x05060708) + bytes(1016)
        device = ScriptDevice()
        packet = vca.picture_model_packet(device, structure)
        for label, row in self.SECTION['cases'].items():
            with self.subTest(case=label):
                same_request(self, packet, row['requests'][0])

    def test_replies_match_the_sdk(self):
        for label, row in self.SECTION['cases'].items():
            first, second, total = row['body_args']
            with self.subTest(case=label):
                if first is None:
                    status = 13 if label == 'status13' else 0
                    device = ScriptDevice(lambda peer, packet, status=status: peer.sendall(struct.pack('!4I', 16, 1, status, 0)))
                    with self.assertRaises(devfam.DevfamError) as caught:
                        vca.picture_model(device, bytes(8))
                    self.assertEqual(caught.exception.sdk_error, row['result']['err'])
                    self.assertEqual(row['output_0_32_hex'], 'aa' * 32)  # the SDK leaves the output untouched
                    continue
                body = capture.model_body(first, second, total)
                self.assertEqual(len(body), row['body_len'])
                sdk_lengths = struct.unpack('<2I', bytes.fromhex(row['output_0_32_hex'])[:8])
                self.assertEqual(bytes.fromhex(row['output_0_32_hex'])[8:], b'\xaa' * 24)
                if len(body) < 28 + first + second and first + second:
                    # The SDK zero-fills the missing bytes from its own buffer: refused here.
                    with self.assertRaises(devfam.DevfamError):
                        vca.picture_model_reply(body)
                    self.assertEqual(row['result']['ret'], 1)
                    continue
                got = vca.picture_model_reply(body)
                self.assertEqual(got['lengths'], sdk_lengths)
                self.assertEqual([len(got['first']), len(got['second'])], row['buffers_len'])
                for mine, sdk in zip((got['first'], got['second']), row['buffers_hex']):
                    if sdk is not None:
                        self.assertEqual(mine.hex(), sdk)

    def test_whole_exchange(self):
        body = capture.model_body(16, 8)
        device = ScriptDevice(lambda peer, packet: peer.sendall(struct.pack('!4I', 16 + len(body), 1, 1, 0) + body))
        got = vca.picture_model(device, bytes(8))
        self.assertEqual(got['lengths'], (16, 8))
        self.assertEqual(got['first'].hex(), self.SECTION['cases']['lengths_16_8']['buffers_hex'][0])


class DbProgress(unittest.TestCase):
    SECTION = SECTIONS['db_progress']

    def open(self, opener, holder):
        def handler(peer, packet):
            holder['peer'] = peer; peer.sendall(ACK); holder['ready'].set(); holder['done'].wait(15)
        device = ScriptDevice(handler)
        values = {'database': 7} if opener == 'NET_DVR_InquireSnapDBRecord' else {}
        size = 1024 if opener in ('NET_DVR_InquireFaceDBRecord', 'NET_DVR_InquireSnapDBRecord') else 2048
        return device, face.DbSearch(device, opener, bytes(size), **values)

    def test_progress_follows_the_sdk(self):
        for opener, rows in self.SECTION.items():
            for label, row in rows.items():
                with self.subTest(opener=opener, case=label):
                    holder = {'ready': threading.Event(), 'done': threading.Event()}
                    device, search = self.open(opener, holder)
                    holder['ready'].wait(5)
                    same_request(self, device.sent[0], row['requests'][0])
                    pushes = iter(capture.DB_PUSHES[label])
                    for entry in row['log']:
                        if 'stop' in entry:
                            self.assertEqual(entry['stop']['ret'], 1); self.assertIs(search.stop(), True)
                            continue
                        if 'stop_again' in entry:
                            self.assertEqual(entry['stop_again'], {'err': 12, 'ret': 0})
                            with self.assertRaises(face.DbSearchClosed) as caught:
                                search.stop()
                            self.assertEqual(caught.exception.sdk_error, 12)
                            continue
                        if entry['after'] not in ('open', 'stop'):
                            push = capture.db_push(next(pushes))
                            if push == 'close':
                                holder['peer'].close()
                            else:
                                holder['peer'].sendall(push)
                            time.sleep(.15)
                        if entry['with_pointer']['ret'] == 1:
                            self.assertEqual(search.progress(), struct.unpack('<I', bytes.fromhex(entry['word_hex']))[0])
                        else:
                            with self.assertRaises(face.DbSearchClosed):
                                search.progress()
                    if 'stop_final' in row:
                        self.assertEqual((row['stop_final']['ret'], row['stop_final_again']), (1, {'err': 12, 'ret': 0}))
                        self.assertIs(search.stop(), True)
                        with self.assertRaises(face.DbSearchClosed):
                            search.stop()
                    elif not search._stopped:
                        search.stop()
                    holder['done'].set(); device.join()

    def test_state_function(self):
        self.assertEqual(face.search_progress_state([]), 0)
        self.assertEqual(face.search_progress_state([], closed=True), 400)
        self.assertEqual(face.search_progress_state([(2, struct.pack('!I', 7)), (1, b'')], closed=True), 100)
        self.assertEqual(face.search_progress_state([(2, b'')]), 0)

    def test_refused_open(self):
        device = ScriptDevice(lambda peer, packet: peer.sendall(struct.pack('!4I', 16, 1, 13, 0)))
        with self.assertRaises(devfam.DevfamError) as caught:
            face.DbSearch(device, 'NET_DVR_SearchFaceDB', bytes(2048))
        self.assertEqual(caught.exception.outcome, 'acknowledged')
        with self.assertRaises(ValueError):
            face.DbSearch(ScriptDevice(), 'NET_DVR_FindDataBase', bytes(1024))


class VcalibUpgradeBench(unittest.TestCase):
    SECTION = SECTIONS['vcalib_upgrade']
    STATUS = {'ack': ACK, 's13': struct.pack('!4I', 16, 1, 13, 0), 's0': struct.pack('!4I', 16, 1, 0, 0), 's2': struct.pack('!4I', 16, 1, 2, 0)}

    def test_upgrade_follows_the_sdk(self):
        for label, (prepare, start, block, channel) in capture.VCALIB_CASES.items():
            row = self.SECTION['cases'][label]
            with self.subTest(case=label):
                go = threading.Event(); got = {'stream': b''}

                def on_prepare(peer, packet, prepare=prepare):
                    if prepare == 'close':
                        peer.close()
                    else:
                        peer.sendall(self.STATUS[prepare])

                def on_start(peer, packet, start=start, block=block, got=got, go=go):
                    if start == 'close':
                        peer.close(); return
                    peer.sendall(self.STATUS[start])
                    if start != 'ack':
                        return
                    while len(got['stream']) < len(capture.VCALIB_FILE) + 4:
                        chunk = peer.recv(65536)
                        if not chunk:
                            return
                        got['stream'] += chunk
                    go.wait(10)
                    if block == 'close':
                        peer.close(); return
                    if block is not None:
                        peer.sendall(capture.db_push(block))
                    time.sleep(1)
                device = ScriptDevice(on_prepare, on_start)
                if row['open']['ret'] < 0:
                    with self.assertRaises(devfam.DevfamError) as caught:
                        vca.VcalibUpgrade(device, channel, capture.VCALIB_FILE, _allow_destructive=True)
                    self.assertEqual(caught.exception.sdk_error, row['open']['err'])
                    device.join()
                else:
                    job = vca.VcalibUpgrade(device, channel, capture.VCALIB_FILE, _allow_destructive=True)
                    time.sleep(.2)
                    self.assertEqual([job.state(), job.progress()], [r['ret'] for r in row['before_block']])
                    go.set(); time.sleep(.4)
                    self.assertEqual([job.state(), job.progress()], [r['ret'] for r in row['after_block']])
                    self.assertIs(job.close(), True)
                    with self.assertRaises(vca.VcalibClosed) as caught:
                        job.state()
                    self.assertEqual(caught.exception.sdk_error, row['state_after_close']['err'])
                    self.assertEqual(got['stream'] == struct.pack('!I', len(capture.VCALIB_FILE) + 4) + capture.VCALIB_FILE,
                                     row['stream_equals_size_and_file'])
                    device.join()
                self.assertEqual(len(row['requests']), 2)
                for packet, sdk in zip(device.sent, row['requests']):
                    same_request(self, packet, sdk)
                stream = device.sent[2:]  # after the two requests: BE32 (size + 4) + the file, once
                self.assertEqual(stream, [struct.pack('!I', len(capture.VCALIB_FILE) + 4) + capture.VCALIB_FILE] if row['stream_len'] else [])

    def test_refusals_before_sending(self):
        with self.assertRaises(devfam.OptInRequired):
            vca.VcalibUpgrade(object(), 'x', None)
        device = ScriptDevice()
        with self.assertRaises(devfam.DevfamError) as caught:
            vca.VcalibUpgrade(device, 1, None, _allow_destructive=True)
        self.assertEqual((caught.exception.sdk_error, self.SECTION['missing_file']['result']['err'], self.SECTION['missing_file']['requests']), (35, 35, 0))
        with self.assertRaises(devfam.DevfamError) as caught:
            vca.VcalibUpgrade(device, 1, b'', _allow_destructive=True)
        self.assertEqual((caught.exception.sdk_error, self.SECTION['empty_file']), (39, {'requests': [], 'result': {'err': 39, 'ret': -1}}))
        self.assertEqual(device.sent, [])


class LinkAddr(unittest.TestCase):
    """NET_DVR_GetLinkAddr: the local IPv4 address of a preview / playback link."""
    SECTION = SECTIONS['link_addr']

    def test_local_address_matches_the_sdk(self):
        from localcamhub_app.cameras.hikvision import camera_native_preview_ext as ext
        # The SDK fixture tells the local address (127.0.0.1) from the remote one only because
        # the fake device listened on 127.0.0.2; ports cannot show it, since GetLinkAddr writes
        # the address alone. Without a second loopback address the comparison is skipped.
        listener = socket.socket()
        try:
            listener.bind(('127.0.0.2', 0))
        except OSError:
            listener.close(); self.skipTest('127.0.0.2 not available on this system')
        listener.listen(1)
        client = socket.create_connection(listener.getsockname()); server, _ = listener.accept()
        try:
            for label, expected_kind in (('preview_second', 1), ('preview_first', 1), ('playback', 2)):
                for kind, row in self.SECTION[label].items():
                    with self.subTest(handle=label, kind=kind):
                        sdk = bytes.fromhex(row['output_hex'])
                        if row['result']['ret'] == 1:
                            mine = ext.link_address(client, int(kind), expected_kind)
                            self.assertEqual(mine, sdk[:len(mine)]); self.assertEqual(sdk[len(mine):], b'\xee' * (len(sdk) - len(mine)))
                        else:
                            with self.assertRaises(ext.HandleError) as caught:
                                ext.link_address(client, int(kind), expected_kind)
                            self.assertEqual(caught.exception.sdk_error, row['result']['err'])
            self.assertEqual(self.SECTION['after_stop']['1']['result'], {'err': 12, 'ret': 0})
            client.close()
            with self.assertRaises(ext.HandleError) as caught:
                ext.link_address(client, 1, 1)
            self.assertEqual(caught.exception.sdk_error, 12)
        finally:
            server.close(); listener.close(); client.close()


class PositionRule(unittest.TestCase):
    """SetPositionRule serializer against the SDK capture (section 'position_rule')."""
    SECTION = SECTIONS['position_rule']['NET_DVR_SetPositionRule']

    def test_wire_matches_the_sdk(self):
        inputs = capture.position_rule_inputs()
        self.assertEqual(sorted(self.SECTION), sorted(inputs))
        for label, row in self.SECTION.items():
            channel, position, data = inputs[label]
            with self.subTest(case=label):
                self.assertEqual((row['result'], row['command'], row['family']), ({'err': 0, 'ret': 1}, vca.POSITION_RULE_WIRE, devfam.FAMILY))
                bytes30, tail = vca.position_rule_wire(channel, position, data)
                self.assertEqual((bytes30 + tail).hex(), row['wire_hex'])

    def test_milli_rule(self):
        # Ties, negatives and the 6.5536 edge (the DetectImage bench values).
        for value, word in ((0.0025, 3), (0.0045, 4), (0.0235, 23), (12.3456, 12345), (1.2345, 1235), (-0.0004, 1),
                            (-0.0014, 0xFFFF), (6.5535, 6554), (6.5537, 6553), (66.51393884019294, 978), (65.536, 0),
                            (float('nan'), 0), (1e10, 0), (-1.0, 64536)):
            self.assertEqual(vca._milli(value), word, value)

    def test_zero_structure_is_exact(self):
        bytes30, tail = vca.position_rule_wire(1, 0, bytes(4096))
        self.assertEqual((bytes30 + tail).hex(), self.SECTION['zero']['wire_hex'])

    def test_exchange_and_guards(self):
        with self.assertRaises(devfam.OptInRequired):
            vca.set_position_rule(object(), 'x', None, None)
        device = ScriptDevice(lambda peer, packet: peer.sendall(ACK))
        self.assertEqual(vca.set_position_rule(device, 1, 0, bytes(4096), _allow_write=True)['acknowledged'], True)
        device.join()
        self.assertEqual((device.sent[0][30:]).hex(), self.SECTION['zero']['wire_hex'])
        device = ScriptDevice(lambda peer, packet: peer.sendall(struct.pack('!4I', 16, 1, 13, 0)))
        with self.assertRaises(devfam.DevfamError) as caught:
            vca.set_position_rule(device, 1, 0, bytes(4096), _allow_write=True)
        self.assertEqual(caught.exception.sdk_error, 23)
        with self.assertRaises(ValueError):
            vca.position_rule_wire(1, 0, bytes(4097))

class GetPositionRule(unittest.TestCase):
    """GetPositionRule decoder against the SDK capture (section 'position_rule_get')."""
    SECTION = SECTIONS['position_rule_get']['NET_DVR_GetPositionRule']

    def test_structure_matches_the_sdk(self):
        bodies = capture.position_rule_bodies(SECTIONS['position_rule']['NET_DVR_SetPositionRule'])
        untouched = {k for a, b in vca.POSITION_RULE_UNTOUCHED for k in range(a, b)}
        self.assertEqual(sorted(self.SECTION), sorted(bodies))
        for label, row in self.SECTION.items():
            with self.subTest(case=label):
                self.assertEqual(row['result'], {'err': 0, 'ret': 1})
                sdk = bytes.fromhex(row['output_hex'])[:vca.POSITION_RULE_READ]
                self.assertEqual({k for a, b in row['untouched_runs'] for k in range(a, b) if k < vca.POSITION_RULE_READ}, untouched)
                self.assertEqual(vca.position_rule_view(bodies[label]).hex(), sdk.hex())

    def test_exchange(self):
        bodies = capture.position_rule_bodies(SECTIONS['position_rule']['NET_DVR_SetPositionRule'])
        body = bodies['set_random3']
        device = ScriptDevice(lambda peer, packet: peer.sendall(struct.pack('!4I', 16 + len(body), 1, 1, 0) + body))
        got = vca.get_position_rule(device, 1, 0)
        device.join()
        self.assertEqual(device.sent[0][32:].hex(), '0000000100000000')  # the devfam-captured request tail
        self.assertEqual(got.hex(), bytes.fromhex(self.SECTION['set_random3']['output_hex'])[:vca.POSITION_RULE_READ].hex())
        for reply, code in ((ACK, 6), (struct.pack('!4I', 16, 1, 13, 0), 23), (struct.pack('!4I', 16, 1, 0, 0), 9),
                            (struct.pack('!4I', 17 + len(body), 1, 1, 0) + body + b'x', 43)):
            device = ScriptDevice(lambda peer, packet, reply=reply: peer.sendall(reply))
            with self.assertRaises(devfam.DevfamError) as caught:
                vca.get_position_rule(device, 1, 0)
            self.assertEqual(caught.exception.sdk_error, code)

class PositionRuleV41(unittest.TestCase):
    """SetPositionRule_V41 / GetPositionRule_V41: the same wire, the V41 structure layout."""
    SET = SECTIONS['position_rule']['NET_DVR_SetPositionRule_V41']
    GET = SECTIONS['position_rule_get']['NET_DVR_GetPositionRule_V41']

    def test_set_wire_matches_the_sdk(self):
        inputs = capture.position_rule_inputs('v41')
        self.assertEqual(sorted(self.SET), sorted(inputs))
        for label, row in self.SET.items():
            channel, position, data = inputs[label]
            with self.subTest(case=label):
                bytes30, tail = vca.position_rule_wire(channel, position, data, 'v41')
                self.assertEqual((bytes30 + tail).hex(), row['wire_hex'])
        self.assertEqual((lambda w: (w[0] + w[1]).hex())(vca.position_rule_wire(1, 0, bytes(5172), 'v41')), self.SET['zero']['wire_hex'])

    def test_get_structure_matches_the_sdk(self):
        bodies = capture.position_rule_bodies(SECTIONS['position_rule']['NET_DVR_SetPositionRule'])
        for label, row in self.GET.items():
            with self.subTest(case=label):
                self.assertEqual(row['result'], {'err': 0, 'ret': 1})
                self.assertEqual(row['untouched_runs'], [[5172, 5200]])  # every byte of the 5172 is written
                self.assertEqual(vca.position_rule_view(bodies[label], 'v41').hex(), bytes.fromhex(row['output_hex'])[:5172].hex())
        body = bodies['set_random5']
        device = ScriptDevice(lambda peer, packet: peer.sendall(struct.pack('!4I', 16 + len(body), 1, 1, 0) + body))
        self.assertEqual(vca.get_position_rule(device, 1, 0, 'v41').hex(), bytes.fromhex(self.GET['set_random5']['output_hex'])[:5172].hex())

class SmartPicture(unittest.TestCase):
    """FindNextSmartPicture results against the SDK capture (section 'smart_picture')."""
    SECTION = SECTIONS['smart_picture']

    def test_results_match_the_sdk(self):
        cases = capture.smart_picture_cases()
        self.assertEqual(sorted(self.SECTION), sorted(cases))
        for label, row in self.SECTION.items():
            with self.subTest(case=label):
                records, final = vca.smart_picture_records([(27, payload) for payload in cases[label]])
                sdk = [r for r in row['results'] if r['state'] == 1000]
                self.assertEqual([r['state'] for r in row['results']], [1000] * len(records) + [final])
                self.assertEqual([vca.smart_picture_view(x).hex() for x in records], [r['output_hex'] for r in sdk])
                self.assertFalse(any(r['written_past_368'] for r in row['results']))
        kinds = {(x[76] << 8) | x[77] for label in ('union0', 'union1', 'union2', 'union3', 'union4')
                 for x in vca.smart_picture_records([(27, p) for p in cases[label]])[0]}
        self.assertEqual(kinds, set(range(25)))  # every union value measured

    def test_search_exchange(self):
        cases = capture.smart_picture_cases()

        def handler(peer, packet):
            peer.sendall(ACK); peer.sendall(struct.pack('!2I', 8, 25))
            for payload in cases['union1'] + cases['two_blocks']:
                peer.sendall(struct.pack('!2I', 8 + len(payload), 27) + payload)
            peer.sendall(struct.pack('!2I', 8, 26))
        device = ScriptDevice(handler)
        structure = bytearray([1]) * 1024; struct.pack_into('<H', structure, 148, 0)
        got = vca.smart_search_picture(device, bytes(structure))
        device.join()
        expected = [r['output_hex'] for label in ('union1', 'two_blocks') for r in self.SECTION[label]['results'] if r['state'] == 1000]
        self.assertEqual([x.hex() for x in got['entries']], expected); self.assertEqual(got['final_state'], 1003)
        self.assertEqual(struct.unpack_from('!I', device.sent[0], 12)[0], 0x1110ce)
        with self.assertRaises(ValueError):
            vca.smart_picture_view(bytes(184))

class SnapPicture(unittest.TestCase):
    """FindNextSnapPic results against the SDK capture (section 'snap_picture')."""
    SECTION = SECTIONS['snap_picture']

    def test_results_match_the_sdk(self):
        cases = capture.snap_picture_cases()
        self.assertEqual(sorted(self.SECTION), sorted(cases))
        for label, row in self.SECTION.items():
            with self.subTest(case=label):
                self.assertGreaterEqual(row['open']['ret'], 0)
                records, final = face.snap_picture_records([(27, payload) for payload in cases[label][1]])
                sdk = [r for r in row['results'] if r['state'] == 1000]
                self.assertEqual([r['state'] for r in row['results']], [1000] * len(records) + [final])
                # The SDK capture prefilled the caller structure with 0xEE.
                self.assertEqual([face.snap_picture_view(x, bytes([0xEE]) * 6196).hex() for x in records], [r['output_hex'] for r in sdk])
                self.assertFalse(any(r['written_past_6196'] for r in row['results']))
        lengths = [struct.unpack_from('!I', x, 4)[0] for x in face.snap_picture_records([(27, p) for p in capture.snap_picture_cases()['lengths'][1]])[0]]
        self.assertEqual(lengths, [0, 1, 100, 6143, 6144, 6145, 0x10000, 0xFFFFFFFF])

    def test_search_exchange(self):
        cases = capture.snap_picture_cases()
        for name, labels, command in (('NET_DVR_FindSnapPicture', ('random3', 'two_blocks'), 0x11500a),
                                      ('NET_DVR_AdvanceFindSnapPicture', ('advance',), 0x11500b)):
            with self.subTest(name=name):
                def handler(peer, packet):
                    peer.sendall(ACK); peer.sendall(struct.pack('!2I', 8, 25))
                    for label in labels:
                        for payload in cases[label][1]:
                            peer.sendall(struct.pack('!2I', 8 + len(payload), 27) + payload)
                    peer.sendall(struct.pack('!2I', 8, 26))
                device = ScriptDevice(handler)
                got = face.snap_picture_search(device, name, bytes(1024))
                device.join()
                records = [x for label in labels for x in face.snap_picture_records([(27, p) for p in cases[label][1]])[0]]
                self.assertEqual(got['entries'], [face.snap_picture_view(x) for x in records]); self.assertEqual(got['final_state'], 1003)
                self.assertEqual(struct.unpack_from('!I', device.sent[0], 12)[0], command)
        with self.assertRaises(ValueError):
            face.snap_picture_view(bytes(3100))
        with self.assertRaises(ValueError):
            face.snap_picture_search(ScriptDevice(lambda peer, packet: None), 'NET_DVR_FindBlockList')

    def test_refused_open_fails_closed(self):
        device = ScriptDevice(lambda peer, packet: peer.sendall(struct.pack('!4I', 16, 1, 13, 0)))
        with self.assertRaises(devfam.DevfamError) as caught:
            face.snap_picture_search(device, 'NET_DVR_FindSnapPicture', bytes(1024))
        device.join()
        self.assertEqual(caught.exception.outcome, 'acknowledged')

class DetectImage(unittest.TestCase):
    """DetectImage / DetectImage_V50 request and reply against the SDK capture (section 'detect_image')."""
    SECTION = SECTIONS['detect_image']
    NAMES = ('NET_DVR_DetectImage', 'NET_DVR_DetectImage_V50')

    @staticmethod
    def caller(name):
        size, stride, pointer, _fields = face.DETECT_RESULT_LAYOUTS[name]
        data = bytearray([0xEE]) * size
        for k in range(30):  # the capture blanks the run's picture pointers
            data[32 + stride * k + pointer:32 + stride * k + pointer + 8] = bytes(8)
        return bytes(data)

    def test_requests_match_the_sdk(self):
        cases = capture.detect_image_request_cases()
        for name in self.NAMES:
            rows = self.SECTION[name]['requests']
            self.assertEqual(sorted(rows), sorted(cases))
            for label, row in rows.items():
                data, image = cases[label]
                with self.subTest(name=name, case=label):
                    if row['result'] == {'err': 17, 'ret': 0}:  # dwSize other than 216: nothing sent
                        self.assertEqual(row['packets'], 0)
                        with self.assertRaises(ValueError):
                            face.detect_image_wire(data, image)
                        continue
                    self.assertEqual((row['result'], row['packets'], row['command']), ({'err': 0, 'ret': 1}, 1, face.DETECT_IMAGE_WIRE))
                    bytes30, tail = face.detect_image_wire(data, image)
                    self.assertEqual((bytes30 + tail).hex(), row['wire_hex'])
        self.assertEqual({r['result']['err'] for r in self.SECTION['NET_DVR_DetectImage']['requests'].values()}, {0, 17})

    def test_replies_match_the_sdk(self):
        cases = capture.detect_image_reply_cases()
        for name in self.NAMES:
            rows = self.SECTION[name]['replies']
            self.assertEqual(sorted(rows), sorted(cases))
            for label, row in rows.items():
                body = cases[label][16:]
                with self.subTest(name=name, case=label):
                    self.assertFalse(row['written_past_result'])
                    if label == 'short_1111':  # the SDK reads past the body; refused natively
                        self.assertEqual(row['result'], {'err': 0, 'ret': 1})
                        with self.assertRaises(devfam.DevfamError):
                            face.detect_image_result(body, self.caller(name), name)
                        continue
                    if row['result'].get('ret') != 1:
                        continue
                    result, pictures = face.detect_image_result(body, self.caller(name), name)
                    self.assertEqual(result.hex(), row['result_hex'])
                    self.assertEqual([x.hex() for x in pictures], row['pictures_hex'])
                    self.assertTrue(row['slots_past_length_untouched'])

    def test_errors_match_the_sdk(self):
        cases = capture.detect_image_reply_cases()
        data = struct.pack('<I', 216) + bytes(212)
        for name in self.NAMES:
            for label, row in self.SECTION[name]['replies'].items():
                if row['result'].get('ret') != 0:
                    continue
                with self.subTest(name=name, case=label):
                    device = ScriptDevice(lambda peer, packet, reply=cases[label]: peer.sendall(reply))
                    with self.assertRaises(devfam.DevfamError) as caught:
                        face.detect_image(device, data, name=name)
                    device.join()
                    self.assertEqual(caught.exception.sdk_error, row['result']['err'])

    def test_exchange(self):
        cases = capture.detect_image_reply_cases(); requests = capture.detect_image_request_cases()
        data, image = requests['random2']
        for name in self.NAMES:
            with self.subTest(name=name):
                device = ScriptDevice(lambda peer, packet: peer.sendall(cases['pictures']))
                got = face.detect_image(device, data, image, name=name)
                device.join()
                self.assertEqual(device.sent[0][30:].hex(), self.SECTION[name]['requests']['random2']['wire_hex'])
                self.assertEqual(struct.unpack_from('!I', device.sent[0], 12)[0], 0x115003)
                result, pictures = face.detect_image_result(cases['pictures'][16:], name=name)
                self.assertEqual((got['result'], got['pictures']), (result, pictures))
                self.assertEqual([x.hex() for x in pictures], self.SECTION[name]['replies']['pictures']['pictures_hex'])
        for bad in ((data, image[:-1]), (data, image + b'x'), (bytes(215), b'')):
            with self.assertRaises(ValueError):
                face.detect_image_wire(*bad)
        with self.assertRaises(ValueError):
            face.detect_image(ScriptDevice(), data, image, name='NET_DVR_GetFaceMatchPic')

class SmsList(unittest.TestCase):
    """GetSmsListInfo request and reply against the SDK capture (section 'sms_list')."""
    SECTION = SECTIONS['sms_list']

    def test_matches_the_sdk(self):
        cases = capture.sms_list_cases()
        self.assertEqual(sorted(self.SECTION), sorted(list(cases) + ['null_buffer']))
        for label, (start, end, size, reply) in cases.items():
            row = self.SECTION[label]
            with self.subTest(case=label):
                bytes30, tail = misc.sms_list_tail(start, end)
                self.assertEqual((row['packets'], (bytes30 + tail).hex()), (1, row['wire_hex']))
                status, body = struct.unpack_from('!I', reply, 8)[0], reply[16:]
                if status != 1:
                    self.assertEqual(row['result']['err'], misc.SMS_LIST_ERRORS[status])
                    self.assertEqual(row['structure_hex'][:16], 'ee' * 8)
                    continue
                got = misc.sms_list_result(body, size)
                self.assertEqual(row['result'], {'ret': 1 if got['ok'] else 0, 'err': 0})
                structure = bytes.fromhex(row['structure_hex'])
                self.assertEqual(structure[:8], got['structure'])
                self.assertEqual(structure[8:16] + structure[28:40], b'\xee' * 20)  # not written
                if got['ok']:
                    data = b''.join(got['records']).rstrip(b'\xee')  # the capture trims the 0xEE fill
                    self.assertEqual(row['buffer_written'], len(data))
                    if data:
                        self.assertEqual(data.hex(), row['buffer_hex'])
                else:
                    self.assertEqual(row['buffer_written'], 0)
        self.assertEqual((self.SECTION['null_buffer']['result'], self.SECTION['null_buffer']['packets']), ({'ret': 0, 'err': 17}, 0))

    def test_exchange_and_refusals(self):
        cases = capture.sms_list_cases()
        start, end, size, reply = cases['count3_extra']
        device = ScriptDevice(lambda peer, packet: peer.sendall(reply))
        got = misc.get_sms_list(device, start, end, size)
        device.join()
        self.assertEqual(device.sent[0][30:].hex(), self.SECTION['count3_extra']['wire_hex'])
        self.assertEqual(struct.unpack_from('!I', device.sent[0], 12)[0], misc.SMS_LIST_WIRE)
        self.assertEqual(b''.join(got['records']).hex(), self.SECTION['count3_extra']['buffer_hex'])
        for status in (0, 2, 13, 23, 47):
            device = ScriptDevice(lambda peer, packet, status=status: peer.sendall(struct.pack('!4I', 16, 1, status, 0)))
            with self.assertRaises(devfam.DevfamError) as caught:
                misc.get_sms_list(device, bytes(8), bytes(8), 100)
            device.join()
            self.assertEqual(caught.exception.sdk_error, self.SECTION['status%d' % status]['result']['err'])
        with self.assertRaises(devfam.DevfamError):  # fewer records than the count: the SDK reads past them
            misc.sms_list_result(struct.pack('!II', 0, 2) + bytes(8) + bytes(20), 100)
        with self.assertRaises(devfam.DevfamError):
            misc.sms_list_result(bytes(7), 100)
        with self.assertRaises(ValueError):
            misc.sms_list_tail(bytes(7), bytes(8))

class FacePictures(unittest.TestCase):
    """FindMatchPicture / GetFaceMatchPic / GetBlockListPicture against the SDK capture (section 'face_pictures')."""
    SECTION = SECTIONS['face_pictures']

    @staticmethod
    def request(name):
        if name == 'NET_DVR_GetBlockListPicture':
            return face.picture_request(name, channel=1)
        if name == 'NET_DVR_GetFaceMatchPic':
            return face.picture_request(name, condition=struct.pack('<I', 36) + bytes(32))
        return face.picture_request(name, condition=bytes(1024))

    def test_matches_the_sdk(self):
        self.assertEqual(sorted(self.SECTION), sorted(face.PICTURE_RESULT_FORMS))
        for name, rows in self.SECTION.items():
            _size, result_size, _c, _copies, _lengths, pointers, _strict = face.PICTURE_RESULT_FORMS[name]
            caller = bytearray([0xEE]) * result_size
            for at in pointers:  # the capture blanks the run's pointers
                caller[at:at + 8] = bytes(8)
            cases = capture.face_picture_cases(name)
            self.assertEqual(sorted(rows), sorted(cases))
            bytes30, tail = self.request(name)
            for label, row in rows.items():
                with self.subTest(name=name, case=label):
                    self.assertEqual((row['packets'], row['wire_hex'], row['command']), (1, (bytes30 + tail).hex(), face._PICTURE_REQUESTS[name][0]))
                    self.assertFalse(row['written_past_result'])
                    status, body = struct.unpack_from('!I', cases[label], 8)[0], cases[label][16:]
                    if status != 1:
                        self.assertEqual(row['result']['err'], face.PICTURE_ERRORS[status]); continue
                    if row['result'].get('ret') != 1:
                        self.assertEqual(row['result']['err'], 6)
                        with self.assertRaises(devfam.DevfamError) as caught:
                            face.picture_result(name, body, bytes(caller))
                        self.assertEqual(caught.exception.sdk_error, 6); continue
                    result, pictures = face.picture_result(name, body, bytes(caller))
                    self.assertEqual(result.hex(), row['result_hex'])
                    if row['pictures_hex'] is not None:
                        self.assertEqual([x.hex() for x in pictures], row['pictures_hex'])
                        self.assertTrue(row['buffers_past_length_untouched'])
                    else:
                        self.assertFalse(any(pictures))

    def test_exchange_and_refusals(self):
        for name in face.PICTURE_RESULT_FORMS:
            reply = capture.face_picture_cases(name)['pictures']
            with self.subTest(name=name):
                device = ScriptDevice(lambda peer, packet, reply=reply: peer.sendall(reply))
                if name == 'NET_DVR_GetBlockListPicture':
                    got = face.picture_read(device, name, channel=1)
                else:
                    got = face.picture_read(device, name, condition=struct.pack('<I', 36) + bytes(32) if name == 'NET_DVR_GetFaceMatchPic' else bytes(1024))
                device.join()
                self.assertEqual(device.sent[0][30:].hex(), self.SECTION[name]['pictures']['wire_hex'])
                self.assertEqual([x.hex() for x in got['pictures']], self.SECTION[name]['pictures']['pictures_hex'])
                size = face.PICTURE_RESULT_FORMS[name][0]
                with self.assertRaises(devfam.DevfamError):  # pictures shorter than their lengths: the SDK reads past them
                    face.picture_result(name, reply[16:16 + size + 1])
                with self.assertRaises(devfam.DevfamError):
                    face.picture_result(name, reply[16:16 + size - 1])
        with self.assertRaises(devfam.NotMeasured):
            face.picture_request('NET_DVR_GetFaceMatchPic', condition=bytes(36))
        with self.assertRaises(ValueError):
            face.picture_read(ScriptDevice(), 'NET_DVR_DetectImage')

class DialParamSet(unittest.TestCase):
    """SetDialParam against the SDK capture (section 'dial_param_set')."""
    SECTION = SECTIONS['dial_param_set']
    LENIENT = ('lenient_v4_space', 'lenient_v4_suffix', 'bad_v4_range', 'bad_v6', 'bad_v6_double')

    def test_wire_matches_the_sdk(self):
        cases = capture.dial_param_set_cases()
        self.assertEqual(sorted(self.SECTION), sorted(cases))
        for label, (first, _source, _reply) in cases.items():
            row = self.SECTION[label]; structure = bytes.fromhex(row['structure_hex']); request = bytes([first]) + bytes(63)
            with self.subTest(case=label):
                if label.startswith('size_'):
                    self.assertEqual((row['result'], row['packets']), ({'ret': 0, 'err': 17}, 0))
                    with self.assertRaises(ValueError):
                        misc.dial_param_wire(request, structure)
                    continue
                self.assertEqual(row['packets'], 1)
                if label in self.LENIENT:  # the SDK sends zeros (or its lenient parse); refused natively
                    with self.assertRaises(ValueError):
                        misc.dial_param_wire(request, structure)
                    continue
                bytes30, tail = misc.dial_param_wire(request, structure)
                self.assertEqual((bytes30 + tail).hex(), row['wire_hex'])

    def test_replies_and_guards(self):
        cases = capture.dial_param_set_cases()
        structure = bytes.fromhex(self.SECTION['zero']['structure_hex']); request = bytes([1]) + bytes(63)
        with self.assertRaises(devfam.OptInRequired):
            misc.set_dial_param(object(), None, None)
        device = ScriptDevice(lambda peer, packet: peer.sendall(cases['zero'][2]))
        self.assertTrue(misc.set_dial_param(device, request, structure, _allow_write=True)['acknowledged'])
        device.join()
        self.assertEqual(device.sent[0][30:].hex(), self.SECTION['zero']['wire_hex'])
        self.assertEqual(struct.unpack_from('!I', device.sent[0], 12)[0], misc.DIAL_SET_WIRE)
        for label in ('status_0', 'status_2', 'status_13', 'status_23', 'ack_with_body'):
            device = ScriptDevice(lambda peer, packet, reply=cases[label][2]: peer.sendall(reply))
            with self.assertRaises(devfam.DevfamError) as caught:
                misc.set_dial_param(device, request, structure, _allow_write=True)
            device.join()
            self.assertEqual(caught.exception.sdk_error, self.SECTION[label]['result']['err'], label)

class PictureV50(unittest.TestCase):
    """GetPicture_V50 against the SDK capture (section 'picture_v50')."""
    SECTION = SECTIONS['picture_v50']

    def test_matches_the_sdk(self):
        cases = capture.picture_v50_cases()
        self.assertEqual(sorted(self.SECTION), sorted(cases))
        for label, case in cases.items():
            row = self.SECTION[label]
            with self.subTest(case=label):
                if case['name'] is None or case['null_buffer'] or case['size'] == 0 or case['reserved']:
                    self.assertEqual((row['result']['err'], row['packets']), (17, 0))  # refused before sending
                    if case['size'] == 0:
                        with self.assertRaises(ValueError):
                            misc.get_picture_v50(ScriptDevice(), case['name'], 0)
                    continue
                bytes30, tail = misc.picture_v50_tail(case['name'])
                self.assertEqual((row['packets'], (bytes30 + tail).hex()), (1, row['wire_hex']))
                status, body = struct.unpack_from('!I', case['reply'], 8)[0], case['reply'][16:]
                if row['result']['ret'] == 1:
                    got = misc.picture_v50_from_reply(status, body, case['size'])
                    self.assertEqual(hashlib.sha256(got['picture']).hexdigest(), row['picture_sha256'])
                    self.assertEqual(got['length'], row['picture_written'])
                    if case['length_pointer']:
                        self.assertEqual(row['length_hex'], struct.pack('<I', got['length']).hex() + 'ee' * 4)
                    continue
                with self.assertRaises(devfam.DevfamError) as caught:
                    misc.picture_v50_from_reply(status, body, case['size'])
                self.assertEqual(caught.exception.sdk_error, row['result']['err'])
                self.assertEqual(row['picture_written'], 0)

    def test_exchange(self):
        case = capture.picture_v50_cases()['picture_5000']
        device = ScriptDevice(lambda peer, packet: peer.sendall(case['reply']))
        got = misc.get_picture_v50(device, case['name'], case['size'])
        device.join()
        self.assertEqual(device.sent[0][30:].hex(), self.SECTION['picture_5000']['wire_hex'])
        self.assertEqual(struct.unpack_from('!I', device.sent[0], 12)[0], misc.PICTURE_WIRE)
        self.assertEqual(hashlib.sha256(got['picture']).hexdigest(), self.SECTION['picture_5000']['picture_sha256'])
        with self.assertRaises(ValueError):
            misc.picture_v50_tail(b'x' * 202)

class AddrInfo(unittest.TestCase):
    """GetAddrInfoByServer against the SDK capture (section 'addr_info')."""
    SECTION = SECTIONS['addr_info']

    @staticmethod
    def native_request(case):
        args = case['args']
        return misc.addr_query_request(case['type'], case['server'], code=args.get('code', 0), nickname=args.get('nickname', b''),
                                       serial=args.get('serial', b''), client=args.get('client', b''), port=args.get('port', 0))

    def test_matches_the_sdk(self):
        cases = capture.addr_info_cases()
        self.assertEqual(sorted(self.SECTION), sorted(cases))
        for label, case in cases.items():
            row = self.SECTION[label]; untouched = 'ee' * capture.ADDR_OUT_SIZES.get(case['type'], 512)
            with self.subTest(case=label):
                if case['expect'] == 'sdk_refused':
                    self.assertEqual((row['result'], row['connects'], row['output_hex']), ({'ret': 0, 'err': 17}, [], untouched))
                    if case['in_len'] == 512 and case['out_len'] == capture.ADDR_OUT_SIZES.get(case['type']):
                        with self.assertRaises(ValueError):
                            self.native_request(case)
                    continue
                if case['expect'] == 'native_refused':
                    self.assertTrue(row['connects'])  # the SDK went ahead
                    with self.assertRaises(ValueError):
                        self.native_request(case)
                    continue
                host, port, request = self.native_request(case)
                self.assertEqual(row['connects'], [['127.0.0.1', port]])
                self.assertEqual(row['lookups'], [] if host == '127.0.0.1' else [host])
                self.assertEqual([bytes.fromhex(r) for r in row['requests_hex']], [request])
                if case['expect'] == 'reply_refused':
                    self.assertEqual(row['result']['ret'], 1)
                    with self.assertRaises(devfam.DevfamError) as caught:
                        misc.addr_query_reply(case['type'], case['reply'])
                    self.assertEqual(caught.exception.sdk_error, 11 if row['result']['err'] == 11 else None)
                    continue
                if row['result']['ret'] == 1:
                    self.assertEqual(row['result']['err'], 0)
                    got = misc.addr_query_reply(case['type'], case['reply'])
                    canvas = bytes([0xEE]) * capture.ADDR_OUT_SIZES[case['type']]
                    self.assertEqual(misc.addr_query_output(case['type'], got, canvas).hex(), row['output_hex'])
                    continue
                with self.assertRaises(devfam.DevfamError) as caught:
                    misc.addr_query_reply(case['type'], case['reply'])
                self.assertEqual(caught.exception.sdk_error, row['result']['err'])
                self.assertEqual(row['output_hex'], untouched)

    def serve(self, reply):
        listener = socket.socket(); listener.bind(('127.0.0.1', 0)); listener.listen(1); seen = []

        def run():
            peer, _ = listener.accept()
            with peer:
                peer.settimeout(5); data = b''
                while not (data.endswith(b'</request>') or (len(data) >= 4 and not data[:4].isalpha() and len(data) >= struct.unpack_from('<I', data)[0])):
                    chunk = peer.recv(4096)
                    if not chunk:
                        break
                    data += chunk
                seen.append(data); peer.sendall(reply)
            listener.close()
        thread = threading.Thread(target=run, daemon=True); thread.start()
        return listener.getsockname()[1], seen, thread

    def test_exchange(self):
        cases = capture.addr_info_cases()
        for label in ('t2_basic', 't4_status_29', 't0_basic', 't7_basic'):
            case = cases[label]; args = case['args']
            port, seen, thread = self.serve(case['reply'])
            if case['type'] >= 6:
                got = misc.get_addr_info_by_server(case['type'], '127.0.0.1', serial=args['serial'], port=port)
            else:
                got = misc.get_addr_info_by_server(case['type'], '127.0.0.1', _http_port=port, **args)
            thread.join(5)
            with self.subTest(case=label):
                self.assertEqual(seen[0].hex(), self.SECTION[label]['requests_hex'][0])
                canvas = bytes([0xEE]) * capture.ADDR_OUT_SIZES[case['type']]
                self.assertEqual(misc.addr_query_output(case['type'], got, canvas).hex(), self.SECTION[label]['output_hex'])
        port, seen, thread = self.serve(cases['t2_ret_1']['reply'])
        with self.assertRaises(devfam.DevfamError) as caught:
            misc.get_addr_info_by_server(2, '127.0.0.1', nickname=b'frontdoor', client=b'iVMS-4500', _http_port=port)
        thread.join(5)
        self.assertEqual(caught.exception.sdk_error, 96)

    def test_unreachable_and_refusals(self):
        listener = socket.socket(); listener.bind(('127.0.0.1', 0)); port = listener.getsockname()[1]; listener.close()
        with self.assertRaises(devfam.DevfamError) as caught:
            misc.get_addr_info_by_server(6, '127.0.0.1', nickname=b'x', port=port, timeout=2)
        self.assertEqual((caught.exception.sdk_error, caught.exception.outcome), (7, 'not_sent'))
        for server in ('', '1.2.3', '010.0.0.1', '0.0.0.0', 'host', 'a..b', 'a_b.example', ' 10.0.0.1', '::1', 'x' * 60 + '.com'):
            with self.subTest(server=server), self.assertRaises(ValueError):
                misc.addr_query_request(0, server, client=b'v')
        for kwargs in ({'code': 1, 'query_type': 2, 'client': b'v'}, {'serial': b's', 'query_type': 2, 'client': b'v'}, {'port': 80, 'query_type': 0, 'client': b'v'},
                       {'client': b'v', 'query_type': 6}, {'query_type': 0, 'client': b'v\n'}, {'query_type': 3, 'client': b'v', 'serial': b'a&b'}):
            with self.subTest(kwargs=kwargs), self.assertRaises(ValueError):
                misc.addr_query_request(server='10.0.0.1', **kwargs)
        with self.assertRaises(devfam.DevfamError) as caught:
            misc.addr_query_reply(1, capture.addr_http(b'<ret>0</ret></ip><ip>x</ip>'))  # the SDK crashed on this shape
        self.assertIsNone(caught.exception.sdk_error)


class BackgroundPic(unittest.TestCase):
    """FindBackgroundPic against the SDK capture (section 'background_pic')."""
    SECTION = SECTIONS['background_pic']

    def test_matches_the_sdk(self):
        cases = capture.background_pic_cases()
        self.assertEqual(sorted(self.SECTION), sorted(cases))
        for label, case in cases.items():
            row = self.SECTION[label]
            with self.subTest(case=label):
                bytes30, tail = vca.background_pic_tail(case['channel'])
                self.assertEqual((row['packets'], (bytes30 + tail).hex()), (1, row['wire_hex']))
                if case['expect'] == 'reads_past':
                    self.assertEqual(row['result']['ret'], 1)
                    with self.assertRaises(devfam.DevfamError):
                        vca.background_pic_from_reply(case['status'], case['body'])
                    continue
                if row['result']['ret'] != 1:
                    with self.assertRaises(devfam.DevfamError) as caught:
                        vca.background_pic_from_reply(case['status'], case['body'])
                    self.assertEqual(caught.exception.sdk_error, row['result']['err'])
                    self.assertEqual((row['length_hex'], row['untouched']), ('ee' * 8, True))
                    continue
                got = vca.background_pic_from_reply(case['status'], case['body'])
                self.assertEqual(row['length_hex'], struct.pack('<I', len(got)).hex() + 'ee' * 4)
                self.assertEqual(hashlib.sha256(got).hexdigest(), row['picture_sha256'])
                self.assertTrue(row['after_untouched'])

    def test_exchange(self):
        case = capture.background_pic_cases()['picture_65536']
        device = ScriptDevice(lambda peer, packet: peer.sendall(struct.pack('!4I', 16 + len(case['body']), 1, 1, 0) + case['body']))
        got = vca.find_background_pic(device, 1)
        device.join()
        self.assertEqual(device.sent[0][30:].hex(), self.SECTION['picture_65536']['wire_hex'])
        self.assertEqual(struct.unpack_from('!I', device.sent[0], 12)[0], vca.BACKGROUND_PIC_WIRE)
        self.assertEqual(hashlib.sha256(got).hexdigest(), self.SECTION['picture_65536']['picture_sha256'])
        for body in (b'\x00', b'\x00\x00\x00'):
            with self.assertRaises(devfam.DevfamError):
                vca.background_pic_from_reply(1, body)  # the SDK crashed on these
        with self.assertRaises(ValueError):
            vca.background_pic_tail(2 ** 31)


class FaceMatchAlarm(unittest.TestCase):
    """FindFaceMatchAlarm / FindNextFaceMatchAlarm against the SDK capture (section 'face_match_alarm')."""
    SECTION = SECTIONS['face_match_alarm']
    REFUSED = ('short_record', 'body_4', 'ack_body')  # the SDK reads past the block / waits forever

    @staticmethod
    def blocks(chunks):
        out = []
        for chunk in chunks[1:]:
            size, kind = struct.unpack_from('!2I', chunk)
            if kind != 26:
                out.append((kind, chunk[8:size]))
        return out

    def test_requests(self):
        cases = capture.face_match_request_cases()
        self.assertEqual(sorted(self.SECTION['requests']), sorted(cases))
        for label, (word, start, end) in cases.items():
            row = self.SECTION['requests'][label]
            with self.subTest(case=label):
                if row['result']['ret'] < 0:
                    self.assertEqual((row['result']['err'], row['packets']), (17, 0))
                    with self.assertRaises(ValueError):
                        face.face_match_tail(word, start, end)
                    continue
                bytes30, tail = face.face_match_tail(word, start, end)
                self.assertEqual((row['packets'], (bytes30 + tail).hex(), row['close']), (1, row['wire_hex'], [1, 0]))

    def test_results(self):
        cases = capture.face_match_result_cases()
        self.assertEqual(sorted(self.SECTION['results']), sorted(cases))
        for label, chunks in cases.items():
            row = self.SECTION['results'][label]
            with self.subTest(case=label):
                status = struct.unpack_from('!I', chunks[0], 8)[0]
                if status != 1:
                    self.assertEqual((row['open']['ret'], row['open']['err'], row['calls']), (-1, face.FACE_MATCH_ERRORS[status], []))
                    continue
                if label in self.REFUSED:
                    self.assertGreaterEqual(row['open']['ret'], 0)
                    if label == 'ack_body':
                        self.assertEqual(row['calls'], [])
                    else:
                        self.assertEqual(row['calls'][0]['ret'], 1000)
                        with self.assertRaises(devfam.DevfamError):
                            face.face_match_records(self.blocks(chunks))
                    continue
                entries, final, error = face.face_match_records(self.blocks(chunks))
                expected = [{'ret': 1000, 'err': 0, 'out_hex': entry.hex() + 'ee' * 4} for entry in entries]
                expected.append({'ret': final, 'err': error or 0, 'out_hex': 'ee' * 492})
                self.assertEqual(row['calls'], expected)

    def test_exchange(self):
        cases = capture.face_match_result_cases()
        start, end = (2026, 1, 1, 0, 0, 0), (2026, 2, 1, 0, 0, 0)
        device = ScriptDevice(lambda peer, packet: peer.sendall(b''.join(cases['body_984'])))
        got = face.face_match_alarm_search(device, 0, start, end)
        device.join()
        self.assertEqual(struct.unpack_from('!I', device.sent[0], 12)[0], face.FACE_MATCH_WIRE)
        self.assertEqual(device.sent[0][30:], b''.join(face.face_match_tail(0, start, end)))
        calls = self.SECTION['results']['body_984']['calls']
        self.assertEqual([entry.hex() + 'ee' * 4 for entry in got['entries']], [c['out_hex'] for c in calls[:-1]])
        self.assertEqual((got['final_state'], got['sdk_error']), (1003, None))
        device = ScriptDevice(lambda peer, packet: peer.sendall(b''.join(cases['ack_body'])))
        with self.assertRaises(devfam.DevfamError):
            face.face_match_alarm_search(device, 0, start, end)
        device.join()


class VerifyCalibration(unittest.TestCase):
    """VerifyCalibration against the SDK capture (section 'verify_calibration')."""
    SECTION = SECTIONS['verify_calibration']

    def test_matches_the_sdk(self):
        cases = capture.verify_calibration_cases()
        self.assertEqual(sorted(self.SECTION), sorted(cases))
        for label, case in cases.items():
            row = self.SECTION[label]
            with self.subTest(case=label):
                data = case['input'][:case['in_size']]
                if case['in_size'] == 0 or case['out_size'] == 0 or case['command'] not in vca.VERIFY_CALIBRATION_WIRES:
                    self.assertEqual((row['result'], row['commands']), ({'ret': 0, 'err': 17}, []))
                    if case['in_size'] == 0 or case['command'] not in vca.VERIFY_CALIBRATION_WIRES:
                        with self.assertRaises(ValueError):
                            vca.verify_calibration_tail(case['command'], case['channel'], data)
                    continue
                bytes30, tail = vca.verify_calibration_tail(case['command'], case['channel'], case['input'])
                self.assertEqual(row['commands'], [hex(vca.VERIFY_CALIBRATION_WIRES[case['command']])])
                self.assertEqual((bytes30 + tail).hex(), row['wire_hex'])
                if row['result']['ret'] == 1:
                    got = vca.verify_calibration_result(case['command'], case['status'], case['body'])
                    self.assertEqual(row['output_hex'], got.hex() + 'ee' * (64 - len(got)))
                    continue
                with self.assertRaises(devfam.DevfamError) as caught:
                    vca.verify_calibration_result(case['command'], case['status'], case['body'])
                self.assertEqual(caught.exception.sdk_error, row['result']['err'])
                self.assertEqual(row['output_hex'], 'ee' * 64)

    def test_exchange(self):
        case = capture.verify_calibration_cases()['c2_floats3']
        device = ScriptDevice(lambda peer, packet: peer.sendall(struct.pack('!4I', 16 + len(case['body']), 1, 1, 0) + case['body']))
        got = vca.verify_calibration(device, 2, case['channel'], case['input'])
        device.join()
        self.assertEqual(device.sent[0][30:].hex(), self.SECTION['c2_floats3']['wire_hex'])
        self.assertEqual(struct.unpack_from('!I', device.sent[0], 12)[0], 0x100085)
        self.assertEqual(struct.pack('<f', got[0]).hex(), self.SECTION['c2_floats3']['output_hex'][:8])


class NakedData(unittest.TestCase):
    """Raw-data listener against the SDK capture (section 'naked_data'): the native listener on
    127.0.0.1 receives the same connections and must deliver and end them like the SDK."""
    SECTION = SECTIONS['naked_data']

    def test_matches_the_sdk(self):
        cases = capture.naked_data_cases()
        self.assertEqual(sorted(self.SECTION['cases']), sorted(cases))
        listeners = {}
        got = []
        try:
            for label, (kind, chunks) in cases.items():
                if kind not in listeners:
                    listeners[kind] = misc.NakedDataListener(kind, lambda sender, data: got.append((sender, data)), idle=5)
                port = listeners[kind].address[1]
                del got[:]
                s = socket.socket(); s.settimeout(.5); state = None
                try:
                    s.connect(('127.0.0.1', port))
                    for chunk in chunks:
                        s.sendall(chunk); time.sleep(.02)
                    state = 'ended' if not s.recv(16) else 'reply'
                except socket.timeout:
                    state = 'open'
                except OSError:
                    state = 'ended'
                finally:
                    s.close()
                row = self.SECTION['cases'][label]
                deadline = time.monotonic() + 2  # under load a delivery can lag: wait for it before comparing
                while len(got) < len(row['callbacks']) and time.monotonic() < deadline:
                    time.sleep(.01)
                time.sleep(.1)
                with self.subTest(case=label):
                    self.assertEqual(state, row['connection'])
                    self.assertEqual([(sender, len(data), hashlib.sha256(data).hexdigest()) for sender, data in got],
                                     [(c['sender'], c['length'], c['sha256']) for c in row['callbacks']])
                    self.assertTrue(all(c['first'] == 1 and c['fifth'] == 0 for c in row['callbacks']))
        finally:
            for listener in listeners.values():
                listener.stop()

    def test_frame_rules(self):
        self.assertEqual(misc.naked_frame(b'\x05\x00\x00'), 'wait')
        self.assertEqual(misc.naked_frame(struct.pack('<I', 3) + b'xx'), 'end')
        self.assertEqual(misc.naked_frame(struct.pack('<I', 0x2000001)), 'end')
        self.assertEqual(misc.naked_frame(struct.pack('<I', 4)), 'wait')
        self.assertEqual(misc.naked_frame(struct.pack('<I', 4) + b'x'), 'end')
        self.assertEqual(misc.naked_frame(struct.pack('<I', 6) + b'ab' + b'cd'), struct.pack('<I', 6) + b'ab')
        self.assertEqual([self.SECTION['stop_unknown'], self.SECTION['setcb_unknown']], [[0, 17], [0, 17]])


class RegisterServer(unittest.TestCase):
    """Active-registration server against the SDK capture (section 'register_server')."""
    SECTION = SECTIONS['register_server']

    def test_matches_the_sdk(self):
        cases = capture.register_server_cases()
        self.assertEqual(sorted(self.SECTION['cases']), sorted(cases))
        for label, row in self.SECTION['cases'].items():  # the mapped parts of the callback structure
            for call in row['callbacks']:
                head, fields = bytes.fromhex(call['head_hex']), misc.register_device_fields(misc.register_frame(b''.join(cases[label])))
                with self.subTest(structure=label):
                    self.assertEqual(head[0:32], fields['first_32'])
                    self.assertEqual(head[48:100], fields['after_block'])
                    self.assertEqual(head[100], 1)
                    if not any(fields['block_raw']):
                        self.assertEqual(head[32:48], misc.REGISTER_ZERO_BLOCK)  # the transformed all-zero block
        seen = []
        server = misc.RegisterServer(lambda rid, sender, message: seen.append((rid, sender, message)))
        try:
            for label, chunks in cases.items():
                row = self.SECTION['cases'][label]
                with self.subTest(case=label):
                    message = misc.register_frame(b''.join(chunks))
                    if not row['callbacks']:
                        self.assertIsNone(row['reply_hex'])
                        self.assertIn(message, ('reject', 'wait'))
                    else:
                        self.assertEqual(row['callbacks'][0]['user'], 0x1234)
                        self.assertEqual(misc.register_reply(message, row['callbacks'][0]['first']).hex(), row['reply_hex'])
                    del seen[:]
                    s = socket.create_connection(server.address, timeout=2)
                    for k, chunk in enumerate(chunks):
                        if k:
                            time.sleep(.03)
                        s.sendall(chunk)
                    got = b''
                    while True:
                        part = s.recv(4096)
                        if not part:
                            break
                        got += part
                    s.close()
                    if row['callbacks']:
                        self.assertEqual(len(seen), 1)
                        self.assertEqual(got, misc.register_reply(message, seen[0][0]))
                        self.assertEqual((seen[0][1], seen[0][2]), ('127.0.0.1', message))
                    else:
                        self.assertEqual((got, seen), (b'', []))
        finally:
            server.stop()
        self.assertEqual((self.SECTION['stop'], self.SECTION['stop_unknown']), ([1, 0], [1, 12]))

    def test_timeout(self):
        server = misc.RegisterServer(None)
        try:
            s = socket.create_connection(server.address, timeout=3); started = time.monotonic()
            s.sendall(struct.pack('<I', 52) + bytes(10))
            self.assertEqual(s.recv(16), b'')
            self.assertGreaterEqual(time.monotonic() - started, .9)
            s.close()
        finally:
            server.stop()


if __name__ == '__main__':
    unittest.main()
