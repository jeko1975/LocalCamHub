# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Capture what the original HCNetSDK sends for live preview, key frames and device JPEG.

NOT part of the runtime package and never imported by it. The SDK only ever talks to
the loopback fake device of tools/sdk_oracle.py (127.0.0.1, ephemeral port); every
input is synthetic. Relay mode is not offered here: no camera is ever contacted.

    python tools/preview_sdk_capture.py --sdk-dir <folder with HCNetSDK.dll> [--out FILE]

Writes test_preview_sdk_capture_fixtures.json (tests/fixtures/ by default), which
test_native_preview_contract compares with camera_native_preview. When the bench
login is refused it prints "not captured" and exits 2 without writing anything.

Recorded per request: command word, size, tail and the channel word at bytes 30:32.
Never recorded: the auth word and bytes 24:30 (the SDK puts the bench PC's MAC
there; the native client sends zeros), nor any login material.
"""
import argparse
import ctypes as C
import json
from pathlib import Path
import struct
import sys
import threading
import time

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'tools'))
sys.path.insert(0, str(ROOT))
import sdk_oracle as oracle  # noqa: E402
import capture_io as cio  # noqa: E402

FIXTURE = ROOT / 'tests' / 'fixtures' / 'test_preview_sdk_capture_fixtures.json'
OPEN_TCP, OPEN_UDP, HEARTBEAT, JPEG, KEY_MAIN, KEY_SUB = 0x30000, 0x30001, 0x30006, 0x30009, 0x90100, 0x90101
IMKH = b'IMKH' + bytes(range(1, 37))  # synthetic 40-byte system header, not a camera header
PS_PACK = (b'\0\0\1\xba' + bytes((0x44, 0, 4, 0, 4, 1, 0, 0, 3, 0xF8))
           + b'\0\0\1\xe0\0\x0d\x80\x80\x05\x21\0\x01\0\x01' + b'\0\0\0\1\x65')
SYNTHETIC_JPEG_SIZE = (16, 16)


class PREVIEWINFO(C.Structure):
    """NET_DVR_PREVIEWINFO as documented publicly (x64 default alignment)."""
    _fields_ = [('lChannel', C.c_int32), ('dwStreamType', C.c_uint32), ('dwLinkMode', C.c_uint32), ('hPlayWnd', C.c_void_p),
                ('bBlocked', C.c_uint32), ('bPassbackRecord', C.c_uint32), ('byPreviewMode', C.c_uint8),
                ('byStreamID', C.c_uint8 * 32), ('byProtoType', C.c_uint8), ('byRes1', C.c_uint8),
                ('byVideoCodingType', C.c_uint8), ('dwDisplayBufNum', C.c_uint32), ('byNPQMode', C.c_uint8),
                ('byRecvMetaData', C.c_uint8), ('byDataType', C.c_uint8), ('byRes', C.c_uint8 * 213)]


class JPEGPARA(C.Structure):
    _fields_ = [('wPicSize', C.c_uint16), ('wPicQuality', C.c_uint16)]


REALDATA = C.CFUNCTYPE(None, C.c_int32, C.c_uint32, C.POINTER(C.c_uint8), C.c_uint32, C.c_void_p)


def fields(packet, t0=None, at=None):
    item = {'command': struct.unpack_from('!I', packet, 12)[0], 'size': len(packet), 'family': struct.unpack_from('!I', packet, 4)[0],
            'channel_30_32': struct.unpack_from('!H', packet, 30)[0], 'tail_hex': packet[32:].hex()}
    if t0 is not None:
        item['t'] = round(at - t0, 2)
    return item


class StreamingDevice(oracle.FakeDevice):
    """FakeDevice whose preview handler streams from a thread while requests keep being read."""
    def __init__(self, *, open_reply, stream=(), **options):
        super().__init__(**options); self.open_reply = open_reply; self.stream = list(stream); self.closed_at = None

    def _serve(self, conn):
        state = {'login_step': 0, 'preview': False}
        conn.settimeout(30)
        try:
            while True:
                head = oracle.exact(conn, 16)
                if head is None:
                    if state['preview']:
                        with self.lock:
                            self.closed_at = time.monotonic()
                    return
                size = struct.unpack_from('!I', head)[0]
                if not 16 <= size <= 1024 ** 2:
                    return
                packet = head + (oracle.exact(conn, size - 16) or b'')
                command = struct.unpack_from('!I', packet, 12)[0]
                with self.lock:
                    self.requests.append((time.monotonic(), command, packet))
                if command == oracle.LOGIN:
                    conn.sendall(self.login.reply(state['login_step'], packet)); state['login_step'] += 1; continue
                if command in (OPEN_TCP, OPEN_UDP):
                    if self.open_reply is None:
                        return
                    conn.sendall(self.open_reply); state['preview'] = True
                    threading.Thread(target=self._pump, args=(conn,), daemon=True).start(); continue
                if command == HEARTBEAT:
                    continue  # no reply: the SDK forwards any reply bytes as stream data
                handler = self.handlers.get(command)
                reply = handler(packet, self) if handler else self.default
                if reply is None:
                    return
                conn.sendall(reply)
        except OSError:
            if state['preview']:
                with self.lock:
                    self.closed_at = self.closed_at or time.monotonic()
            return
        finally:
            try:
                conn.close()
            except OSError:
                pass

    def _pump(self, conn):
        try:
            for item in self.stream:
                if isinstance(item, (int, float)):
                    time.sleep(item)
                else:
                    conn.sendall(item)
        except OSError:
            pass


def preview_info(channel=1, stream=0, link=0, passback=0):
    info = PREVIEWINFO(); info.lChannel = channel; info.dwStreamType = stream; info.dwLinkMode = link
    info.bBlocked = 1; info.bPassbackRecord = passback
    return info


class Bench:
    def __init__(self, sdk):
        self.sdk = sdk
        self.real_play = sdk.fn('NET_DVR_RealPlay_V40', [C.c_int32, C.POINTER(PREVIEWINFO), REALDATA, C.c_void_p], C.c_int32)
        self.stop = sdk.fn('NET_DVR_StopRealPlay', [C.c_int32], C.c_int32)
        self.set_callback = sdk.fn('NET_DVR_SetRealDataCallBack', [C.c_int32, REALDATA, C.c_uint32], C.c_int32)

    def session(self, device):
        return self.sdk.login(device)


def synthetic_jpeg():
    from io import BytesIO
    from PIL import Image
    out = BytesIO(); Image.new('RGB', SYNTHETIC_JPEG_SIZE, (20, 40, 60)).save(out, format='JPEG')
    return out.getvalue()


def capture(sdk):
    bench = Bench(sdk); result = {'reference_sdk': 'HCNetSDK V6.1.9.4', 'dll_sha256': sdk.dll_sha256,
                                  'login': 'synthetic (tools/sdk_oracle.SyntheticLogin)', 'inputs': 'synthetic only'}
    ack = struct.pack('!4I', 16, 1, 1, 0)

    # 1. OPEN serializer for the documented PREVIEWINFO inputs.
    opens = []
    for channel, stream, link, passback in ((1, 0, 0, 0), (1, 1, 0, 0), (1, 2, 0, 0), (2, 0, 0, 0), (2, 1, 0, 0),
                                            (64, 2, 0, 0), (1, 0, 0, 1), (1, 0, 1, 0)):
        with StreamingDevice(open_reply=ack) as device, bench.session(device) as uid:
            device.take()
            handle = bench.real_play(uid, C.byref(preview_info(channel, stream, link, passback)), REALDATA(0), None)
            error = sdk.last_error() if handle < 0 else 0
            if handle >= 0:
                bench.stop(handle)
            time.sleep(.2)
            packets = [fields(p) for p in device.take() if struct.unpack_from('!I', p, 12)[0] in (OPEN_TCP, OPEN_UDP)]
            opens.append({'channel': channel, 'stream_type': stream, 'link_mode': link, 'passback_record': passback,
                          'handle_ok': handle >= 0, 'sdk_error': error, 'requests': packets})
    result['open'] = opens

    # 2. OPEN replies the SDK accepts or refuses (synthetic reply shapes).
    replies = []
    for name, reply in (('ack_1', ack), ('ack_29', struct.pack('!4I', 16, 0x29000000, 1, 0)),
                        ('status0', struct.pack('!4I', 16, 1, 0, 0)), ('status2', struct.pack('!4I', 16, 1, 2, 0)),
                        ('status23', struct.pack('!4I', 16, 1, 23, 0)), ('close', None)):
        with StreamingDevice(open_reply=reply) as device, bench.session(device) as uid:
            handle = bench.real_play(uid, C.byref(preview_info()), REALDATA(0), None)
            error = sdk.last_error() if handle < 0 else 0
            if handle >= 0:
                bench.stop(handle)
            replies.append({'reply': name, 'reply_hex': reply.hex() if reply else None, 'handle_ok': handle >= 0, 'sdk_error': error})
    result['open_replies'] = replies

    # 3. Stream delivery, heartbeat and stop: raw bytes after the ACK, read concurrently.
    seen = []
    @REALDATA
    def collect(handle, kind, buffer, size, user):
        seen.append((time.monotonic(), kind, C.string_at(buffer, size)))
    chunks = [IMKH] + [PS_PACK] * 3
    stream = [.3, chunks[0], .3, chunks[1], .3, chunks[2], .3, chunks[3]] + [x for _ in range(40) for x in (.3, PS_PACK)]
    with StreamingDevice(open_reply=ack, stream=stream) as device, bench.session(device) as uid:
        device.take(); t0 = time.monotonic()
        handle = bench.real_play(uid, C.byref(preview_info()), collect, None)
        time.sleep(14)
        stop_at = time.monotonic(); stopped = bench.stop(handle) if handle >= 0 else 0
        time.sleep(1.5)
        with device.lock:
            requests = [fields(p, t0, at) for at, n, p in device.requests if n != oracle.LOGIN]
            closed = None if device.closed_at is None else round(device.closed_at - stop_at, 2)
    sent = b''.join(chunks) + PS_PACK * 40
    received = b''.join(data for _, _, data in seen)
    result['stream'] = {
        'sent_chunks_hex': [c.hex() for c in chunks], 'extra_pack_count': 40, 'handle_ok': handle >= 0, 'stop_ok': bool(stopped),
        'callback_types': sorted({kind for _, kind, _ in seen}), 'callback_count': len(seen),
        'first_callbacks_hex': [data.hex() for _, _, data in seen[:4]],
        'received_is_prefix_of_sent': sent.startswith(received), 'received_bytes': len(received),
        'requests': requests, 'connection_closed_after_stop_s': closed,
        'heartbeat_times_s': [r['t'] for r in requests if r['command'] == HEARTBEAT]}

    # 4. Late SetRealDataCallBack: does the SDK replay a header?
    late = []
    @REALDATA
    def late_cb(handle, kind, buffer, size, user):
        late.append((kind, C.string_at(buffer, size)))
    with StreamingDevice(open_reply=ack, stream=[.2, IMKH, .2, PS_PACK, 1.0, PS_PACK]) as device, bench.session(device) as uid:
        handle = bench.real_play(uid, C.byref(preview_info()), REALDATA(0), None)
        time.sleep(.8); ok = bench.set_callback(handle, late_cb, 0) if handle >= 0 else 0
        time.sleep(1.2)
        if handle >= 0:
            bench.stop(handle)
    result['late_callback'] = {'set_ok': bool(ok), 'deliveries': [(kind, data.hex()) for kind, data in late]}

    # 5. Key frames.
    keys = []
    for name, word in (('NET_DVR_MakeKeyFrame', KEY_MAIN), ('NET_DVR_MakeKeyFrameSub', KEY_SUB)):
        function = sdk.fn(name, [C.c_int32, C.c_int32], C.c_int32)
        for reply_name, reply in (('ack_1', ack), ('status0', struct.pack('!4I', 16, 1, 0, 0)),
                                  ('status2', struct.pack('!4I', 16, 1, 2, 0)), ('close', None)):
            for channel in (1, 2):
                handlers = {word: (lambda packet, device, reply=reply: reply)}
                with oracle.FakeDevice(handlers) as device, bench.session(device) as uid:
                    device.take(); ok = function(uid, channel); error = sdk.last_error() if not ok else 0
                    keys.append({'function': name, 'channel': channel, 'reply': reply_name, 'ok': bool(ok), 'sdk_error': error,
                                 'requests': [fields(p) for p in device.take()]})
    result['key_frame'] = keys

    # 6. Device JPEG capture.
    picture = synthetic_jpeg(); jpegs = []
    capture_new = sdk.fn('NET_DVR_CaptureJPEGPicture_NEW', [C.c_int32, C.c_int32, C.POINTER(JPEGPARA), C.c_void_p, C.c_uint32,
                                                           C.POINTER(C.c_uint32)], C.c_int32)
    for reply_name, reply in (('jpeg_body', oracle.frame(1, 1, picture)), ('empty_ack', ack),
                              ('status0', struct.pack('!4I', 16, 1, 0, 0)), ('status2', struct.pack('!4I', 16, 1, 2, 0))):
        for channel, size, quality in ((1, 0xFF, 0), (2, 9, 2), (1, 0, 1)):
            with oracle.FakeDevice({JPEG: (lambda packet, device, reply=reply: reply)}) as device, bench.session(device) as uid:
                device.take(); para = JPEGPARA(size, quality); buffer = C.create_string_buffer(1 << 20); returned = C.c_uint32(0)
                ok = capture_new(uid, channel, C.byref(para), buffer, len(buffer), C.byref(returned))
                error = sdk.last_error() if not ok else 0
                jpegs.append({'channel': channel, 'pic_size': size, 'pic_quality': quality, 'reply': reply_name, 'ok': bool(ok),
                              'sdk_error': error, 'returned': returned.value,
                              'returned_equals_reply_body': buffer.raw[:returned.value] == (picture if reply_name == 'jpeg_body' else b''),
                              'requests': [fields(p) for p in device.take()]})
    result['jpeg'] = jpegs
    result['synthetic_jpeg_hex'] = picture.hex()

    # 7. SaveRealData without a play window (records the outcome only).
    with StreamingDevice(open_reply=ack, stream=[.3, IMKH, .3, PS_PACK, .3, PS_PACK]) as device, bench.session(device) as uid:
        handle = bench.real_play(uid, C.byref(preview_info()), REALDATA(0), None)
        target = Path(sdk.folder) / 'captures' / 'preview_save_probe.bin'
        target.parent.mkdir(exist_ok=True)
        if target.exists():
            target.unlink()
        saved = sdk.fn('NET_DVR_SaveRealData', [C.c_int32, C.c_char_p], C.c_int32)(handle, str(target).encode('mbcs'))
        save_error = sdk.last_error() if not saved else 0
        time.sleep(1.5)
        sdk.fn('NET_DVR_StopSaveRealData', [C.c_int32], C.c_int32)(handle)
        bench.stop(handle)
        content = target.read_bytes() if target.exists() else None
        if target.exists():
            target.unlink()
    result['save_real_data'] = {'ok': bool(saved), 'sdk_error': save_error,
                                'file_bytes': None if content is None else len(content)}

    # 8. Wire words of the family's GET identifiers (synthetic empty ACK reply).
    gets = []
    get_config = sdk.fn('NET_DVR_GetDVRConfig', [C.c_int32, C.c_uint32, C.c_int32, C.c_void_p, C.c_uint32, C.POINTER(C.c_uint32)], C.c_int32)
    inventory = json.loads((ROOT / 'docs' / 'sdk-api-inventory.json').read_text(encoding='utf-8'))
    identifiers = {c['name']: c.get('reference_identifiers', []) for c in inventory['configuration_commands']}
    names = [name for kind, name, _ in sdk_families_names('preview') if kind == 'command' and '_GET_' in name]
    for name in names:
        values = identifiers.get(name) or []
        if len(values) != 1 or not values[0].isdigit():
            gets.append({'name': name, 'skipped': 'identifier not numeric'}); continue
        with oracle.FakeDevice() as device, bench.session(device) as uid:
            device.take(); buffer = C.create_string_buffer(65536); returned = C.c_uint32(0)
            try:
                ok = get_config(uid, int(values[0]), 1, buffer, len(buffer), C.byref(returned))
            except OSError:  # some identifiers dereference an input structure this generic call does not pass
                gets.append({'name': name, 'identifier': int(values[0]), 'sdk_exception': 'access violation',
                             'requests': [fields(p) for p in device.take()]}); continue
            gets.append({'name': name, 'identifier': int(values[0]), 'ok': bool(ok), 'sdk_error': sdk.last_error() if not ok else 0,
                         'requests': [fields(p) for p in device.take()]})
    result['get_identifiers'] = gets
    return result


def sdk_families_names(family):
    import sdk_families
    return sdk_families.names(family) if hasattr(sdk_families, 'names') else _names_from_cli(family)


def _names_from_cli(family):
    import subprocess
    output = subprocess.run([sys.executable, str(ROOT / 'tools' / 'sdk_families.py'), 'list', family],
                            capture_output=True, text=True, check=True).stdout
    return [tuple(line.split(None, 2) + [''])[:3] for line in output.splitlines() if line.strip()]


def build_parser():
    parser = argparse.ArgumentParser(description=__doc__.split('\n')[0])
    parser.add_argument('--sdk-dir', required=True, help='SDK copy outside the repository')
    parser.add_argument('--out', default=str(FIXTURE))
    return parser


def main(argv=None):
    args = build_parser().parse_args(argv)
    sdk = oracle.Sdk.load(args.sdk_dir, recv_timeout_ms=2000)
    try:
        with oracle.FakeDevice() as device, sdk.login(device):
            pass
    except oracle.LoginUnavailable as error:
        sdk.cleanup(); return cio.login_failed(error)
    try:
        result = capture(sdk)
    finally:
        sdk.cleanup()
    cio.write_json_atomic(args.out, result, indent=1, sort_keys=True)
    print('captured ->', args.out)
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
