# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Capture what the original HCNetSDK hands to its stream callbacks for synthetic streams.

NOT part of the runtime package and never imported by it. The SDK only talks to loopback
fake devices of tools/sdk_oracle.py (127.0.0.1, ephemeral ports, synthetic login); every
stream byte is generated here (camera_native_stream_remux.PsMuxer, synthetic H.264 /
G.711 payloads, the synthetic pyEzvizApi golden fixtures). No camera, no recording.

    python tools/stream_sdk_capture.py --sdk-dir <folder with HCNetSDK.dll> [--out FILE]

Writes test_stream_sdk_fixtures.json (tests/fixtures/ by default), compared by
test_native_stream_sdk_contract. Black-box only: inputs in, callback outputs recorded.

1. TCP preview (dwLinkMode 0) with IMKH + synthetic PS: SetRealDataCallBack data and
   SetESRealPlayCallBack NET_DVR_PACKET_INFO_EX records (public field offsets).
2. RTP over RTSP (dwLinkMode 4, SETUP with server_port): after PLAY, the data
   connection sends RTP packets in several framings; real-data and SetStandardDataCallBack
   (Ex) deliveries recorded per framing.
   Framings: RTSP interleaved ``$``, BE16 and BE32 length prefixes, bare RTP, and UDP
   datagrams to the SETUP client_port; payloads: MPEG-PS in RTP (MP2P / H264 rtpmap)
   and RFC 6184 single-NAL H.264; with and without echoing the session greeting.
3. The same TCP preview with a hidden play window (hPlayWnd), for the ES callback.
"""
from __future__ import annotations
import argparse
import re
import ctypes as C
import socket
import struct
import sys
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'tools'))
sys.path.insert(0, str(ROOT))
import sdk_oracle as oracle  # noqa: E402
import preview_sdk_capture as pc  # noqa: E402
import fn_preview_alarm_sdk_capture as fa  # noqa: E402
import capture_io as cio  # noqa: E402
from localcamhub_app.cameras.hikvision import camera_native_stream_remux as remux  # noqa: E402
from localcamhub_app.cameras.hikvision import camera_native_stream_header as header  # noqa: E402

FIXTURE = ROOT / 'tests' / 'fixtures' / 'test_stream_sdk_fixtures.json'
I, U, P = C.c_int32, C.c_uint32, C.c_void_p
ACK = oracle.ACK
ES_CALLBACK = C.CFUNCTYPE(None, I, P, P)
STD_CALLBACK = C.CFUNCTYPE(None, I, U, C.POINTER(C.c_uint8), U, U)
STDX_CALLBACK = C.CFUNCTYPE(None, I, U, C.POINTER(C.c_uint8), U, P)
PACKET_INFO_BYTES = 96  # public NET_DVR_PACKET_INFO_EX prefix (x64): fields to byRes2

SPS = bytes.fromhex('000000016742001e')
PPS = bytes.fromhex('0000000168ce06e2')


def idr(n):
    return bytes.fromhex('0000000165888421a0') + bytes([n]) * 24


def p_slice(n):
    return bytes.fromhex('00000001419a02') + bytes([n]) * 16


def synthetic_ps(frames=12, audio=True, gop=6):
    """IMKH + PS of ``frames`` video frames (25 fps) with one 20 ms G.711A PES per frame."""
    muxer = remux.PsMuxer({0xE0: 0x1B, 0xC0: 0x90}); chunks = []
    for n in range(frames):
        pts = 3600 * (n + 1); key = n % gop == 0
        data = SPS + PPS + idr(n) if key else p_slice(n)
        chunk = muxer.frame(0xE0, data, pts=pts, key=key)
        if audio:
            chunk += muxer.frame(0xC0, bytes([0xD5 ^ n]) * 160, pts=pts)
        chunks.append(chunk)
    return header.build_imkh(), chunks


def packet_info(pointer):
    raw = C.string_at(pointer, PACKET_INFO_BYTES)
    width, height, ts, ts_high = struct.unpack_from('<HHII', raw, 0)
    date = struct.unpack_from('<7I', raw, 12)
    frame_num, frame_rate, flag, file_pos, packet_type, packet_size = struct.unpack_from('<6I', raw, 40)
    buffer, = struct.unpack_from('<Q', raw, 64)
    mode, = struct.unpack_from('<I', raw, 76)
    data = C.string_at(buffer, packet_size) if buffer and 0 < packet_size < 1 << 22 else b''
    return {'width': width, 'height': height, 'timestamp': ts, 'timestamp_high': ts_high, 'date': list(date),
            'frame_num': frame_num, 'frame_rate': frame_rate, 'flag': flag, 'file_pos': file_pos,
            'packet_type': packet_type, 'packet_size': packet_size, 'packet_mode': mode, 'data_hex': data.hex()}


def capture_es(sdk):
    """SetRealDataCallBack + SetESRealPlayCallBack on a TCP preview with a synthetic PS."""
    bench = fa.Bench(sdk); set_es = sdk.fn('NET_DVR_SetESRealPlayCallBack', [I, ES_CALLBACK, P], I)
    out = {}
    imkh, chunks = synthetic_ps()
    pyez = bytes.fromhex('000001ba4400040004010001fff8000001e0001c800000000000016742001e0000000168ce06e2'
                         '0000000165888421a0000001c00007800000aacc0001')
    for name, stream in (('synthetic_h264_g711', [1.0, imkh] + [x for c in chunks for x in (.08, c)]),
                         ('pyezvizapi_mpeg_ps_h264', [1.0, imkh] + [x for _ in range(6) for x in (.08, pyez)]),
                         ('no_imkh', [1.0] + [x for c in chunks for x in (.08, c)])):
        es_seen = []; bench.seen.clear()
        @ES_CALLBACK
        def es(handle, info, user):
            try:
                es_seen.append(packet_info(info))
            except Exception as error:  # never let a parsing error cross into the SDK
                es_seen.append({'error': repr(error)})
        result = {}
        def run(uid, handle):
            result['set_es'] = [set_es(handle, es, None), sdk.last_error()]
            time.sleep(len(stream) * .06 + 1.5)
        res, _ = fa.on_handle(bench, run, stream)
        out[name] = {'set_es': result['set_es'], 'sent_hex': [c.hex() for c in stream if isinstance(c, bytes)],
                     'data_callbacks': [(kind, data.hex()) for _, kind, data in bench.seen],
                     'es_callbacks': es_seen}
    return out


def hidden_window():
    """A never-shown STATIC window, only so that the SDK has an hPlayWnd (PlayCtrl path)."""
    user32 = C.WinDLL('user32', use_last_error=True)
    create = user32.CreateWindowExW
    create.argtypes = [U, C.c_wchar_p, C.c_wchar_p, U, I, I, I, I, P, P, P, P]; create.restype = P
    return create(0, 'STATIC', 'stream-bench', 0, 0, 0, 64, 64, None, None, None, None)


def capture_es_window(sdk):
    """Same synthetic PS with a hidden play window: does PlayCtrl feed the ES callback?"""
    bench = fa.Bench(sdk); set_es = sdk.fn('NET_DVR_SetESRealPlayCallBack', [I, ES_CALLBACK, P], I)
    imkh, chunks = synthetic_ps(25)
    stream = [1.0, imkh] + [x for c in chunks for x in (.04, c)]
    es_seen = []; bench.seen.clear(); window = hidden_window()
    @ES_CALLBACK
    def es(handle, info, user):
        try:
            es_seen.append(packet_info(info))
        except Exception as error:
            es_seen.append({'error': repr(error)})
    with fa.tcp_stream_device(stream) as device, sdk.login(device) as uid:
        info = pc.preview_info(); info.hPlayWnd = window
        handle = bench.preview.real_play(uid, C.byref(info), bench.cb, None); error = sdk.last_error() if handle < 0 else 0
        set_result = None
        if handle >= 0:
            set_result = [set_es(handle, es, None), sdk.last_error()]
            time.sleep(4.0); bench.preview.stop(handle)
    return {'window': bool(window), 'handle_ok': handle >= 0, 'sdk_error': error, 'set_es': set_result,
            'data_callback_types': sorted({kind for _, kind, _ in bench.seen}), 'data_callbacks': len(bench.seen),
            'es_callbacks': es_seen}


def rtp(seq, ts, payload, pt=96, marker=False, ssrc=0x11223344):
    return struct.pack('!BBHII', 0x80, (0x80 if marker else 0) | pt, seq & 0xFFFF, ts & 0xFFFFFFFF, ssrc) + payload


def rtp_ps_packets(frames=8):
    """PS (no IMKH) of the synthetic stream split into RTP PT 96 packets of <= 1400 bytes."""
    _, chunks = synthetic_ps(frames, audio=True); packets = []; seq = 1000
    for n, chunk in enumerate(chunks):
        pieces = [chunk[i:i + 1400] for i in range(0, len(chunk), 1400)]
        for k, piece in enumerate(pieces):
            packets.append(rtp(seq, 3600 * (n + 1), piece, marker=k == len(pieces) - 1)); seq += 1
    return packets


def rtp_h264_packets(frames=8, gop=6):
    """RFC 6184 single-NAL RTP packets (PT 96) of the same synthetic H.264 frames."""
    packets = []; seq = 2000
    for n in range(frames):
        nals = [SPS[4:], PPS[4:], idr(n)[4:]] if n % gop == 0 else [p_slice(n)[4:]]
        for k, nal in enumerate(nals):
            packets.append(rtp(seq, 3600 * (n + 1), nal, marker=k == len(nals) - 1)); seq += 1
    return packets


FRAMINGS = {
    'interleaved_dollar': lambda p: b'$\0' + struct.pack('!H', len(p)) + p,
    'be16_length': lambda p: struct.pack('!H', len(p)) + p,
    'be32_length': lambda p: struct.pack('!I', len(p)) + p,
    'raw_rtp': lambda p: p,
    'udp_client_port': lambda p: p,  # datagrams to 127.0.0.1:<client_port of the SETUP>
}


def capture_rtsp(sdk, cases=None):
    """dwLinkMode 4 with server_port: data sent only after the SDK's PLAY."""
    bench = fa.Bench(sdk); out = {}
    sset = sdk.fn('NET_DVR_SetStandardDataCallBack', [I, STD_CALLBACK, U], I)
    ssetx = sdk.fn('NET_DVR_SetStandardDataCallBackEx', [I, STDX_CALLBACK, P], I)
    imkh = header.build_imkh()
    sdp_template = ('v=0\r\no=- 1 0 IN IP4 0.0.0.0\r\ns=Synthetic Media Server\r\ne=NONE\r\nc=IN IP4 0.0.0.0\r\nt=0 0\r\na=control:*\r\n'
           'a=range:npt=now-\r\nm=video 0 RTP/AVP 96\r\na=rtpmap:96 H264/90000\r\na=control:trackID=1\r\n'
           'a=Media_header:MEDIAINFO=%s;\r\na=appversion:1.0\r\n' % imkh.hex().upper())
    payloads = {'ps': ('MP2P', rtp_ps_packets()), 'ps_h264map': ('H264', rtp_ps_packets()), 'h264': ('H264', rtp_h264_packets())}
    cases = cases or [(f, 'ps_h264map', None) for f in FRAMINGS]
    for framing, payload, greet_reply in cases:
        wrap = FRAMINGS[framing]; encoding, packets = payloads[payload]
        name = '%s/%s%s' % (framing, payload, '/greet_' + greet_reply.hex() if greet_reply else '')
        sdp = sdp_template.replace('H264/90000', encoding + '/90000')
        played = threading.Event(); client_ports = []; data_log = []; rtsp_log = []; std = []; stdx = []
        data_server = socket.socket(); data_server.bind((oracle.LOOPBACK, 0)); data_server.listen(2)
        data_port = data_server.getsockname()[1]
        rtsp_server = socket.socket(); rtsp_server.bind((oracle.LOOPBACK, 0)); rtsp_server.listen(2)
        rtsp_port = rtsp_server.getsockname()[1]

        def data_serve():
            try:
                conn, address = data_server.accept()
            except OSError:
                return
            conn.settimeout(5)
            try:
                data_log.append(('greeting', conn.recv(64).hex()))
                if greet_reply:
                    conn.sendall(greet_reply)
                if not played.wait(5):
                    data_log.append(('no_play',)); return
                time.sleep(.3)
                udp = socket.socket(socket.AF_INET, socket.SOCK_DGRAM) if framing == 'udp_client_port' else None
                for packet in packets:
                    if udp is not None:
                        udp.sendto(packet, (oracle.LOOPBACK, client_ports[0]))
                    else:
                        conn.sendall(wrap(packet))
                    time.sleep(.03)
                if udp is not None:
                    udp.close()
                data_log.append(('sent', len(packets)))
                time.sleep(2.5)
            except OSError:
                data_log.append(('error',))
            finally:
                conn.close()

        def rtsp_serve():
            try:
                conn, address = rtsp_server.accept()
            except OSError:
                return
            conn.settimeout(8); buffer = b''
            try:
                while True:
                    chunk = conn.recv(65536)
                    if not chunk:
                        return
                    buffer += chunk
                    while b'\r\n\r\n' in buffer:
                        head, buffer = buffer.split(b'\r\n\r\n', 1); text = head.decode('latin1')
                        method = text.split(' ', 1)[0]; url = text.split(' ')[1].rstrip('/') + '/'
                        rtsp_log.append(method)
                        found = re.search(r'client_port=(\d+)', text)
                        if method == 'SETUP' and found:
                            client_ports.append(int(found.group(1)))
                        cseq = next((l.split(':', 1)[1].strip() for l in text.split('\r\n') if l.lower().startswith('cseq')), '0')
                        if method == 'DESCRIBE':
                            reply = ('RTSP/1.0 200 OK\r\nCSeq: %s\r\nContent-Type: application/sdp\r\nContent-Base: %s\r\n'
                                     'Content-Length: %d\r\n\r\n%s' % (cseq, url, len(sdp), sdp))
                        elif method == 'SETUP':
                            reply = ('RTSP/1.0 200 OK\r\nCSeq: %s\r\nSession: 12345678;timeout=60\r\nTransport: RTP/AVP/TCP;unicast;'
                                     'server_port=%d-%d;ssrc=11223344\r\n\r\n' % (cseq, data_port, data_port + 1))
                        else:
                            reply = 'RTSP/1.0 200 OK\r\nCSeq: %s\r\nSession: 12345678\r\n\r\n' % cseq
                        conn.sendall(reply.encode())
                        if method == 'PLAY':
                            played.set()
            except OSError:
                return
            finally:
                conn.close()

        threads = [threading.Thread(target=data_serve, daemon=True), threading.Thread(target=rtsp_serve, daemon=True)]
        for thread in threads:
            thread.start()
        bench.seen.clear()
        std_cb = STD_CALLBACK(lambda h, kind, buf, size, user: std.append((kind, C.string_at(buf, size).hex(), user)))
        stdx_cb = STDX_CALLBACK(lambda h, kind, buf, size, user: stdx.append((kind, C.string_at(buf, size).hex())))
        port_reply = lambda conn, packet, device: conn.sendall(oracle.frame(1, 1, struct.pack('!IH', 60, rtsp_port) + bytes(54)))
        with fa.Device({0x20c04: port_reply}) as device, sdk.login(device) as uid:
            handle = bench.preview.real_play(uid, C.byref(pc.preview_info(link=4)), bench.cb, None)
            error = sdk.last_error() if handle < 0 else 0; sets = []
            if handle >= 0:
                sets = [sset(handle, std_cb, 7), sdk.last_error(), ssetx(handle, stdx_cb, None), sdk.last_error()]
                time.sleep(len(packets) * .03 + 4.0)
                bench.preview.stop(handle); time.sleep(.5)
        data_server.close(); rtsp_server.close()
        out[name] = {'handle_ok': handle >= 0, 'sdk_error': error, 'set_standard': sets, 'rtsp_methods': rtsp_log,
                        'data_connection': data_log, 'data_callbacks': [(kind, data.hex()) for _, kind, data in bench.seen],
                        'standard_callbacks': std, 'standard_ex_callbacks': stdx}
    out['sent_rtp_hex'] = {name: [p.hex() for p in packets] for name, (_, packets) in payloads.items()}
    return out


RTSP_MATRIX = ([(f, k, g) for f in ('interleaved_dollar', 'be16_length') for k in ('ps', 'h264')
                for g in (None, bytes.fromhex('00bc614e'))]
               + [(f, k, None) for f in ('be32_length', 'raw_rtp', 'udp_client_port') for k in ('ps', 'h264')])


def capture(sdk):
    result = {'reference_sdk': 'HCNetSDK V6.1.9.4', 'dll_sha256': sdk.dll_sha256,
              'login': 'synthetic (tools/sdk_oracle.SyntheticLogin)', 'inputs': 'synthetic only, loopback fake devices'}
    result['es_preview'] = capture_es(sdk)
    result['es_window'] = capture_es_window(sdk)
    result['rtsp_data_plane'] = capture_rtsp(sdk, RTSP_MATRIX)
    return result


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split('\n')[0])
    parser.add_argument('--sdk-dir', required=True, help='SDK copy outside the repository')
    parser.add_argument('--out', default=str(FIXTURE))
    parser.add_argument('--only', choices=('es', 'es_window', 'rtsp'))
    args = parser.parse_args(argv)
    sdk = oracle.Sdk.load(args.sdk_dir, recv_timeout_ms=2000)
    try:
        with oracle.FakeDevice() as device, sdk.login(device):
            pass
    except oracle.LoginUnavailable as error:
        sdk.cleanup(); return cio.login_failed(error)
    try:
        if args.only == 'es':
            result = {'es_preview': capture_es(sdk)}
        elif args.only == 'es_window':
            result = {'es_window': capture_es_window(sdk)}
        elif args.only == 'rtsp':
            result = {'rtsp_data_plane': capture_rtsp(sdk, RTSP_MATRIX)}
        else:
            result = capture(sdk)
    finally:
        sdk.cleanup()
    cio.write_json_atomic(args.out, result, indent=1, sort_keys=True)
    print('captured ->', args.out)
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
