# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Capture what the original HCNetSDK sends for the playback family, on a loopback fake.

NOT part of the runtime package and never imported by it. Uses tools/sdk_oracle.py:
the SDK logs in to 127.0.0.1 (synthetic login) and every request is answered by the
fake device with synthetic data. No camera or other host is contacted.

    python tools/playback_sdk_capture.py capture --sdk-dir <folder with HCNetSDK.dll>
    python tools/playback_sdk_capture.py compare

``capture`` writes test_playback_sdk_fixtures.json (synthetic inputs, captured request
tails, the SDK's own decoding of synthetic replies). ``compare`` checks the native
serializers/parsers of camera_native_playback against it; the unit test
test_native_playback_sdk_fixtures does the same automatically. Header bytes 8:12 (auth
word) and 24:30 (client MAC) of SDK requests are bench-specific and never compared.
If the SDK refuses the bench login the script prints "not captured", writes nothing and exits 2.
"""
import argparse
import ctypes as C
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import struct
import sys
import tempfile
import threading
import time

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT)); sys.path.insert(0, str(ROOT / 'tools'))
import sdk_oracle as oracle  # noqa: E402
import capture_io as cio  # noqa: E402
from localcamhub_app.cameras.hikvision import camera_native_playback as wire  # noqa: E402

FIXTURE = ROOT / 'tests' / 'fixtures' / 'test_playback_sdk_fixtures.json'
I32, U32, U8 = oracle.I32, oracle.U32, oracle.U8
VOID = C.c_void_p
START = datetime(2026, 5, 4, 10, 0, 0)
END = datetime(2026, 5, 4, 10, 5, 0)
SYSTEM = b'IMKH' + bytes(range(1, 37))
MEDIA = bytes(range(256)) * 24
EXTRA = bytes(range(0x41, 0x41 + 36))  # distinct bytes: shows where the SDK reads each field
CARD = b'CARD0123456789ABCDEFGHIJKLMNOPQR'  # 32 synthetic bytes


class Time(C.Structure):
    _fields_ = [(n, U32) for n in ('year', 'month', 'day', 'hour', 'minute', 'second')]


def t(value):
    return Time(value.year, value.month, value.day, value.hour, value.minute, value.second)


def t_dict(value):
    return [value.year, value.month, value.day, value.hour, value.minute, value.second]


class FileCond(C.Structure):  # NET_DVR_FILECOND (V30 search condition)
    _fields_ = [('channel', I32), ('type', U32), ('locked', U32), ('use_card', U32), ('card', U8 * 32), ('start', Time), ('end', Time)]


class FileCondV40(C.Structure):  # NET_DVR_FILECOND_V40 prefix + generous zero tail
    _fields_ = FileCond._fields_ + [('draw', U8), ('find_type', U8), ('quick', U8), ('special', U8), ('volume', U32),
                                    ('guid', U8 * 16), ('union', U8 * 8), ('stream', U8), ('audio', U8), ('res', U8 * 256)]


class FindDataV30(C.Structure):
    _fields_ = [('name', C.c_char * 100), ('start', Time), ('end', Time), ('size', U32), ('card', U8 * 32),
                ('locked', U8), ('type', U8), ('res', U8 * 2)]


class FindDataV40(C.Structure):
    _fields_ = [('name', C.c_char * 100), ('start', Time), ('end', Time), ('size', U32), ('card', U8 * 32),
                ('locked', U8), ('type', U8), ('quick', U8), ('res', U8), ('index', U32), ('stream', U8), ('res1', U8 * 255)]


class FindData(C.Structure):  # legacy NET_DVR_FIND_DATA
    _fields_ = [('name', C.c_char * 100), ('start', Time), ('end', Time), ('size', U32), ('res', U8 * 64)]


class PlayCond(C.Structure):  # NET_DVR_PLAYCOND
    _fields_ = [('channel', U32), ('start', Time), ('end', Time), ('draw', U8), ('stream', U8), ('stream_id', U8 * 32),
                ('course', U8), ('download', U8), ('optimal', U8), ('format', U8), ('res', U8 * 26)]


class StreamInfo(C.Structure):
    _fields_ = [('size', U32), ('id', U8 * 32), ('channel', U32), ('res', U8 * 32)]


class VodPara(C.Structure):  # NET_DVR_VOD_PARA
    _fields_ = [('size', U32), ('id', StreamInfo), ('start', Time), ('end', Time), ('hwnd', VOID), ('draw', U8), ('volume_type', U8),
                ('volume_num', U8), ('stream', U8), ('file_index', U32), ('audio', U8), ('course', U8), ('download', U8),
                ('optimal', U8), ('async', U8), ('res', U8 * 19)]


def words(value):
    return int(value.replace(tzinfo=timezone.utc).timestamp())


def entry(name, start, end, size, extra=EXTRA):
    return name.ljust(32, b'\0') + struct.pack('!3I', words(start), words(end), size) + extra


ENTRIES = [entry(b'ch01_0001.mp4', START, datetime(2026, 5, 4, 10, 1, 0), 0x12345),
           entry(b'ch01_0002.mp4', datetime(2026, 5, 4, 10, 1, 0), END, 0x6789A, bytes(36))]


# The SDK refuses the size-0 search ACK (error 43) and accepts (16, 1, 1, 0); both
# forms are recorded by probe cases below.
SEARCH_ACK = struct.pack('!4I', 16, 1, 1, 0)


def search_reply(packet, device):
    return [SEARCH_ACK, oracle.block(25), oracle.block(27, struct.pack('!I', len(ENTRIES)) + b''.join(ENTRIES)), oracle.block(26)]


def open_ok(packet, device):
    return oracle.frame(0x29000000, 1)


def open_busy(packet, device):
    return oracle.frame(0x3a000000, 18, bytes(24) + struct.pack('!I', 40))


def media(packet, device):
    chunks = [oracle.block(19, struct.pack('!4I', 0, 0, 0, len(SYSTEM)) + SYSTEM)]
    chunks += [oracle.block(20, MEDIA[i:i + 2048]) for i in range(0, len(MEDIA), 2048)]
    return chunks + [oracle.block(21)]


def media_open(packet, device):
    # Header and two data blocks, no end block: the serving thread stays free to record
    # every control request at the moment it arrives.
    return media(packet, device)[:3]


def media_slow(packet, device):
    chunks = media(packet, device)
    return chunks[:2] + [3.5] + chunks[2:]


def packets_info(packets):
    out = []
    for packet in packets:
        fields = oracle.request_fields(packet)
        out.append({'command': hex(fields['command']), 'family': hex(fields['family']), 'size': fields['size'],
                    'channel_be16': fields['channel_be16'], 'tail_hex': fields['tail'].hex()})
    return out


class Capture:
    def __init__(self, sdk, device, uid, workdir):
        self.sdk, self.device, self.uid, self.workdir = sdk, device, uid, Path(workdir); self.cases = []

    def fn(self, name, args, res=I32):
        return self.sdk.fn(name, args, res)

    def record(self, name, api, inputs, result, extra=None, settle=.4, bool_api=False):
        time.sleep(settle)
        sent = [p for p in self.device.take() if struct.unpack_from('!I', p, 12)[0] not in (oracle.LOGIN, oracle.LOGOUT)]
        failed = (not result) if bool_api else result < 0
        error = self.sdk.last_error() if failed else None
        case = {'name': name, 'api': api, 'inputs': inputs, 'result': result if isinstance(result, (int, bool)) else str(result),
                'sdk_error': error, 'requests': packets_info(sent)}
        case.update(extra or {})
        self.cases.append(case)
        print('%-34s result=%-6s err=%-5s commands=%s' % (name, case['result'], error, [r['command'] for r in case['requests']]))
        return case

    # -- search -----------------------------------------------------------------------
    def find_v30(self, name, channel=1, ftype=0xFF, locked=0xFF, use_card=0, card=b''):
        self.device.handlers[wire.SEARCH] = search_reply
        cond = FileCond(channel, ftype, locked, use_card); cond.start, cond.end = t(START), t(END)
        C.memmove(cond.card, card, len(card))
        find = self.fn('NET_DVR_FindFile_V30', [I32, VOID]); nxt = self.fn('NET_DVR_FindNextFile_V30', [I32, VOID]); close = self.fn('NET_DVR_FindClose_V30', [I32])
        handle = find(self.uid, C.byref(cond)); results = []
        if handle >= 0:
            results = self._drain(nxt, handle, FindDataV30)
            close(handle)
        self.record(name, 'NET_DVR_FindFile_V30', {'channel': channel, 'file_type': ftype, 'lock_state': locked, 'use_card': use_card,
                                                  'card_hex': card.hex(), 'start': t_dict(START), 'end': t_dict(END)}, handle, {'results': results})

    def find_v30_raw(self, name):
        cond = FileCond(1, 0xFF, 0xFF, 0); cond.start, cond.end = t(START), t(END)
        handle = self.fn('NET_DVR_FindFile_V30', [I32, VOID])(self.uid, C.byref(cond))
        if handle >= 0:
            self.fn('NET_DVR_FindClose_V30', [I32])(handle)
        self.record(name, 'probe:search_ack_size0', {'ack': '00000000000000010000000100000000'}, handle)

    def find_v40(self, name, channel=1, ftype=0xFF, locked=0xFF, **fields):
        self.device.handlers[wire.SEARCH] = search_reply
        cond = FileCondV40(); cond.channel, cond.type, cond.locked = channel, ftype, locked; cond.start, cond.end = t(START), t(END)
        for key, value in fields.items():
            setattr(cond, key, value)
        find = self.fn('NET_DVR_FindFile_V40', [I32, VOID]); nxt = self.fn('NET_DVR_FindNextFile_V40', [I32, VOID]); close = self.fn('NET_DVR_FindClose_V30', [I32])
        handle = find(self.uid, C.byref(cond)); results = []
        if handle >= 0:
            results = self._drain(nxt, handle, FindDataV40)
            close(handle)
        self.record(name, 'NET_DVR_FindFile_V40', {'channel': channel, 'file_type': ftype, 'lock_state': locked, 'fields': fields,
                                                  'start': t_dict(START), 'end': t_dict(END)}, handle, {'results': results})

    def find_legacy(self):
        self.device.handlers[wire.SEARCH] = search_reply; self.device.handlers[0x30100] = search_reply
        find = self.fn('NET_DVR_FindFile', [I32, I32, U32, VOID, VOID]); nxt = self.fn('NET_DVR_FindNextFile', [I32, VOID]); close = self.fn('NET_DVR_FindClose', [I32])
        a, b = t(START), t(END); handle = find(self.uid, 1, 0xFF, C.byref(a), C.byref(b)); results = []
        if handle >= 0:
            results = self._drain(nxt, handle, FindData)
            close(handle)
        self.record('find_legacy', 'NET_DVR_FindFile', {'channel': 1, 'file_type': 0xFF, 'start': t_dict(START), 'end': t_dict(END)}, handle, {'results': results})

    def _drain(self, nxt, handle, kind):
        results = []; deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            data = kind(); state = nxt(handle, C.byref(data))
            if state == wire.FIND_IS_FINDING:
                time.sleep(.05); continue
            item = {'state': state}
            if state == wire.FIND_SUCCESS:
                item.update({'name': data.name.decode('latin-1'), 'start': [getattr(data.start, n) for n, _ in Time._fields_],
                             'end': [getattr(data.end, n) for n, _ in Time._fields_], 'size': data.size})
                for field in ('card', 'locked', 'type', 'quick', 'index', 'stream'):
                    if hasattr(data, field):
                        value = getattr(data, field); item[field] = bytes(value).hex() if field == 'card' else value
                results.append(item); continue
            results.append(item); break
        return results

    # -- download ---------------------------------------------------------------------
    def download(self, name, api, opener, inputs, ack=open_ok, reply=media):
        self.device.handlers.update({wire.OPEN_BY_TIME: ack, wire.OPEN_BY_NAME: ack, wire.START: reply, wire.KEEPALIVE: lambda p, d: b''})
        target = self.workdir / (name + '.bin'); target.unlink(missing_ok=True)
        handle = opener(str(target).encode('mbcs'))
        extra = {}
        if handle >= 0:
            control = self.fn('NET_DVR_PlayBackControl_V40', [I32, U32, VOID, U32, VOID, C.POINTER(U32)])
            pos = self.fn('NET_DVR_GetDownloadPos', [I32]); stop = self.fn('NET_DVR_StopGetFile', [I32])
            started = control(handle, wire.PLAYSTART, None, 0, None, None)
            positions = []; deadline = time.monotonic() + 12
            while time.monotonic() < deadline:
                value = pos(handle); positions.append(value)
                if value >= 100:
                    break
                time.sleep(.2)
            time.sleep(.3); stopped = stop(handle)
            data = target.read_bytes() if target.exists() else None
            extra = {'start_ok': bool(started), 'positions_tail': positions[-3:], 'stop_ok': bool(stopped),
                     'file_len': None if data is None else len(data), 'file_sha256': None if data is None else hashlib.sha256(data).hexdigest(),
                     'file_is_header_plus_media': data == SYSTEM + MEDIA}
        return self.record(name, api, inputs, handle, extra, settle=.6)

    def downloads(self):
        by_v40 = self.fn('NET_DVR_GetFileByTime_V40', [I32, C.c_char_p, VOID])
        by_time = self.fn('NET_DVR_GetFileByTime', [I32, I32, VOID, VOID, C.c_char_p])
        by_name = self.fn('NET_DVR_GetFileByName', [I32, C.c_char_p, C.c_char_p])
        for channel in (1, 2, 64):
            def opener(path, channel=channel):
                cond = PlayCond(channel); cond.start, cond.end = t(START), t(END); return by_v40(self.uid, path, C.byref(cond))
            self.download('get_by_time_v40_ch%d' % channel, 'NET_DVR_GetFileByTime_V40', opener, {'channel': channel, 'start': t_dict(START), 'end': t_dict(END)})
        for stream in (1, 2):
            def opener(path, stream=stream):
                cond = PlayCond(1); cond.start, cond.end = t(START), t(END); cond.stream = stream; return by_v40(self.uid, path, C.byref(cond))
            self.download('get_by_time_v40_stream%d' % stream, 'NET_DVR_GetFileByTime_V40', opener, {'channel': 1, 'stream_type': stream, 'start': t_dict(START), 'end': t_dict(END)})

        def legacy(path):
            a, b = t(START), t(END); return by_time(self.uid, 1, C.byref(a), C.byref(b), path)
        self.download('get_by_time_legacy', 'NET_DVR_GetFileByTime', legacy, {'channel': 1, 'start': t_dict(START), 'end': t_dict(END)})
        self.download('get_by_name', 'NET_DVR_GetFileByName', lambda path: by_name(self.uid, b'ch01_0001.mp4', path), {'name': 'ch01_0001.mp4'})

        def busy(path):
            cond = PlayCond(1); cond.start, cond.end = t(START), t(END); return by_v40(self.uid, path, C.byref(cond))
        self.download('get_by_time_v40_busy', 'NET_DVR_GetFileByTime_V40', busy, {'channel': 1, 'start': t_dict(START), 'end': t_dict(END)}, ack=open_busy)
        self.download('get_by_time_v40_keepalive', 'NET_DVR_GetFileByTime_V40', busy, {'channel': 1, 'start': t_dict(START), 'end': t_dict(END)}, reply=media_slow)

    # -- playback ---------------------------------------------------------------------
    def playback(self, name, api, opener, inputs, controls):
        self.device.handlers.update({wire.OPEN_BY_TIME: open_ok, wire.OPEN_BY_NAME: open_ok, wire.START: media_open, wire.KEEPALIVE: lambda p, d: b''})
        handle = opener(); extra = {}; time.sleep(.4); opened = packets_info(self.device.take())
        if handle >= 0:
            kinds = []; lock = threading.Lock()
            callback_type = C.WINFUNCTYPE(None, I32, U32, C.POINTER(U8), U32, VOID)

            def on_data(h, kind, buffer, size, user):
                with lock:
                    kinds.append((kind, size))
            self._callback = callback_type(on_data)
            set_cb = self.fn('NET_DVR_SetPlayDataCallBack_V40', [I32, callback_type, VOID])
            control = self.fn('NET_DVR_PlayBackControl_V40', [I32, U32, VOID, U32, VOID, C.POINTER(U32)])
            stop = self.fn('NET_DVR_StopPlayBack', [I32])
            registered = set_cb(handle, self._callback, None)
            self.device.take()
            steps = []
            for code, value in controls:
                in_buffer = None; in_size = 0
                if value is not None:
                    in_buffer = C.create_string_buffer(value, len(value)); in_size = len(value)
                out = C.create_string_buffer(64); out_len = U32(0)
                ok = control(handle, code, in_buffer, in_size, out, C.byref(out_len))
                error = None if ok else self.sdk.last_error()
                time.sleep(1.0)
                sent = [p for p in self.device.take() if struct.unpack_from('!I', p, 12)[0] != wire.KEEPALIVE]
                steps.append({'code': code, 'input_hex': None if value is None else value.hex(), 'ok': bool(ok), 'sdk_error': error,
                              'out_len': out_len.value, 'out_hex': out.raw[:out_len.value].hex(), 'requests': packets_info(sent)})
                print('   control %-3d ok=%s err=%s sent=%s' % (code, bool(ok), error, [r['command'] for r in steps[-1]['requests']]))
            self.device.take(); time.sleep(4.5)
            keepalives = packets_info(self.device.take(wire.KEEPALIVE))
            stopped = stop(handle); time.sleep(.5); after_stop = packets_info(self.device.take())
            with lock:
                seen = list(kinds)
            extra = {'open_requests': opened, 'callback_registered': bool(registered), 'controls': steps, 'stop_ok': bool(stopped),
                     'keepalives_in_4_5s': len(keepalives), 'keepalive_tails': sorted({k['tail_hex'] for k in keepalives}), 'after_stop_requests': after_stop,
                     'callback_types': sorted({k for k, _ in seen}), 'callback_bytes_by_type': {str(k): sum(s for kk, s in seen if kk == k) for k in {k for k, _ in seen}}}
        return self.record(name, api, inputs, handle, extra, settle=.6)

    def playbacks(self):
        vod_fn = self.fn('NET_DVR_PlayBackByTime_V40', [I32, VOID])
        by_time = self.fn('NET_DVR_PlayBackByTime', [I32, I32, VOID, VOID, VOID])
        by_name = self.fn('NET_DVR_PlayBackByName', [I32, C.c_char_p, VOID])

        def vod():
            para = VodPara(); para.size = C.sizeof(VodPara); para.id.size = C.sizeof(StreamInfo); para.id.channel = 1
            para.start, para.end = t(START), t(END); return vod_fn(self.uid, C.byref(para))
        word = lambda v: struct.pack('<I', v)  # noqa: E731  (SDK input buffers are host order)
        controls = [(wire.PLAYSTART, None), (wire.PLAYPAUSE, None), (wire.PLAYRESTART, None), (wire.PLAYFAST, None), (wire.PLAYSLOW, None),
                    (wire.PLAYNORMAL, None), (wire.PLAYGETPOS, None), (wire.PLAYSETTIME, bytes(t(datetime(2026, 5, 4, 10, 2, 0)))),
                    (wire.PLAYSTARTAUDIO, None), (wire.PLAYSTOPAUDIO, None), (wire.PLAYGETTOTALLEN, None), (wire.PLAY_KEEPALIVE, None),
                    (wire.SETSPEED, word(512))]
        self.playback('playback_by_time_v40', 'NET_DVR_PlayBackByTime_V40', vod, {'channel': 1, 'start': t_dict(START), 'end': t_dict(END)}, controls)

        def legacy():
            a, b = t(START), t(END); return by_time(self.uid, 1, C.byref(a), C.byref(b), None)
        self.playback('playback_by_time_legacy', 'NET_DVR_PlayBackByTime', legacy, {'channel': 1, 'start': t_dict(START), 'end': t_dict(END)},
                      [(wire.PLAYSTART, None), (wire.PLAYGETPOS, None)])
        self.playback('playback_by_name', 'NET_DVR_PlayBackByName', lambda: by_name(self.uid, b'ch01_0001.mp4', None), {'name': 'ch01_0001.mp4'},
                      [(wire.PLAYSTART, None), (wire.PLAYSETPOS, word(50)), (wire.PLAYGETPOS, None)])

    # -- discovery of entry points without native implementation -----------------------
    def discovery(self):
        self.device.handlers.pop(wire.START, None)
        lock = self.fn('NET_DVR_LockFileByName', [I32, C.c_char_p]); unlock = self.fn('NET_DVR_UnlockFileByName', [I32, C.c_char_p])
        for reply_name, reply in (('ack', oracle.ACK), ('status0', struct.pack('!4I', 16, 1, 0, 0)), ('status2', struct.pack('!4I', 16, 1, 2, 0))):
            self.device.handlers[0x30112] = self.device.handlers[0x30113] = lambda p, d, reply=reply: reply
            for label, fn_ in (('lock', lock), ('unlock', unlock)):
                self.record('%s_by_name_%s' % (label, reply_name), 'NET_DVR_%sFileByName' % label.capitalize(),
                            {'name': 'ch01_0001.mp4', 'reply_hex': reply.hex()}, fn_(self.uid, b'ch01_0001.mp4'), bool_api=True)
        self.record('lock_by_name_long', 'NET_DVR_LockFileByName', {'name': 'A' * 99, 'reply_hex': reply.hex()}, lock(self.uid, b'A' * 99), bool_api=True)
        update = self.fn('NET_DVR_UpdateRecordIndex', [I32, U32])
        self.device.handlers.pop(0x116108, None)
        for channel in (1, 2):
            self.record('update_record_index_ch%d' % channel, 'NET_DVR_UpdateRecordIndex', {'channel': channel}, update(self.uid, channel), bool_api=True)
        for name, api, args in (('find_file_v50_zero', 'NET_DVR_FindFile_V50', 2), ('find_by_event_v40_zero', 'NET_DVR_FindFileByEvent_V40', 2),
                                ('find_picture_zero', 'NET_DVR_FindPicture', 2), ('find_label_zero', 'NET_DVR_FindRecordLabel', 2),
                                ('smart_search_v40_zero', 'NET_DVR_SmartSearch_V40', 2)):
            buffer = C.create_string_buffer(4096); struct.pack_into('<I', buffer, 0, 0)
            result = self.fn(api, [I32, VOID])(self.uid, buffer)
            self.record(name, api, {'buffer': 'zeroed 4096 bytes'}, result)
        span_in = C.create_string_buffer(512); span_out = C.create_string_buffer(512)
        result = self.fn('NET_DVR_InquiryRecordTimeSpan', [I32, U32, VOID, VOID])(self.uid, 1, span_in, span_out)
        self.record('inquiry_time_span_zero', 'NET_DVR_InquiryRecordTimeSpan', {'channel': 1, 'buffer': 'zeroed'}, result, bool_api=True)


def capture(args):
    cases = []
    try:
        with tempfile.TemporaryDirectory(prefix='playback-capture-') as workdir, oracle.bench(args) as (sdk, device, uid):
            run = Capture(sdk, device, uid, workdir)
            for name, kwargs in (('find_v30_default', {}), ('find_v30_ch2', {'channel': 2}), ('find_v30_ch64', {'channel': 64}),
                                 ('find_v30_type0', {'ftype': 0}), ('find_v30_type1', {'ftype': 1}), ('find_v30_type2', {'ftype': 2}),
                                 ('find_v30_type6', {'ftype': 6}), ('find_v30_lock0', {'locked': 0}), ('find_v30_lock1', {'locked': 1}),
                                 ('find_v30_card', {'use_card': 1, 'card': CARD})):
                run.find_v30(name, **kwargs)
            run.find_v40('find_v40_default'); run.find_v40('find_v40_type1_lock1', ftype=1, locked=1)
            run.find_v40('find_v40_stream1', stream=1); run.find_v40('find_v40_quick1', quick=1)
            run.find_v40('find_v40_stream2', stream=2)
            run.device.handlers[wire.SEARCH] = lambda p, d: [struct.pack('!4I', 0, 1, 1, 0)] + search_reply(p, d)[1:]
            run.find_v30_raw('find_v30_size0_ack')
            run.find_legacy()
            run.downloads(); run.playbacks(); run.discovery()
            cases = run.cases; dll = sdk.dll_sha256
    except oracle.LoginUnavailable as error:
        return cio.login_failed(error)
    data = {'synthetic_only': True, 'loopback_peer_only': True, 'no_hardware_calls': True, 'DLL_sha256': dll,
            'compare_limits': 'header bytes 8:12 (auth word) and 24:30 (client MAC) are bench-specific and not recorded',
            'reply_entries_hex': [e.hex() for e in ENTRIES], 'system_header_hex': SYSTEM.hex(), 'media_len': len(MEDIA),
            'media_sha256': hashlib.sha256(SYSTEM + MEDIA).hexdigest(), 'cases': cases}
    cio.write_json_atomic(args.out, data, indent=1)
    print('Written', args.out)
    return 0


def to_time(values):
    return datetime(*values)


def compare(args):
    """Return mismatches between native serializers/parsers and the captured SDK cases."""
    path = Path(args.fixtures)
    if not path.is_file():
        print('not captured: no fixture file'); return 0
    data = json.loads(path.read_text(encoding='utf-8')); bad = compare_data(data)
    for name, reason in bad:
        print('MISMATCH', name, reason)
    print('%d cases, %d mismatches' % (len(data['cases']), len(bad)))
    return 1 if bad else 0


def _wire(requests, skip=(wire.KEEPALIVE,)):
    return [(int(r['command'], 16), r['tail_hex']) for r in requests if int(r['command'], 16) not in skip]


def compare_data(data):
    """List of (case, reason). Compares tails, sizes and command words only (never the
    bench-specific auth word or MAC bytes), the SDK's own decoding of the synthetic
    replies, and the SDK's success/failure on the reply shapes the native code accepts."""
    bad = []; checked = 0
    entries = [wire.parse_entry(bytes.fromhex(item)) for item in data['reply_entries_hex']]
    for case in data['cases']:
        requests, inputs, api, name = case['requests'], case['inputs'], case['api'], case['name']
        start, end = (to_time(inputs['start']), to_time(inputs['end'])) if 'start' in inputs else (None, None)
        if api in ('NET_DVR_FindFile_V30', 'NET_DVR_FindFile_V40'):
            fields = inputs.get('fields', {}); card = bytes.fromhex(inputs.get('card_hex', ''))
            expected = wire.search_tail(inputs['channel'], start, end, file_type=inputs['file_type'], lock_state=inputs['lock_state'],
                                        card_number=card[:wire.CARD_WIRE_BYTES] or None,
                                        quick_search=fields.get('quick', 0), stream_type=fields.get('stream', 0))
            checked += 1
            if _wire(requests) != [(wire.SEARCH, expected.hex())]:
                bad.append((name, 'search request differs'))
            results = [r for r in case['results'] if r['state'] == wire.FIND_SUCCESS]
            if [r['state'] for r in case['results']][-1:] != [wire.FIND_NO_MORE] or len(results) != len(entries):
                bad.append((name, 'SDK result sequence differs'))
            for native, sdk in zip(entries, results):
                same = (native['name'].decode('latin-1') == sdk['name'] and list(native['start'].timetuple()[:6]) == sdk['start']
                        and list(native['end'].timetuple()[:6]) == sdk['end'] and native['size'] == sdk['size']
                        and native['card'].hex() == sdk['card'] and native['locked'] == sdk['locked'])
                if 'stream' in sdk:
                    same = same and native['stream_type'] == sdk['stream'] and native['quick_search'] == sdk['quick']
                if not same:
                    bad.append((name, 'entry decoding differs'))
        elif api == 'NET_DVR_FindFile':
            checked += 1
            if _wire(requests) != [(wire.LEGACY_SEARCH, wire.legacy_search_tail(inputs['channel'], start, end, file_type=inputs['file_type']).hex())]:
                bad.append((name, 'legacy search request differs'))
        elif api == 'probe:search_ack_size0':
            checked += 1
            if case['result'] != -1 or case['sdk_error'] != 43:
                bad.append((name, 'SDK accepted the size-0 search ACK: documentation is stale'))
        elif api.startswith('NET_DVR_GetFileBy'):
            checked += 1
            if 'name' in inputs:
                expected = [(wire.OPEN_BY_NAME, wire.open_by_name_tail(inputs['name'].encode()).hex())]
            else:
                expected = [(wire.OPEN_BY_TIME, wire.open_by_time_tail(inputs['channel'], start, end, download=True,
                                                                       stream_type=inputs.get('stream_type', 0)).hex())]
            if name.endswith('_busy'):
                busy = oracle.frame(0x3a000000, 18, bytes(24) + struct.pack('!I', 40))
                try:
                    wire.parse_open_ack(busy); native_busy = False
                except wire.DeviceBusy:
                    native_busy = True
                if _wire(requests) != expected or case['result'] != -1 or not native_busy:
                    bad.append((name, 'busy refusal differs'))
                continue
            expected.append((wire.START, wire.start_tail(0).hex()))
            if _wire(requests) != expected:
                bad.append((name, 'download requests differ'))
            if not case.get('start_ok') or case.get('file_sha256') != data['media_sha256']:
                bad.append((name, 'SDK output file differs from header + media'))
        elif api.startswith('NET_DVR_PlayBackBy'):
            checked += 1; by_name = 'name' in inputs
            if by_name:
                opened = [(wire.OPEN_BY_NAME, wire.open_by_name_tail(inputs['name'].encode()).hex())]
            else:
                opened = [(wire.OPEN_BY_TIME, wire.open_by_time_tail(inputs['channel'], start, end, download=False).hex())]
            if _wire(case['open_requests']) != opened:
                bad.append((name, 'playback OPEN differs'))
            sent = [item for step in case['controls'] for item in _wire(step['requests'])] + _wire(case['after_stop_requests'])
            expected = []
            for step in case['controls']:
                if not step['ok']:
                    continue
                value = None if step['input_hex'] is None else bytes.fromhex(step['input_hex'])
                if step['code'] in (wire.PLAYSETPOS, wire.SETSPEED):
                    value = struct.unpack('<I', value)[0]
                elif step['code'] == wire.PLAYSETTIME:
                    value = datetime(*struct.unpack('<6I', value))
                try:
                    expected += [(command, tail.hex()) for command, tail in wire.control_request(step['code'], value, by_name=by_name)]
                except wire.RendererOnly:
                    pass
            if sent != expected:
                bad.append((name, 'control requests differ: SDK %s native %s' % (sent, expected)))
            # Data callback: the SDK delivered the IMKH header as type 1 and the media as
            # type 2, as the native SYSHEAD/STREAMDATA callback does.
            if not {wire.SYSHEAD, wire.STREAMDATA} <= set(case['callback_types']) or \
                    case['callback_bytes_by_type'].get(str(wire.SYSHEAD)) != len(bytes.fromhex(data['system_header_hex'])):
                bad.append((name, 'data callback types differ'))
            if case['after_stop_requests'] and [c for c, _ in _wire(case['after_stop_requests'])] not in ([], [wire.PAUSE_WIRE, wire.SETPOS_WIRE, wire.RESTART_WIRE]):
                bad.append((name, 'StopPlayBack sent a packet'))
        elif api in ('NET_DVR_LockFileByName', 'NET_DVR_UnlockFileByName'):
            checked += 1; command = wire.LOCK_BY_NAME if api == 'NET_DVR_LockFileByName' else wire.UNLOCK_BY_NAME
            raw = inputs['name'].encode()
            if len(raw) > wire.LOCK_NAME_MAX:
                # The SDK truncates to 31 bytes; the native serializer refuses instead.
                if _wire(requests) != [(command, raw[:wire.LOCK_NAME_MAX].ljust(wire.LOCK_TAIL_BYTES, b'\0').hex())]:
                    bad.append((name, 'SDK truncation changed'))
                continue
            if _wire(requests) != [(command, wire.lock_tail(raw).hex())]:
                bad.append((name, 'lock request differs'))
            try:
                native_ok = wire.parse_write_ack(bytes.fromhex(inputs['reply_hex']))
            except wire.WriteRejected:
                native_ok = False
            if bool(case['result']) != native_ok:
                bad.append((name, 'ACK classification differs'))
        elif api == 'NET_DVR_UpdateRecordIndex':
            checked += 1
            if _wire(requests) != [(wire.UPDATE_INDEX, wire.update_index_tail(inputs['channel']).hex())] or not case['result']:
                bad.append((name, 'update-index request differs'))
    if not checked:
        bad.append(('fixture', 'no comparable case'))
    return bad


def build_parser():
    parser = argparse.ArgumentParser(description=__doc__.split('\n')[0])
    sub = parser.add_subparsers(dest='mode', required=True)
    run = sub.add_parser('capture'); oracle.add_bench_arguments(run); run.add_argument('--out', default=str(FIXTURE))
    check = sub.add_parser('compare'); check.add_argument('--fixtures', default=str(FIXTURE))
    return parser


def main(argv=None):
    args = build_parser().parse_args(argv)
    return capture(args) if args.mode == 'capture' else compare(args)


if __name__ == '__main__':
    raise SystemExit(main())
