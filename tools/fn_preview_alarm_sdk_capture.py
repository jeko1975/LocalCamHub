# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Capture remaining preview, alarm, serial and playback functions from the original SDK.

NOT part of the runtime package and never imported by it. The SDK only talks to
loopback fake devices of tools/sdk_oracle.py (127.0.0.1, ephemeral ports, synthetic
login); every input and every reply is synthetic. No camera or other host is contacted:
UDP datagrams are sent only to 127.0.0.1 and no multicast datagram is ever sent.

    python tools/fn_preview_alarm_sdk_capture.py --sdk-dir <folder with HCNetSDK.dll> [--with-rearm]

Writes test_fn_preview_alarm_sdk_fixtures.json (tests/fixtures/) which
test_native_fn_preview_alarm compares with the native modules. Black-box technique only:
reply size scans, one-byte perturbation, marker values, slow byte-by-byte sends to find
how many bytes the SDK reads before it resets a connection. Recorded per request:
command word, size and tail; never the auth word, bytes 24:30 (client MAC) or any
login material. ``--with-rearm`` adds the ~7 minutes of automatic re-arming runs.
"""
from __future__ import annotations
import argparse
import ctypes as C
import json
import os
from pathlib import Path
import random
import socket
import struct
import sys
import threading
import time

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'tools'))
sys.path.insert(0, str(ROOT))
import sdk_oracle as oracle  # noqa: E402
import preview_sdk_capture as pc  # noqa: E402
import alarm_sdk_capture as ac  # noqa: E402
import playback_sdk_capture as ps  # noqa: E402
import playback_ext_sdk_capture as pe  # noqa: E402

FIXTURE = ROOT / 'tests' / 'fixtures' / 'test_fn_preview_alarm_sdk_fixtures.json'
ACK = oracle.ACK
I, U, P, Q = C.c_int32, C.c_uint32, C.c_void_p, C.c_int64
STATUS = {'s0': struct.pack('!4I', 16, 1, 0, 0), 's2': struct.pack('!4I', 16, 1, 2, 0), 's13': struct.pack('!4I', 16, 1, 13, 0),
          's23': struct.pack('!4I', 16, 1, 23, 0),
          'body': oracle.frame(1, 1, b'abcd'), 'close': None}


def req(packet):
    return {'command': struct.unpack_from('!I', packet, 12)[0], 'size': len(packet), 'tail_hex': packet[32:].hex()}


class Device(oracle.FakeDevice):
    """Loopback fake device whose handlers get the raw connection: fn(conn, packet, device)
    returning False closes it. Optional UDP socket on the same loopback port."""
    def __init__(self, handlers=None, *, udp=False):
        super().__init__(); self.raw_handlers = dict(handlers or {}); self.udp_got = []; self.closed = []
        self.udp = None
        if udp:
            self.udp = socket.socket(socket.AF_INET, socket.SOCK_DGRAM); self.udp.bind((oracle.LOOPBACK, self.port)); self.udp.settimeout(.2)
            threading.Thread(target=self._udp_loop, daemon=True).start()

    def _udp_loop(self):
        while True:
            try:
                data, address = self.udp.recvfrom(65536)
            except socket.timeout:
                continue
            except OSError:
                return
            if address[0] == oracle.LOOPBACK:
                self.udp_got.append((time.monotonic(), address, data))

    def close(self):
        super().close()
        if self.udp:
            self.udp.close()

    def record(self, packet):
        with self.lock:
            self.requests.append((time.monotonic(), struct.unpack_from('!I', packet, 12)[0], packet))

    def read_packet(self, conn):
        head = oracle.exact(conn, 16)
        if head is None:
            return None
        size = struct.unpack_from('!I', head)[0]
        if not 16 <= size <= 1 << 20:
            return None
        return head + (oracle.exact(conn, size - 16) or b'')

    def _serve(self, conn):
        step = 0; conn.settimeout(30)
        try:
            while True:
                packet = self.read_packet(conn)
                if packet is None:
                    self.closed.append(time.monotonic()); return
                self.record(packet); command = struct.unpack_from('!I', packet, 12)[0]
                if command == oracle.LOGIN:
                    conn.sendall(self.login.reply(step, packet)); step += 1; continue
                handler = self.raw_handlers.get(command)
                if handler is None:
                    conn.sendall(ACK); continue
                if handler(conn, packet, self) is False:
                    return
        except OSError:
            self.closed.append(time.monotonic()); return
        finally:
            try:
                conn.close()
            except OSError:
                pass

    def keep_reading(self, conn, until=None):
        """Keep reading requests on a stream connection (heartbeats, in-stream commands)."""
        while True:
            packet = self.read_packet(conn)
            if packet is None:
                self.closed.append(time.monotonic()); return False
            self.record(packet)
            if until and until(conn, packet) is False:
                return False

    def taken(self, skip=(oracle.LOGIN, oracle.LOGOUT)):
        return [req(p) for p in self.take() if struct.unpack_from('!I', p, 12)[0] not in skip]


def reply_with(reply):
    def handler(conn, packet, device):
        if reply is None:
            return False
        conn.sendall(reply)
    return handler


class Bench:
    def __init__(self, sdk):
        self.sdk = sdk; self.preview = pc.Bench(sdk); self.seen = []
        self.cb = pc.REALDATA(lambda h, kind, buf, size, user: self.seen.append((time.monotonic(), kind, C.string_at(buf, size))))

    def error(self):
        return self.sdk.last_error()


# ------------------------------------------------------------------ preview transports
def udp_reply(port_offset, port, size=52):
    body = bytearray(size); body[port_offset:port_offset + 2] = struct.pack('!H', port)
    return oracle.frame(1, 1, bytes(body))


def capture_preview_udp(bench):
    sdk = bench.sdk; out = {}
    # 1. reply body sizes accepted for the UDP OPEN (port at every even offset)
    sizes = {}
    for n in (0, 4, 16, 48, 52, 56, 64):
        def handler(conn, packet, device, n=n):
            body = bytearray(n)
            for i in range(0, n - 1, 4):
                body[i + 2:i + 4] = struct.pack('!H', device.port)
            conn.sendall(oracle.frame(1, 1, bytes(body))); time.sleep(.5)
        with Device({pc.OPEN_UDP: handler}, udp=True) as device, sdk.login(device) as uid:
            handle = bench.preview.real_play(uid, C.byref(pc.preview_info(link=1)), pc.REALDATA(0), None)
            error = bench.error() if handle < 0 else 0
            if handle >= 0:
                bench.preview.stop(handle)
            sizes[n] = {'handle_ok': handle >= 0, 'sdk_error': error, 'udp_datagrams': len(device.udp_got)}
    out['reply_body_sizes'] = sizes
    # 2. which offset of the 52-byte body is the device UDP port
    offsets = {}
    for at in range(0, 52, 2):
        def handler(conn, packet, device, at=at):
            conn.sendall(udp_reply(at, device.port)); time.sleep(.4)
        with Device({pc.OPEN_UDP: handler}, udp=True) as device, sdk.login(device) as uid:
            handle = bench.preview.real_play(uid, C.byref(pc.preview_info(link=1)), pc.REALDATA(0), None)
            error = bench.error() if handle < 0 else 0
            if handle >= 0:
                time.sleep(.2); bench.preview.stop(handle)
            offsets[at] = {'handle_ok': handle >= 0, 'sdk_error': error, 'punch_hex': [d.hex() for _, _, d in device.udp_got]}
    out['port_offset'] = offsets
    # 3. stream over UDP for links 1 (UDP) and 3 (RTP), byProtoType 0/1: datagrams verbatim
    streams = []
    datagrams = [pc.IMKH, pc.PS_PACK, struct.pack('!BBHII', 0x80, 0xE0, 1, 3000, 0x11223344) + pc.PS_PACK]
    for link, proto in ((1, 0), (1, 1), (3, 0)):
        def handler(conn, packet, device):
            conn.sendall(udp_reply(50, device.port)); time.sleep(.2)
            device.keep_reading(conn)
            return False
        bench.seen.clear(); t0 = time.monotonic()
        with Device({pc.OPEN_UDP: handler}, udp=True) as device, sdk.login(device) as uid:
            device.take(); info = pc.preview_info(link=link); info.byProtoType = proto
            handle = bench.preview.real_play(uid, C.byref(info), bench.cb, None); error = bench.error() if handle < 0 else 0
            source = None
            if handle >= 0:
                time.sleep(.4)
                if device.udp_got:
                    source = device.udp_got[0][1]
                    for data in datagrams:
                        device.udp.sendto(data, source); time.sleep(.15)
                    for _ in range(40):  # 12 s of stream to observe the TCP heartbeat
                        device.udp.sendto(pc.PS_PACK, source); time.sleep(.3)
                stop_at = time.monotonic(); bench.preview.stop(handle); time.sleep(.6)
            with device.lock:
                requests = [dict(req(p), t=round(at - t0, 2)) for at, n, p in device.requests if n not in (oracle.LOGIN, oracle.LOGOUT)]
            closed = [round(t - stop_at, 2) for t in device.closed if handle >= 0 and t >= stop_at]
        streams.append({'link_mode': link, 'proto_type': proto, 'handle_ok': handle >= 0, 'sdk_error': error,
                        'punch_hex': [d.hex() for _, _, d in device.udp_got], 'punch_from_client_ephemeral_port': bool(source and source[1] != device.port),
                        'sent_datagrams_hex': [d.hex() for d in datagrams],
                        'callbacks': [(kind, data.hex()) for _, kind, data in bench.seen[:len(datagrams)]],
                        'callback_count': len(bench.seen), 'requests': requests, 'closed_after_stop_s': closed[:1]})
    out['streams'] = streams
    return out


def netcfg(group):
    raw = bytearray(492); raw[0:4] = struct.pack('!I', 492)
    raw[340:344] = bytes(map(int, group.split('.')))[::-1]
    return bytes(raw)


def capture_preview_multicast(bench):
    sdk = bench.sdk; cases = []
    import psutil
    me = psutil.Process()
    def udp_ports():
        return {c.laddr.port for c in me.net_connections(kind='udp') if c.laddr.ip == '0.0.0.0'}
    for name, open_reply, group in (('ack', ACK, '239.7.8.9'), ('port_46', 'p46', '239.7.8.9'), ('port_50', 'p50', '239.7.8.9'),
                                    ('group_zero', ACK, '0.0.0.0'), ('netcfg_ack', ACK, None)):
        state = {}
        def on_open(conn, packet, device, open_reply=open_reply):
            if open_reply == 'p46':
                conn.sendall(udp_reply(46, 47003))
            elif open_reply == 'p50':
                conn.sendall(udp_reply(50, 47004))
            else:
                conn.sendall(open_reply)
            device.keep_reading(conn); return False
        def on_cfg(conn, packet, device, group=group):
            conn.sendall(oracle.frame(1, 1, netcfg(group)) if group else ACK)
        before = udp_ports(); bench.seen.clear()
        with Device({0x30002: on_open, 0x110000: on_cfg}) as device, sdk.login(device) as uid:
            device.take()
            handle = bench.preview.real_play(uid, C.byref(pc.preview_info(link=2)), bench.cb, None); error = bench.error() if handle < 0 else 0
            bound = sorted(udp_ports() - before)
            delivered = None
            if handle >= 0:
                # Loopback unicast only, to the bound port: never a multicast datagram.
                sender = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
                for port in bound:
                    sender.sendto(b'UC-' + pc.PS_PACK, (oracle.LOOPBACK, port))
                time.sleep(.4); sender.close()
                delivered = [(kind, data.hex()) for _, kind, data in bench.seen[:2]]
                bench.preview.stop(handle)
            requests = device.taken()
        cases.append({'name': name, 'handle_ok': handle >= 0, 'sdk_error': error, 'requests': requests,
                      'bound_47003': 47003 in bound, 'bound_47004': 47004 in bound, 'bound_count': len(bound),
                      'loopback_unicast_delivered': delivered})
    return cases


def capture_preview_rtsp(bench):
    """dwLinkMode 4 (RTP over RTSP): port query, then the SDK's RTSP client on loopback."""
    sdk = bench.sdk; result = {}
    log = []; data_log = []
    sdp = ('v=0\r\no=- 1 0 IN IP4 0.0.0.0\r\ns=Synthetic Media Server\r\ne=NONE\r\nc=IN IP4 0.0.0.0\r\nt=0 0\r\na=control:*\r\n'
           'a=range:npt=now-\r\nm=video 0 RTP/AVP 96\r\na=rtpmap:96 H264/90000\r\na=control:trackID=1\r\n'
           'a=Media_header:MEDIAINFO=%s;\r\na=appversion:1.0\r\n' % pc.IMKH.hex().upper())

    class Server:
        def __init__(self, serve):
            self.sock = socket.socket(); self.sock.bind((oracle.LOOPBACK, 0)); self.sock.listen(4); self.port = self.sock.getsockname()[1]
            self.serve = serve; threading.Thread(target=self.accept, daemon=True).start()

        def accept(self):
            while True:
                try:
                    conn, address = self.sock.accept()
                except OSError:
                    return
                if address[0] == oracle.LOOPBACK:
                    threading.Thread(target=self.serve, args=(conn,), daemon=True).start()

        def close(self):
            self.sock.close()

    def data_serve(conn):
        conn.settimeout(5)
        try:
            data_log.append(('connect',)); data_log.append(('recv', conn.recv(64).hex()))
            for seq in range(1, 6):
                packet = struct.pack('!BBHII', 0x80, 0xE0, seq, seq * 3000, 0x11223344) + pc.PS_PACK
                conn.sendall(struct.pack('!H', len(packet)) + packet); time.sleep(.1)
            while conn.recv(64):
                pass
            data_log.append(('closed',))
        except OSError:
            data_log.append(('error',))
    data = Server(data_serve)

    def rtsp_serve(mode):
        def serve(conn):
            conn.settimeout(5); buffer = b''
            try:
                while True:
                    chunk = conn.recv(65536)
                    if not chunk:
                        log.append(('closed',)); return
                    buffer += chunk
                    while b'\r\n\r\n' in buffer:
                        head, buffer = buffer.split(b'\r\n\r\n', 1); text = head.decode('latin1'); log.append(('request', text))
                        method = text.split(' ', 1)[0]; url = text.split(' ')[1].rstrip('/') + '/'
                        cseq = next((line.split(':', 1)[1].strip() for line in text.split('\r\n') if line.lower().startswith('cseq')), '0')
                        if mode == '401':
                            reply = 'RTSP/1.0 401 Unauthorized\r\nCSeq: %s\r\n\r\n' % cseq
                        elif method == 'DESCRIBE':
                            reply = 'RTSP/1.0 200 OK\r\nCSeq: %s\r\nContent-Type: application/sdp\r\nContent-Base: %s\r\nContent-Length: %d\r\n\r\n%s' % (cseq, url, len(sdp), sdp)
                        elif method == 'SETUP':
                            extra = 'server_port=%d-%d;' % (data.port, data.port + 1) if mode == 'server_port' else 'interleaved=0-1;'
                            reply = 'RTSP/1.0 200 OK\r\nCSeq: %s\r\nSession: 12345678;timeout=60\r\nTransport: RTP/AVP/TCP;unicast;%sssrc=11223344\r\n\r\n' % (cseq, extra)
                        else:
                            reply = 'RTSP/1.0 200 OK\r\nCSeq: %s\r\nSession: 12345678\r\n\r\n' % cseq
                        conn.sendall(reply.encode())
            except OSError:
                log.append(('timeout_or_reset',))
        return serve

    # port query reply sizes
    sizes = {}
    for n in (0, 4, 8, 60, 64):
        server = Server(rtsp_serve('401')); log.clear()
        def handler(conn, packet, device, n=n, port=server.port):
            body = bytearray(n)
            for i in range(0, n - 1, 2):
                body[i:i + 2] = struct.pack('!H', port)
            conn.sendall(oracle.frame(1, 1, bytes(body)) if n else ACK)
        with Device({0x20c04: handler}) as device, sdk.login(device) as uid:
            device.take(); handle = bench.preview.real_play(uid, C.byref(pc.preview_info(link=4)), pc.REALDATA(0), None)
            error = bench.error() if handle < 0 else 0
            if handle >= 0:
                bench.preview.stop(handle)
            requests = device.taken()
        server.close()
        sizes[n] = {'handle_ok': handle >= 0, 'sdk_error': error, 'rtsp_requests': [e[1] for e in log if e[0] == 'request'], 'requests': requests}
    result['port_query'] = sizes
    sessions = {}
    for mode in ('401', 'interleaved', 'server_port'):
        server = Server(rtsp_serve(mode)); log.clear(); data_log.clear(); bench.seen.clear()
        with Device({0x20c04: lambda conn, packet, device, port=server.port: conn.sendall(oracle.frame(1, 1, struct.pack('!IH', 60, port) + bytes(54)))}) as device, \
                sdk.login(device) as uid:
            t0 = time.monotonic(); handle = bench.preview.real_play(uid, C.byref(pc.preview_info(link=4)), bench.cb, None)
            error = bench.error() if handle < 0 else 0; elapsed = round(time.monotonic() - t0, 1)
            if handle >= 0:
                time.sleep(2.0); bench.preview.stop(handle); time.sleep(.6)
        server.close()
        sessions[mode] = {'handle_ok': handle >= 0, 'sdk_error': error, 'open_seconds': elapsed,
                          'rtsp': [list(e) for e in log], 'data_connection': [list(e) for e in data_log],
                          'callback_count': len(bench.seen)}
    data.close()
    result['sessions'] = sessions
    result['link5'] = None
    with Device() as device, sdk.login(device) as uid:
        handle = bench.preview.real_play(uid, C.byref(pc.preview_info(link=5)), pc.REALDATA(0), None)
        result['link5'] = {'handle_ok': handle >= 0, 'sdk_error': bench.error() if handle < 0 else 0, 'requests': device.taken()}
    return result


def capture_preview_special(bench):
    """RealPlaySpecial(lUserID, NET_DVR_PREVIEWINFO_SPECIAL{sURL[1024], dwLinkMode, hPlayWnd, bBlocked...}, cb, user)."""
    sdk = bench.sdk; cases = []
    for name, url_format, link in (('rtsp_url', 'rtsp://127.0.0.1:PORT/Streaming/Channels/101', 0), ('url_with_credentials', 'rtsp://user:pass@127.0.0.1:PORT/x', 0),
                                   ('link4', 'rtsp://127.0.0.1:PORT/x', 4), ('empty', '', 0)):
        log = []
        server = socket.socket(); server.bind((oracle.LOOPBACK, 0)); server.listen(2); port = server.getsockname()[1]
        def serve():
            try:
                conn, _ = server.accept()
            except OSError:
                return
            conn.settimeout(3); buffer = b''
            try:
                while True:
                    chunk = conn.recv(4096)
                    if not chunk:
                        return
                    buffer += chunk
                    while b'\r\n\r\n' in buffer:
                        head, buffer = buffer.split(b'\r\n\r\n', 1); log.append(head.decode('latin1'))
                        cseq = next((l.split(':', 1)[1].strip() for l in head.decode('latin1').split('\r\n') if l.lower().startswith('cseq')), '0')
                        conn.sendall(('RTSP/1.0 401 Unauthorized\r\nCSeq: %s\r\n\r\n' % cseq).encode())
            except OSError:
                return
        threading.Thread(target=serve, daemon=True).start()
        url = url_format.replace('PORT', str(port)).encode()
        raw = bytearray(1024 + 4 + 8 + 4 + 4 + 64 + 64); raw[:len(url)] = url; struct.pack_into('<I', raw, 1024, link); struct.pack_into('<I', raw, 1040, 1)
        special = sdk.fn('NET_DVR_RealPlaySpecial', [I, P, pc.REALDATA, P], I)
        with Device() as device, sdk.login(device) as uid:
            device.take(); handle = special(uid, C.create_string_buffer(bytes(raw), len(raw)), pc.REALDATA(0), None); error = bench.error() if handle < 0 else 0
            time.sleep(.8)
            if handle >= 0:
                bench.preview.stop(handle)
            requests = device.taken()
        server.close()
        cases.append({'name': name, 'url': url.decode(), 'link_mode': link, 'handle_ok': handle >= 0, 'sdk_error': error,
                      'requests': requests, 'rtsp_requests': [text.replace(str(port), 'PORT') for text in log]})
    return cases


# ------------------------------------------------------------------ preview handle functions
def tcp_stream_device(stream):
    def on_open(conn, packet, device):
        conn.sendall(ACK)
        def pump():
            try:
                for item in stream:
                    if isinstance(item, float):
                        time.sleep(item)
                    else:
                        conn.sendall(item)
            except OSError:
                pass
        threading.Thread(target=pump, daemon=True).start()
        device.keep_reading(conn); return False
    return Device({pc.OPEN_TCP: on_open})


def on_handle(bench, function, stream=None):
    stream = stream or ([.2, pc.IMKH] + [x for i in range(60) for x in (.05, pc.PS_PACK[:-1] + bytes([i]))])
    bench.seen.clear()
    with tcp_stream_device(stream) as device, bench.sdk.login(device) as uid:
        handle = bench.preview.real_play(uid, C.byref(pc.preview_info()), bench.cb, None)
        time.sleep(.4); device.take()
        result = function(uid, handle)
        time.sleep(.3); after = device.taken(skip=(oracle.LOGIN, oracle.LOGOUT, pc.HEARTBEAT))
        bench.preview.stop(handle)
    return result, after


def capture_preview_handle(bench):
    sdk = bench.sdk; out = {}; e = bench.error
    pause = sdk.fn('NET_DVR_RealPlayPause', [I], I); restart = sdk.fn('NET_DVR_RealPlayRestart', [I, P], I)
    def pause_case(uid, handle):
        a = len(bench.seen); paused = [pause(handle), e()]; b = len(bench.seen); time.sleep(1.0); c = len(bench.seen)
        restarted = [restart(handle, None), e()]; time.sleep(.4); d = len(bench.seen)
        twice = [pause(handle), e(), pause(handle), e(), restart(handle, None), e(), restart(handle, None), e()]
        order = [data[-1] for _, _, data in bench.seen[1:]]
        return {'pause': paused, 'callbacks_during_pause': c - b, 'restart': restarted, 'callbacks_after_restart': d - c,
                'repeat': twice, 'delivery_in_order': order == sorted(order)}
    out['pause_restart'], out['pause_restart_requests'] = on_handle(bench, pause_case)
    out['pause_invalid_handle'] = [pause(99), e(), restart(99, None), e()]
    key = sdk.fn('NET_DVR_SetRealPlaySecretKey', [I, I, C.c_char_p, U], I)
    out['secret_key'], out['secret_key_requests'] = on_handle(bench, lambda uid, h: [[t, key(h, t, b'0123456789abcdef', 16), e()] for t in (0, 1, 2)])
    STD = C.CFUNCTYPE(None, I, U, C.POINTER(C.c_uint8), U, U); STDX = C.CFUNCTYPE(None, I, U, C.POINTER(C.c_uint8), U, P)
    got = []; std = STD(lambda *a: got.append(1)); stdx = STDX(lambda *a: got.append(1))
    sset = sdk.fn('NET_DVR_SetStandardDataCallBack', [I, STD, U], I); ssetx = sdk.fn('NET_DVR_SetStandardDataCallBackEx', [I, STDX, P], I)
    out['standard_callback'], _ = on_handle(bench, lambda uid, h: [sset(h, std, 1), e(), ssetx(h, stdx, None), e(), (time.sleep(.8), len(got))[1]])
    npq = sdk.fn('NET_DVR_GetNPQStat', [I, P], I); npqn = sdk.fn('NET_DVR_SetNPQNotifyParam', [I, P], I); buf = C.create_string_buffer(4096)
    out['npq'], out['npq_requests'] = on_handle(bench, lambda uid, h: [npq(h, buf), e(), npqn(h, buf), e()])
    ES = C.CFUNCTYPE(None, I, P, P); es_got = []; es = ES(lambda *a: es_got.append(1))
    esset = sdk.fn('NET_DVR_SetESCallBack', [I, ES, P], I)
    out['es_callback'], _ = on_handle(bench, lambda uid, h: [esset(h, es, None), e(), (time.sleep(.8), len(es_got))[1]])
    save = sdk.fn('NET_DVR_SaveRealData', [I, C.c_char_p], I); stop_save = sdk.fn('NET_DVR_StopSaveRealData', [I], I)
    target = Path(sdk.folder) / 'captures' / 'fn_preview_save_probe.bin'; target.parent.mkdir(exist_ok=True)
    def save_case(uid, handle):
        if target.exists():
            target.unlink()
        ok = [save(handle, str(target).encode('mbcs')), e()]; time.sleep(1.2); stop_save(handle)
        size = target.stat().st_size if target.exists() else None
        if target.exists():
            target.unlink()
        return {'result': ok, 'file_created': size is not None, 'file_bytes': size}
    header = b'IMKH' + struct.pack('<HHHHHBBII', 0x0101, 0, 2, 0x100, 0x7111, 1, 16, 8000, 64000) + bytes(16)
    out['save_real_data_media_header'], _ = on_handle(bench, save_case, [.3, header] + [x for _ in range(30) for x in (.05, pc.PS_PACK)])
    out['save_real_data_media_header_callback_types'] = sorted({kind for _, kind, _ in bench.seen})
    return out


def capture_preview_device_calls(bench):
    """Preview/PreviewOne/ClosePreview (one 32-bit argument), PreviewRequest, SpringJPEGPicture."""
    sdk = bench.sdk; out = {}; e = bench.error
    words = {'NET_DVR_Preview': 0x30300, 'NET_DVR_PreviewOne': 0x3030d, 'NET_DVR_ClosePreview': 0x111424}
    for name, word in words.items():
        function = sdk.fn(name, [I, Q, Q, Q], I); cases = []
        for args in ((5, 0, 0), (0x11223344, 0x55, 0x66), (-1, 0, 0), (0, 0, 0)):
            with Device() as device, sdk.login(device) as uid:
                device.take(); ok = function(uid, *args); cases.append({'args': list(args), 'ok': ok, 'sdk_error': e(), 'requests': device.taken()})
        replies = {}
        for reply_name, reply in STATUS.items():
            with Device({word: reply_with(reply)}) as device, sdk.login(device) as uid:
                replies[reply_name] = [function(uid, 1, 0, 0), e()]
        with Device() as device, sdk.login(device) as uid:
            bad_user = [function(uid + 7, 1, 0, 0), e()]
        out[name] = {'cases': cases, 'replies': replies, 'bad_user': bad_user}
    request = sdk.fn('NET_DVR_PreviewRequest', [I, P, P, P], I)
    with Device() as device, sdk.login(device) as uid:
        device.take(); out['NET_DVR_PreviewRequest'] = {'zero_buffer': [request(uid, C.create_string_buffer(8192), None, None), e()],
                                                       'null': [request(uid, None, None, None), e()], 'requests': device.taken()}
    response = sdk.fn('NET_DVR_SetPreviewResponseCallBack', [I, P, P, P], I)
    out['NET_DVR_SetPreviewResponseCallBack'] = {'any_args': [response(0, None, None, None), e()], 'negative': [response(-1, None, None, None), e()]}
    spring = sdk.fn('NET_DVR_SpringJPEGPicture', [I, I, C.POINTER(pc.JPEGPARA), P, U, C.POINTER(U)], I); cases = []
    for channel, size, quality in ((1, 0xFF, 0), (2, 9, 2), (64, 0, 1), (1, 0x1234, 0x5678)):
        with Device() as device, sdk.login(device) as uid:
            device.take(); para = pc.JPEGPARA(size, quality); buf = C.create_string_buffer(1 << 16); ret = U(0)
            ok = spring(uid, channel, C.byref(para), buf, len(buf), C.byref(ret))
            cases.append({'channel': channel, 'pic_size': size, 'pic_quality': quality, 'ok': ok, 'sdk_error': e(), 'returned': ret.value, 'requests': device.taken()})
    replies = {}
    picture = pc.synthetic_jpeg()
    for reply_name, reply in dict(STATUS, jpeg=oracle.frame(1, 1, picture), sized=oracle.frame(1, 1, struct.pack('!I', len(picture)) + picture)).items():
        with Device({0x11130c: reply_with(reply)}) as device, sdk.login(device) as uid:
            para = pc.JPEGPARA(0xFF, 0); buf = C.create_string_buffer(1 << 16); ret = U(0)
            replies[reply_name] = [spring(uid, 1, C.byref(para), buf, len(buf), C.byref(ret)), e(), ret.value]
    out['NET_DVR_SpringJPEGPicture'] = {'cases': cases, 'replies': replies}
    return out


# ------------------------------------------------------------------ alarm listen mode
def listen_frame(word, header, records):
    body = header + records
    return struct.pack('<II', 8 + len(body), word) + body


def capture_alarm_listen(sdk):
    events = []
    callback = ac.MSG(lambda command, alarmer, info, length, user: events.append(
        (command & 0xffffffff, length, C.string_at(info, length) if info and length else b'', C.string_at(alarmer, C.sizeof(ac.ALARMER)))))
    start = sdk.fn('NET_DVR_StartListen_V30', [C.c_char_p, oracle.U16, ac.MSG, P], I)
    stop = sdk.fn('NET_DVR_StopListen_V30', [I], I)
    probe = socket.socket(); probe.bind((oracle.LOOPBACK, 0)); port = probe.getsockname()[1]; probe.close()
    handle = start(oracle.LOOPBACK.encode(), port, callback, None)

    def send(data, wait=.3, slow=False):
        events.clear(); conn = socket.create_connection((oracle.LOOPBACK, port), timeout=3); sent = 0; outcome = 'alive'
        try:
            if slow:
                for i in range(len(data)):
                    conn.sendall(data[i:i + 1]); sent += 1; time.sleep(.02)
            else:
                conn.sendall(data); sent = len(data)
            conn.settimeout(wait); got = conn.recv(4096); outcome = 'eof' if not got else 'data'
        except socket.timeout:
            outcome = 'alive'
        except OSError:
            outcome = 'reset'
        conn.close(); time.sleep(.25)
        return outcome, sent, list(events)

    out = {'start': [handle >= 0]}
    # size word: little endian, minimum 12; the SDK reads exactly that many bytes then resets
    words = {}
    for name, value in (('be_108', struct.pack('!I', 108)), ('le_8', struct.pack('<I', 8)), ('le_12', struct.pack('<I', 12)), ('le_300', struct.pack('<I', 300))):
        conn = socket.create_connection((oracle.LOOPBACK, port), timeout=3); conn.sendall(value); time.sleep(.12)
        try:
            for _ in range(4):
                conn.sendall(b'\0'); time.sleep(.04)
            conn.settimeout(.15); conn.recv(16); state = 'eof'
        except socket.timeout:
            state = 'alive'
        except OSError:
            state = 'reset'
        conn.close(); words[name] = state
    out['size_word_after_4_more_bytes'] = words
    out['read_exactly_size'] = {str(size): send(struct.pack('<I', size) + bytes(size + 40), slow=True)[:2] for size in (12, 32, 100)}
    # header map (one marker byte per header offset -> ALARMER differences)
    base = send(listen_frame(0x30000, bytes(124), bytes(24)))
    base_alarmer = base[2][0][3]
    header_map = {}
    for offset in range(8, 132):
        header = bytearray(124); header[offset - 8] = 0x41
        outcome, _, got = send(listen_frame(0x30000, bytes(header), bytes(24)), wait=.15)
        header_map[offset] = [i for i in range(len(base_alarmer)) if got and got[0][3][i] != base_alarmer[i]] if got else None
    out['header_map'] = header_map
    out['base_alarmer_hex'] = base_alarmer.hex(); out['base_outcome'] = base[0]
    marked = bytearray(124)
    for i in range(124):
        marked[i] = (i + 8) & 0xff
    outcome, _, got = send(listen_frame(0x30000, bytes(marked), bytes(24)))
    out['marked_header_hex'] = bytes(marked).hex(); out['marked_alarmer_hex'] = got[0][3].hex() if got else None
    # type selector: high 16 bits of the second word
    selector = {}
    for k in list(range(0, 0x100)) + [0x3ff]:
        outcome, _, got = send(listen_frame(k << 16, bytes(124), bytes(300)), wait=.1)
        if got:
            selector[hex(k)] = {'commands': sorted({hex(x[0]) for x in got}), 'lengths': sorted({x[1] for x in got}), 'count': len(got)}
    out['selector'] = selector
    out['low_bits_ignored'] = {hex(w): sorted({hex(x[0]) for x in send(listen_frame(w, bytes(124), bytes(48)), wait=.1)[2]}) for w in (0x30001, 0x300ff, 0x120007)}
    # records with random contents
    rnd = random.Random(20261127); records = []
    for k, size, count in ((3, 24, 4), (0x12, 100, 3), (0x81, 132, 2), (4, 300, 1), (0x14, 120, 1), (0x98, 64, 1), (0xa3, 80, 1), (0xa4, 40, 1)):
        payload = bytes(rnd.randrange(256) for _ in range(size * count))
        outcome, _, got = send(listen_frame(k << 16, bytes(124), payload), wait=.4)
        records.append({'selector': k, 'record_size': size, 'payload_hex': payload.hex(), 'outcome': outcome,
                        'events': [{'command': x[0], 'length': x[1], 'buffer_hex': x[2].hex()} for x in got]})
    out['records'] = records
    # COMM_ALARM single-bit map (record bit -> buffer byte)
    zero = send(listen_frame(3 << 16, bytes(124), bytes(24)))[2][0][2]; bits = {}
    for bit in range(192):
        record = bytearray(24); record[bit >> 3] |= 1 << (bit & 7)
        got = send(listen_frame(3 << 16, bytes(124), bytes(record)), wait=.1)[2]
        bits[bit] = [[j, got[0][2][j]] for j in range(len(zero)) if got and got[0][2][j] != zero[j]]
    out['comm_alarm_bits'] = bits
    out['stop'] = [stop(handle), sdk.last_error()]
    return out


# ------------------------------------------------------------------ alarm other functions
def alarm_device_and_login(sdk):
    device = ac.Device(); bench = ac.Bench.__new__(ac.Bench); bench.sdk = sdk; bench.events = []; bench.lock = threading.Lock()
    return device, bench.login(device)


def capture_alarm_functions(sdk):
    out = {}; device, uid = alarm_device_and_login(sdk); e = sdk.last_error
    events = []
    def text(pointer):
        return C.string_at(pointer, 32).split(b'\0')[0].decode() if pointer else None
    MESS = C.WINFUNCTYPE(I, I, P, P, U); MESS_EX = C.WINFUNCTYPE(I, I, I, P, U)
    MESS_NEW = C.WINFUNCTYPE(I, I, P, P, U, C.c_uint16); MESSAGE = C.WINFUNCTYPE(I, I, P, P, U, U)
    shapes = {
        'NET_DVR_SetDVRMessCallBack': MESS(lambda c, ip, b, n: events.append({'command': c, 'ip': text(ip), 'length': n, 'buffer_hex': C.string_at(b, n).hex()}) or 1),
        'NET_DVR_SetDVRMessCallBack_EX': MESS_EX(lambda c, u, b, n: events.append({'command': c, 'user_id_is_login_handle': u == uid, 'length': n, 'buffer_hex': C.string_at(b, n).hex()}) or 1),
        'NET_DVR_SetDVRMessCallBack_NEW': MESS_NEW(lambda c, ip, b, n, port: events.append({'command': c, 'ip': text(ip), 'length': n, 'port_is_device_port': port == device.port, 'buffer_hex': C.string_at(b, n).hex()}) or 1),
    }
    message = MESSAGE(lambda c, ip, b, n, u: events.append({'command': c, 'ip': text(ip), 'length': n, 'user': u, 'buffer_hex': C.string_at(b, n).hex()}) or 1)
    payload = bytes(random.Random(5).randrange(256) for _ in range(100))
    def arm_and_push():
        while not device.armed.empty():
            device.armed.get_nowait()
        arm = sdk.fn('NET_DVR_SetupAlarmChan_V30', [I], I); close = sdk.fn('NET_DVR_CloseAlarmChan_V30', [I], I)
        handle = arm(uid); conn = device.armed.get(timeout=5); time.sleep(.2)
        conn.sendall(struct.pack('!2I', 108, 104) + payload); time.sleep(.5); close(handle); time.sleep(.2)
    legacy = {}
    for name, function in shapes.items():
        events.clear(); ok = sdk.fn(name, [type(function)], I)(function); error = e(); arm_and_push()
        legacy[name] = {'set': [ok, error], 'events': list(events)}; sdk.fn(name, [P], I)(None)
    events.clear(); ok = sdk.fn('NET_DVR_SetDVRMessageCallBack', [MESSAGE, U], I)(message, 0x1234); error = e(); arm_and_push()
    legacy['NET_DVR_SetDVRMessageCallBack'] = {'set': [ok, error], 'events': list(events)}
    sdk.fn('NET_DVR_SetDVRMessageCallBack', [P, U], I)(None, 0)
    out['legacy'] = legacy; out['push_payload_hex'] = payload.hex()
    # one global slot: the last of V31 / legacy setters wins; a V50/V51 slot overrides it
    order = []
    V31 = ac.MSG_V31(lambda c, a, i, n, u: order.append('v31') or 1)
    set_v31 = sdk.fn('NET_DVR_SetDVRMessageCallBack_V31', [ac.MSG_V31, P], I)
    mess = MESS(lambda c, ip, b, n: order.append('mess') or 1); set_mess = sdk.fn('NET_DVR_SetDVRMessCallBack', [MESS], I)
    slot = {}
    order.clear(); set_v31(V31, None); set_mess(mess); arm_and_push(); slot['v31_then_mess'] = list(order)
    order.clear(); set_mess(mess); set_v31(V31, None); arm_and_push(); slot['mess_then_v31'] = list(order)
    v50_cb = ac.MSG(lambda c, a, i, n, u: order.append('v50'))
    order.clear(); sdk.fn('NET_DVR_SetDVRMessageCallBack_V50', [C.c_int, ac.MSG, P], I)(2, v50_cb, None); arm_and_push(); slot['with_v50_slot'] = list(order)
    sdk.fn('NET_DVR_SetDVRMessageCallBack_V50', [C.c_int, P, P], I)(2, None, None); set_v31(ac.MSG_V31(0), None); set_mess(MESS(0))
    out['global_slot'] = slot
    v51 = ac.MSG(lambda c, a, i, n, u: events.append({'command': c & 0xffffffff, 'length': n, 'user': u}))
    setter = sdk.fn('NET_DVR_SetDVRMessageCallBack_V51', [C.c_int, ac.MSG, P], I)
    out['v51_index'] = {index: [setter(index, v51, P(0x99)), e()] for index in (-1, 0, 3, 15, 16)}
    events.clear(); arm_and_push(); out['v51_fanout'] = list(events)
    for index in (0, 3, 15):
        setter(index, ac.MSG(0), None)
    # AlarmSetupRequest: arming request with a 32-byte tail, one-shot
    request = sdk.fn('NET_DVR_AlarmSetupRequest', [I, P], I); setup = {}
    device.take(); setup['null'] = [request(uid, None), e(), [req(p) for _, n, p, _ in device.take()]]
    perturbed = []
    for offset in (0, 4, 8, 16, 31, 39, 64):
        raw = bytearray(256); raw[offset] = 0x5A; device.take()
        perturbed.append([offset, request(uid, C.create_string_buffer(bytes(raw), 256)), e(), [req(p)['tail_hex'] for _, n, p, _ in device.take() if n == ac.ARM]])
    setup['perturbed'] = perturbed
    replies = {}
    for reply_name, reply in (('ack', ACK), ('body8', oracle.frame(1, 1, bytes(8))), ('s0', STATUS['s0']), ('s2', STATUS['s2']), ('close', 'close')):
        device.arm_reply = reply
        while not device.armed.empty():
            device.armed.get_nowait()
        ok = request(uid, C.create_string_buffer(256)); error = e(); time.sleep(.4); state = None
        if reply == ACK and not device.armed.empty():
            conn = device.armed.get_nowait()
            try:
                conn.sendall(struct.pack('!2I', 108, 104) + bytes(100)); time.sleep(.3); conn.sendall(struct.pack('!2I', 8, 2)); state = 'open'
            except OSError:
                state = 'closed_by_sdk'
        replies[reply_name] = [ok, error, state]
    device.arm_reply = ACK; setup['replies'] = replies
    close = sdk.fn('NET_DVR_CloseAlarmChan_V30', [I], I); setup['close_returned_value'] = [close(1), e()]
    out['NET_DVR_AlarmSetupRequest'] = setup
    RESP = C.WINFUNCTYPE(None, P, P, P, P, P); calls = []; response = RESP(lambda *a: calls.append(1))
    response_set = sdk.fn('NET_DVR_SetAlarmSetupResponseCallBack', [I, RESP, P], I)
    out['NET_DVR_SetAlarmSetupResponseCallBack'] = {'set': [response_set(uid, response, P(0x42)), e()], 'set_bad_user': [response_set(-1, response, None), e()]}
    # AlarmJoinedRecord: four 32-bit arguments as BE words on 0x111208
    joined = sdk.fn('NET_DVR_AlarmJoinedRecord', [I, Q, Q, Q, Q], I); cases = []
    for args in ((0x11, 0x22, 0x33, 0x44), (1, 0, 0, 0), (0xAABBCCDD, 0x1122334455667788, 7, 9)):
        device.take(); cases.append({'args': [hex(a) for a in args], 'ok': joined(uid, *args), 'sdk_error': e(),
                                     'requests': [req(p) for _, n, p, _ in device.take() if n == 0x111208]})
    joined_replies = {}
    for reply_name, reply in STATUS.items():
        device.handlers[0x111208] = (lambda packet, reply=reply: reply)
        joined_replies[reply_name] = [joined(uid, 1, 0, 0, 0), e()]
    device.handlers.pop(0x111208, None)
    out['NET_DVR_AlarmJoinedRecord'] = {'cases': cases, 'replies': joined_replies, 'bad_user': [joined(uid + 9, 1, 0, 0, 0), e()]}
    sdk.fn('NET_DVR_Logout', [I], I)(uid); device.close()
    return out


def capture_rearm(sdk, scenario, duration):
    """Automatic re-arming after silence (~35 s) with ACK, refused or closed re-arm, or heartbeats."""
    EXC = C.WINFUNCTYPE(None, U, I, I, P); exceptions = []; t0 = time.monotonic()
    on_exception = EXC(lambda kind, user, handle, ptr: exceptions.append([round(time.monotonic() - t0, 1), kind]))
    sdk.fn('NET_DVR_SetExceptionCallBack_V30', [U, P, EXC, P], I)(0, None, on_exception, None)
    device = ac.Device(); arms = []; count = [0]
    def serve(conn):
        step = 0
        try:
            while True:
                head = oracle.exact(conn, 16)
                if head is None:
                    return
                size = struct.unpack_from('!I', head)[0]; packet = head + (oracle.exact(conn, size - 16) or b'')
                command = struct.unpack_from('!I', packet, 12)[0]
                if command == oracle.LOGIN:
                    conn.sendall(device.login.reply(step, packet)); step += 1; continue
                if command == ac.ARM:
                    count[0] += 1; arms.append(round(time.monotonic() - t0, 1))
                    if scenario == 'refused' and count[0] >= 2:
                        conn.sendall(STATUS['s0']); continue
                    if scenario == 'closed' and count[0] >= 2:
                        return
                    conn.sendall(ACK)
                    if scenario == 'heartbeat':
                        for _ in range(int(duration // 5)):
                            time.sleep(5); conn.sendall(struct.pack('!2I', 8, 2))
                    continue
                conn.sendall(ACK)
        except OSError:
            return
    device._serve = serve
    bench = ac.Bench.__new__(ac.Bench); bench.sdk = sdk; uid = bench.login(device)
    handle = sdk.fn('NET_DVR_SetupAlarmChan_V30', [I], I)(uid)
    time.sleep(duration)
    sdk.fn('NET_DVR_CloseAlarmChan_V30', [I], I)(handle); sdk.fn('NET_DVR_Logout', [I], I)(uid); device.close()
    sdk.fn('NET_DVR_SetExceptionCallBack_V30', [U, P, P, P], I)(0, None, None, None)
    return {'scenario': scenario, 'duration_s': duration, 'arms_at_s': arms, 'exceptions': exceptions}


# ------------------------------------------------------------------ serial receive
def capture_serial_receive(sdk):
    import serial_sdk_capture as sc
    class Device2(sc.SerialDevice):
        def _transparent(self, conn):
            self.serial_open.set(); conn.settimeout(3); time.sleep(.5)
            try:
                for data in self.push:
                    conn.sendall(data); time.sleep(.25)
            except OSError:
                pass
            time.sleep(1)
    device = Device2(); bench = ac.Bench.__new__(ac.Bench); bench.sdk = sdk; uid = bench.login(device)
    V1CB = C.WINFUNCTYPE(None, I, P, U, U); V40CB = C.WINFUNCTYPE(None, I, I, P, U, P); events = []
    v1 = V1CB(lambda h, b, n, u: events.append({'shape': 'v1', 'length': n, 'data_hex': C.string_at(b, n).hex() if n <= 64 else C.string_at(b, n)[:8].hex(), 'user': u}))
    v40 = V40CB(lambda h, ch, b, n, u: events.append({'shape': 'v40', 'channel': ch, 'length': n, 'data_hex': C.string_at(b, n).hex() if n <= 64 else C.string_at(b, n)[:8].hex()}))
    start = sdk.fn('NET_DVR_SerialStart', [I, I, V1CB, U], I); start40 = sdk.fn('NET_DVR_SerialStart_V40', [I, P, I, V40CB, P], I)
    stop = sdk.fn('NET_DVR_SerialStop', [I], I)
    frame = lambda data, kind=20: struct.pack('!2I', 8 + len(data), kind) + data
    pushes = [frame(b''), frame(b'A'), frame(bytes(range(256)) * 4), frame(b'B' * 4000), frame(b'C' * 70000), frame(b'heartbeat?', 2),
              frame(b'type1', 1), struct.pack('<2I', 13, 20) + b'le-20', frame(b'D')]
    sessions = []
    for shape, kind, number in (('v1', 1, 0), ('v1', 2, 0), ('v40', 1, 0), ('v40', 2, 5)):
        device.serial_open.clear(); events.clear(); device.push = pushes
        if shape == 'v1':
            handle = start(uid, kind, v1, 0x55)
        else:
            abi = bytearray(264); struct.pack_into('<IIB', abi, 0, 264, kind, number)
            handle = start40(uid, C.create_string_buffer(bytes(abi), 264), 264, v40, None)
        device.serial_open.wait(3); time.sleep(.5 + .25 * len(pushes) + .8)
        sessions.append({'shape': shape, 'serial_type': kind, 'serial_number': number, 'handle_ok': handle >= 0, 'events': list(events)})
        stop(handle); time.sleep(.3)
    # type scan 0..63 in one session (each frame carries its own type word)
    scan_events = []
    v1s = V1CB(lambda h, b, n, u: scan_events.append(C.string_at(b, n)))
    device.push = [frame(struct.pack('!I', t) + b'xyz', t) for t in range(64)]; device.serial_open.clear()
    handle = start(uid, 1, v1s, 0); device.serial_open.wait(3); time.sleep(.5 + .25 * 64 + .5); stop(handle)
    sdk.fn('NET_DVR_Logout', [I], I)(uid); device.close()
    return {'pushes_hex': [p.hex() if len(p) <= 96 else p[:16].hex() + '...len%d' % len(p) for p in pushes], 'sessions': sessions,
            'type_scan_delivered': sorted({struct.unpack_from('!I', x)[0] for x in scan_events if len(x) >= 4})}


# ------------------------------------------------------------------ playback remaining
def capture_playback(bench):
    sdk = bench.sdk; out = {}; e = bench.error
    new = sdk.fn('NET_DVR_PlayBackByTime_NEW', [I, I, P, P, Q, Q], I); cases = []
    for channel, fifth, sixth in ((1, 0, 0), (1, 0x11223344, 0x55667788), (3, 1, 2)):
        with Device({0x3010c: reply_with(ACK)}) as device, sdk.login(device) as uid:
            device.take(); handle = new(uid, channel, pe.buffer(pe.nt(pe.START)), pe.buffer(pe.nt(pe.END)), fifth, sixth); error = e()
            time.sleep(.2); requests = [r for r in device.taken() if r['command'] == 0x3010c]
            if handle >= 0:
                sdk.fn('NET_DVR_StopPlayBack', [I], I)(handle)
        cases.append({'channel': channel, 'start': pe.t_list(pe.START), 'end': pe.t_list(pe.END), 'arg5': fifth, 'arg6': sixth,
                      'handle_ok': handle >= 0, 'sdk_error': error, 'requests': requests})
    replies = {}
    for reply_name in ('s0', 's2', 'close'):
        with Device({0x3010c: reply_with(STATUS[reply_name])}) as device, sdk.login(device) as uid:
            handle = new(uid, 1, pe.buffer(pe.nt(pe.START)), pe.buffer(pe.nt(pe.END)), 0, 0); replies[reply_name] = [handle >= 0, e()]
    out['NET_DVR_PlayBackByTime_NEW'] = {'cases': cases, 'replies': replies}
    close = sdk.fn('NET_DVR_ClosePlayBack', [I, Q], I); cases = []
    with Device({0x111430: reply_with(ACK)}) as device, sdk.login(device) as uid:
        for value in (0, 9, 0x1234, 0x11223344):
            device.take(); cases.append({'value': value, 'ok': close(uid, value), 'sdk_error': e(), 'requests': device.taken()})
        bad_user = [close(uid + 5, 1), e()]
    replies = {}
    for reply_name, reply in STATUS.items():
        with Device({0x111430: reply_with(reply)}) as device, sdk.login(device) as uid:
            replies[reply_name] = [close(uid, 3), e()]
    out['NET_DVR_ClosePlayBack'] = {'cases': cases, 'replies': replies, 'bad_user': bad_user}
    labels = []
    for run in range(3):
        def on_open(conn, packet, device):
            conn.sendall(ACK)
            def answer(conn, packet):
                if struct.unpack_from('!I', packet, 12)[0] in (0x111156, 0x111154):
                    conn.sendall(ACK)
            device.keep_reading(conn, answer); return False
        with Device({0x30102: on_open}) as device, sdk.login(device) as uid:
            para = ps.VodPara(); para.size = C.sizeof(ps.VodPara); para.id.size = C.sizeof(ps.StreamInfo); para.id.channel = 1
            para.start, para.end = ps.t(pe.START), ps.t(pe.END)
            handle = sdk.fn('NET_DVR_PlayBackByTime_V40', [I, P], I)(uid, C.byref(para))
            when = pe.START.replace(minute=run + 1)
            name = b'label-%d' % run
            label = struct.pack('<I', 112) + pe.nt(when) + bytes([run & 1, 0, 0, 0]) + name.ljust(40, b'\0') + bytes(40)
            identify = C.create_string_buffer(64)
            ok = sdk.fn('NET_DVR_InsertRecordLabel', [I, P, P], I)(handle, pe.buffer(label), identify); error = e(); time.sleep(.4)
            requests = [r for r in device.taken() if r['command'] in (0x111156, 0x111154)]
            sdk.fn('NET_DVR_StopPlayBack', [I], I)(handle)
        labels.append({'time': pe.t_list(when), 'quick_add': run & 1, 'name': name.decode(), 'ok': ok, 'sdk_error': error,
                       'identify_hex': identify.raw.hex(), 'requests': requests})
    out['NET_DVR_InsertRecordLabel'] = labels
    return out


def main():
    parser = argparse.ArgumentParser(description=__doc__.split('\n')[0])
    parser.add_argument('--sdk-dir', required=True, help='SDK copy outside the repository')
    parser.add_argument('--out', default=str(FIXTURE))
    parser.add_argument('--with-rearm', action='store_true', help='also run the automatic re-arming scenarios (about 7 minutes)')
    parser.add_argument('--only', help='comma-separated section names (debug)')
    args = parser.parse_args()
    sdk = oracle.Sdk.load(args.sdk_dir, recv_timeout_ms=3000)
    try:
        with oracle.FakeDevice() as device, sdk.login(device):
            pass
    except oracle.LoginUnavailable as error:
        print('not captured:', error); sdk.cleanup(); return 2
    bench = Bench(sdk)
    sections = [('preview_udp', lambda: capture_preview_udp(bench)), ('preview_multicast', lambda: capture_preview_multicast(bench)),
                ('preview_rtsp', lambda: capture_preview_rtsp(bench)), ('preview_special', lambda: capture_preview_special(bench)), ('preview_handle', lambda: capture_preview_handle(bench)),
                ('preview_device_calls', lambda: capture_preview_device_calls(bench)), ('alarm_listen', lambda: capture_alarm_listen(sdk)),
                ('alarm_functions', lambda: capture_alarm_functions(sdk)), ('serial_receive', lambda: capture_serial_receive(sdk)),
                ('playback', lambda: capture_playback(bench))]
    only = set(args.only.split(',')) if args.only else None
    previous = json.loads(Path(args.out).read_text(encoding='utf-8')) if only and Path(args.out).is_file() else {}
    result = dict(previous, reference_sdk='HCNetSDK V6.1.9.4', dll_sha256=sdk.dll_sha256,
                  bench='loopback fake devices (tools/sdk_oracle.py synthetic login); synthetic inputs only; no multicast sent',
                  compare_limits='auth word and header bytes 24:30 (client MAC) are not recorded')
    try:
        for name, function in sections:
            if only and name not in only:
                continue
            print('capturing', name, flush=True); result[name] = function()
        if args.with_rearm:
            result['alarm_rearm'] = [capture_rearm(sdk, scenario, duration) for scenario, duration in
                                     (('ack', 110), ('refused', 80), ('closed', 80), ('heartbeat', 70))]
    finally:
        sdk.cleanup()
    # Reached only after every requested section completed; temporary file + rename.
    temporary = Path(args.out).with_name(Path(args.out).name + '.partial')
    with open(temporary, 'w', encoding='utf-8', newline='\n') as handle:
        handle.write(json.dumps(result, indent=1, sort_keys=True) + '\n')
    os.replace(temporary, args.out)
    print('captured ->', args.out)
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
