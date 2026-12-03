# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Capture the second part of the playback family from the original SDK, loopback only.

NOT part of the runtime package and never imported by it. Uses tools/sdk_oracle.py:
the SDK logs in to 127.0.0.1 (synthetic login) and every request is answered by the
fake device with synthetic data. No camera or other host is contacted.

    python tools/playback_ext_sdk_capture.py capture --sdk-dir <folder with HCNetSDK.dll>
    python tools/playback_ext_sdk_capture.py compare

Inputs are laid out from the public structure documentation (open.hikvision.com); the
accepted shapes were found black-box (structure size scans until the SDK stopped
answering error 17, single-byte perturbation of each input byte, marker bytes in
synthetic replies). No DLL code or data is read. ``capture`` writes
test_playback_ext_sdk_fixtures.json with the semantic inputs, every request (command,
size, header bytes 30:32, tail) and the bytes the SDK wrote into its output structures
for synthetic replies; ``compare`` (and test_native_playback_ext) rebuild the requests
with camera_native_playback_ext and check the decoded replies. Header bytes 8:12 (auth
word) and 24:30 (client MAC) are bench-specific and never compared.
"""
import argparse
import ctypes as C
from datetime import datetime, timezone
import json
from pathlib import Path
import struct
import sys
import tempfile
import time

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT)); sys.path.insert(0, str(ROOT / 'tools'))
import sdk_oracle as oracle  # noqa: E402
import capture_io as cio  # noqa: E402
from localcamhub_app.cameras.hikvision import camera_native_playback as wire  # noqa: E402
from localcamhub_app.cameras.hikvision import camera_native_playback_ext as ext  # noqa: E402

FIXTURE = ROOT / 'tests' / 'fixtures' / 'test_playback_ext_sdk_fixtures.json'
I32, U32 = oracle.I32, oracle.U32
VOID = C.c_void_p
ACK = struct.pack('!4I', 16, 1, 1, 0)
START = datetime(2026, 5, 4, 10, 0, 0)
END = datetime(2026, 5, 4, 10, 5, 0)
OUT_BYTES = 4096


def t_list(value):
    return [value.year, value.month, value.day, value.hour, value.minute, value.second]


def to_time(values):
    return datetime(*values)


def nt(value):
    """NET_DVR_TIME (six LE DWORDs)."""
    return struct.pack('<6I', *t_list(value))


def tsc(value, utc=0):
    """NET_DVR_TIME_SEARCH_COND: WORD year, month, day, hour, minute, second, local/UTC, 4 reserved."""
    return struct.pack('<H6B4x', value.year, value.month, value.day, value.hour, value.minute, value.second, utc)


def stream_abi(channel, stream_id=b''):
    return struct.pack('<I', 72) + stream_id.ljust(32, b'\0') + struct.pack('<I', channel) + bytes(32)


def buffer(data, size=65536):
    out = C.create_string_buffer(size)
    C.memmove(out, data, len(data))
    return out


def words(value):
    return int(value.replace(tzinfo=timezone.utc).timestamp())


def info(packets):
    out = []
    for packet in packets:
        fields = oracle.request_fields(packet)
        if fields['command'] in (oracle.LOGIN, oracle.LOGOUT, wire.KEEPALIVE):
            continue
        out.append({'command': hex(fields['command']), 'family': hex(fields['family']), 'size': fields['size'],
                    'channel_be16': fields['channel_be16'], 'tail_hex': fields['tail'].hex()})
    return out


def marker(size, seed):
    return bytes(((index * 7 + seed) & 0xFF) or 0x5A for index in range(size))


# Synthetic reply entries (markers only; names NUL terminated like real catalogs).
def event_entry(major, channels_mask, seed):
    head = struct.pack('!HHII', major, 0xFFFF, words(START), words(END))
    return head + channels_mask.ljust(32, b'\0') + marker(ext.EVENT_ENTRY_BYTES - 44, seed)


EVENT_ENTRIES = [event_entry(0, bytes([0x15, 0x80]) + bytes(6), 11), event_entry(1, bytes(4) + bytes([0xFF]) + bytes(11) + bytes([0x01]), 23)]


def picture_entry(name, seed):
    return name.ljust(64, b'\0') + struct.pack('!II', words(START), 0x12345 + seed) + marker(72, seed)


PICTURE_ENTRIES = [picture_entry(b'ch01_pic_0001.jpg', 5), picture_entry(b'ch01_pic_0002.jpg', 9)]


def label_entry(name, seed):
    return name.ljust(40, b'\0') + struct.pack('!I', words(END)) + marker(64, seed) + marker(40, seed + 1)


LABEL_ENTRIES = [label_entry(b'label-one', 3), label_entry(b'label-two', 13)]
LEGACY_ENTRIES = [b'ch01_0001.mp4'.ljust(32, b'\0') + struct.pack('!3I', words(START), words(END), 0x12345),
                  b'ch01_0002.mp4'.ljust(32, b'\0') + struct.pack('!3I', words(START), words(END), 0x6789A)]
V50_ENTRIES = [b'ch01_0001.mp4'.ljust(32, b'\0') + struct.pack('!3I', words(START), words(END), 0x12345) + marker(36, 41),
               b'ch01_0002.mp4'.ljust(32, b'\0') + struct.pack('!3I', words(START), words(END), 0x6789A) + bytes(36)]


SMART_ENTRIES = [struct.pack('!6I6I', *t_list(START), *t_list(END)) + bytes(64),
                 struct.pack('!6I6I', 2026, 5, 4, 10, 1, 2, 2026, 5, 4, 10, 3, 4) + bytes(64)]


def search_reply(entries):
    payload = struct.pack('!I', len(entries)) + b''.join(entries)
    return lambda packet, device: [ACK, oracle.block(25), oracle.block(27, payload), oracle.block(26)]


class Capture:
    def __init__(self, sdk, device, uid, workdir):
        self.sdk, self.device, self.uid, self.workdir = sdk, device, uid, Path(workdir); self.cases = []

    def fn(self, name, args, res=I32):
        return self.sdk.fn(name, args, res)

    def record(self, name, api, inputs, result, extra=None, bool_api=False, settle=.3):
        time.sleep(settle)
        sent = info(self.device.take())
        failed = (not result) if bool_api else result < 0
        case = {'name': name, 'api': api, 'inputs': inputs, 'result': int(result), 'sdk_error': self.sdk.last_error() if failed else None,
                'requests': sent}
        case.update(extra or {})
        self.cases.append(case)
        print('%-34s result=%-6s err=%-5s commands=%s' % (name, case['result'], case['sdk_error'], [r['command'] for r in sent]), flush=True)
        return case

    def drain(self, nxt, handle):
        results = []; deadline = time.monotonic() + 5
        while time.monotonic() < deadline and len(results) < 8:
            out = C.create_string_buffer(OUT_BYTES)
            state = nxt(handle, out)
            if state == wire.FIND_IS_FINDING:
                time.sleep(.02); continue
            results.append({'state': state, 'out_hex': out.raw[:2048].hex() if state == wire.FIND_SUCCESS else None})
            if state != wire.FIND_SUCCESS:
                break
        return results

    def search(self, name, api, find, nxt, close, abi, inputs, wire_command, entries):
        self.device.handlers[wire_command] = search_reply(entries)
        handle = find(self.uid, buffer(abi)); results = []
        if handle >= 0:
            results = self.drain(nxt, handle); close(handle)
        return self.record(name, api, inputs, handle, {'results': results, 'reply_entries_hex': [e.hex() for e in entries]})

    # -- searches -------------------------------------------------------------------
    def file_v50(self):
        find = self.fn('NET_DVR_FindFile_V50', [I32, VOID]); nxt = self.fn('NET_DVR_FindNextFile_V50', [I32, VOID])
        close = self.fn('NET_DVR_FindClose_V30', [I32])
        for name, f in (('find_file_v50_default', {}),
                        ('find_file_v50_fields', {'channel': 2, 'file_type': 1, 'lock_state': 1, 'card': '4341524430313233', 'find_type': 2,
                                                  'draw_frame': 1, 'quick_search': 1, 'stream_type': 2, 'volume_num': 0x01020304,
                                                  'special_find_type': 0, 'guid': '000102030405060708090a0b0c0d0e0f', 'audio_file': 1})):
            channel = f.get('channel', 1)
            abi = (stream_abi(channel) + tsc(START) + tsc(END)
                   + bytes([f.get('find_type', 0), f.get('draw_frame', 0), f.get('quick_search', 0), f.get('stream_type', 0)])
                   + struct.pack('<II', f.get('file_type', 0xFF), f.get('volume_num', 0))
                   + bytes([f.get('lock_state', 0xFF), 1 if f.get('card') else 0, f.get('audio_file', 0), f.get('special_find_type', 0)])
                   + bytes.fromhex(f.get('card', '')).ljust(32, b'\0') + bytes.fromhex(f.get('guid', '')).ljust(16, b'\0') + bytes(8 + 256))
            self.search(name, 'NET_DVR_FindFile_V50', find, nxt, close, abi, dict(f, start=t_list(START), end=t_list(END)), wire.SEARCH, V50_ENTRIES)

    def events(self):
        close = self.fn('NET_DVR_FindClose_V30', [I32])
        offset = -time.timezone // 60  # the SDK used the PC's standard-time offset on the bench
        for api, nxt_name in (('NET_DVR_FindFileByEvent_V40', 'NET_DVR_FindNextEvent_V40'), ('NET_DVR_FindFileByEvent_V50', 'NET_DVR_FindNextEvent_V50'),
                              ('NET_DVR_FindFileByEvent', 'NET_DVR_FindNextEvent')):
            find = self.fn(api, [I32, VOID]); nxt = self.fn(nxt_name, [I32, VOID])
            cases = [('motion', 0, [1, 5, 64]), ('alarm', 1, [1, 9, 128])]
            if api == 'NET_DVR_FindFileByEvent':
                cases = [('motion', 0, [1, 5, 64])]
            for label, major, numbers in cases:
                if api == 'NET_DVR_FindFileByEvent_V50':
                    head = struct.pack('<HH', major, 0xFFFF) + tsc(START) + tsc(END) + bytes([0x01]) + bytes(255)
                else:
                    head = struct.pack('<HH', major, 0xFFFF) + nt(START) + nt(END) + bytes([0x01, 0]) + bytes(130)
                if api == 'NET_DVR_FindFileByEvent':
                    union = bytearray(800)
                    for number in numbers:
                        union[number - 1] = 1
                else:
                    union = b''.join(struct.pack('<H', n) for n in numbers).ljust(800, b'\0')
                inputs = {'major': major, 'lock_type': 1, 'utc_offset_minutes': offset, 'start': t_list(START), 'end': t_list(END),
                          ('channels' if major == 0 else 'alarm_inputs'): numbers}
                self.search('%s_%s' % (api[8:].lower(), label), api, find, nxt, close, head + bytes(union), inputs, ext.EVENT_SEARCH, EVENT_ENTRIES)

    def pictures(self):
        find = self.fn('NET_DVR_FindPicture', [I32, VOID]); close = self.fn('NET_DVR_CloseFindPicture', [I32])
        for nxt_name in ('NET_DVR_FindNextPicture', 'NET_DVR_FindNextPicture_V40', 'NET_DVR_FindNextPicture_V50'):
            nxt = self.fn(nxt_name, [I32, VOID])
            for name, f in (('default', {}), ('fields', {'channel': 3, 'file_type': 9, 'need_card': 1, 'province': 4, 'card': '41424344',
                                                          'traffic_type': 0x11, 'vehicle_type': 0x22, 'illegal_type': 0x10000, 'lane': 2,
                                                          'sub_hvt_type': 3, 'license': '4c4943454e5345', 'region': 1, 'country': 7})):
                if nxt_name != 'NET_DVR_FindNextPicture' and name == 'fields':
                    continue
                abi = (struct.pack('<Ii4B', 140, f.get('channel', 1), f.get('file_type', 0xFF), f.get('need_card', 0), f.get('province', 0xFF), 0)
                       + bytes.fromhex(f.get('card', '')).ljust(40, b'\0') + nt(START) + nt(END)
                       + struct.pack('<III4B', f.get('traffic_type', 0), f.get('vehicle_type', 0), f.get('illegal_type', 0), f.get('lane', 0),
                                     f.get('sub_hvt_type', 0), 0, 0)
                       + bytes.fromhex(f.get('license', '')).ljust(16, b'\0') + bytes([f.get('region', 0), f.get('country', 0)]) + bytes(6))
                self.search('find_picture_%s_%s' % (name, (nxt_name[23:].lower() or 'legacy').strip('_')), 'NET_DVR_FindPicture', find, nxt, close, abi,
                            dict(f, start=t_list(START), end=t_list(END), next_api=nxt_name), ext.PICTURE_SEARCH, PICTURE_ENTRIES)

    def labels(self):
        find = self.fn('NET_DVR_FindRecordLabel', [I32, VOID]); nxt = self.fn('NET_DVR_FindNextLabel', [I32, VOID])
        close = self.fn('NET_DVR_StopFindLabel', [I32])
        for name, f in (('default', {}), ('named', {'channel': 4, 'name': '6c6162656c', 'draw_frame': 1})):
            abi = (struct.pack('<Ii', 136, f.get('channel', 1)) + nt(START) + nt(END) + bytes.fromhex(f.get('name', '')).ljust(40, b'\0')
                   + bytes([f.get('draw_frame', 0)]) + bytes(39))
            self.search('find_label_' + name, 'NET_DVR_FindRecordLabel', find, nxt, close, abi, dict(f, start=t_list(START), end=t_list(END)),
                        ext.LABEL_SEARCH, LABEL_ENTRIES)
        delete = self.fn('NET_DVR_DelRecordLabel', [I32, VOID]); modify = self.fn('NET_DVR_ModifyRecordLabel', [I32, VOID])
        ids = [marker(64, 3).hex(), b'id-two'.hex()]
        abi = struct.pack('<IBBH', 1608, 1, 0, 2) + b''.join(bytes.fromhex(i).ljust(64, b'\0') + bytes(8) for i in ids)
        self.device.handlers[ext.LABEL_DELETE] = lambda p, d: ACK
        self.record('delete_label', 'NET_DVR_DelRecordLabel', {'identifiers': ids, 'mode': 1}, delete(self.uid, buffer(abi)), bool_api=True)
        abi = bytes.fromhex(ids[0]) + bytes(8) + bytes(24) + b'renamed'.ljust(40, b'\0') + bytes(40)
        self.device.handlers[ext.LABEL_MODIFY] = lambda p, d: ACK
        self.record('modify_label', 'NET_DVR_ModifyRecordLabel', {'identifier': ids[0], 'name': b'renamed'.hex()}, modify(self.uid, buffer(abi)), bool_api=True)

    def legacy(self):
        find = self.fn('NET_DVR_FindFile', [I32, I32, U32, VOID, VOID]); nxt = self.fn('NET_DVR_FindNextFile', [I32, VOID])
        close = self.fn('NET_DVR_FindClose', [I32])
        self.device.handlers[wire.LEGACY_SEARCH] = search_reply(LEGACY_ENTRIES)
        handle = find(self.uid, 1, 0xFF, buffer(nt(START)), buffer(nt(END))); results = []
        if handle >= 0:
            results = self.drain(nxt, handle); close(handle)
        self.record('find_legacy_44', 'NET_DVR_FindFile', {'channel': 1, 'file_type': 0xFF, 'start': t_list(START), 'end': t_list(END)}, handle,
                    {'results': results, 'reply_entries_hex': [e.hex() for e in LEGACY_ENTRIES]})
        by_card = self.fn('NET_DVR_FindFileByCard', [I32, I32, U32, I32, VOID, VOID, VOID])
        for find_type in (0, 1):
            handle = by_card(self.uid, 2, 1, find_type, buffer(b'CARD0123456789ABCDEFGHIJ'), buffer(nt(START)), buffer(nt(END))); results = []
            if handle >= 0:
                results = self.drain(nxt, handle); close(handle)
            self.record('find_by_card_type%d' % find_type, 'NET_DVR_FindFileByCard',
                        {'channel': 2, 'file_type': 1, 'find_type': find_type, 'card': 'CARD0123456789ABCDEFGHIJ', 'start': t_list(START), 'end': t_list(END)},
                        handle, {'results': results, 'reply_entries_hex': [e.hex() for e in LEGACY_ENTRIES]})

    def smart(self):
        find = self.fn('NET_DVR_SmartSearch', [I32, VOID]); stop = self.fn('NET_DVR_StopSearch', [I32])
        cells = [[0, 0], [0, 9], [5, 95], [63, 95]]
        grid = bytearray(64 * 96)
        for row, column in cells:
            grid[row * 96 + column] = 1
        abi = bytes([2, 0]) + struct.pack('<H', 0x0102) + nt(START) + nt(END) + bytes(grid) + bytes(64)
        nxt = self.fn('NET_DVR_SearchNextInfo', [I32, VOID])
        self.search('smart_search_cells', 'NET_DVR_SmartSearch', find, nxt, stop, abi,
                    {'channel': 2, 'cond_type': 0, 'wide_channel': 0x0102, 'motion_cells': cells, 'start': t_list(START), 'end': t_list(END)},
                    ext.SMART_SEARCH, SMART_ENTRIES)

    # -- locks, time span ------------------------------------------------------------
    def locks(self):
        lock_return = buffer(struct.pack('<I', 72))
        for api, command in (('NET_DVR_LockFileByTime', ext.LOCK_BY_TIME), ('NET_DVR_UnlockFileByTime', ext.UNLOCK_BY_TIME)):
            fn = self.fn(api, [I32, VOID, VOID])
            for reply_name, reply in (('ack', ACK), ('status0', struct.pack('!4I', 16, 1, 0, 0))):
                self.device.handlers[command] = lambda p, d, reply=reply: reply
                f = {'channel': 3, 'record_type': 6, 'duration': 3600, 'unlock_time': [2026, 6, 1, 12, 30, 45]} if reply_name == 'ack' else \
                    {'channel': 0xFFFFFFFF, 'record_type': 0xFFFFFFFF, 'duration': 0xFFFFFFFF}
                unlock = f.get('unlock_time')
                abi = (struct.pack('<I', 76) + nt(START) + nt(END) + struct.pack('<III', f['channel'], f['record_type'], f['duration'])
                       + (struct.pack('<H5Bx', *unlock) if unlock else bytes(8)) + bytes(4))
                self.record('%s_%s' % (api[8:].lower(), reply_name), api, dict(f, start=t_list(START), end=t_list(END), reply_hex=reply.hex()),
                            fn(self.uid, buffer(abi), lock_return), bool_api=True)
        for api, command in (('NET_DVR_LockStreamFileByTime', ext.LOCK_STREAM_BY_TIME), ('NET_DVR_UnlockStreamFileByTime', ext.UNLOCK_STREAM_BY_TIME)):
            fn = self.fn(api, [I32, VOID, VOID])
            self.device.handlers[command] = lambda p, d: ACK
            f = {'channel': 2, 'stream_id': b'stream-7'.hex(), 'record_type': 1, 'duration': 60, 'unlock_time': [2026, 7, 8, 9, 10, 11]}
            abi = (struct.pack('<I', 144) + nt(START) + nt(END) + stream_abi(2, b'stream-7') + struct.pack('<II', 1, 60)
                   + struct.pack('<H5Bx', *f['unlock_time']) + bytes(4))
            self.record(api[8:].lower(), api, dict(f, start=t_list(START), end=t_list(END)), fn(self.uid, buffer(abi), lock_return), bool_api=True)
        by_name = self.fn('NET_DVR_LockFileByNameV40', [I32, I32, VOID])
        self.device.handlers[wire.LOCK_BY_NAME] = self.device.handlers[wire.UNLOCK_BY_NAME] = lambda p, d: ACK
        for lock, name in ((1, b'ch01_0001.mp4'), (0, b'ch01_0001.mp4'), (1, b'B' * 150)):
            self.record('lock_by_name_v40_%d_%d' % (lock, len(name)), 'NET_DVR_LockFileByNameV40', {'lock': lock, 'name': name.decode()},
                        by_name(self.uid, lock, buffer(name)), bool_api=True)

    def time_span(self):
        fn = self.fn('NET_DVR_InquiryRecordTimeSpan', [I32, U32, VOID, VOID])
        reply = struct.pack('!I6I6I', 88, *t_list(START), *t_list(END)) + bytes([2]) + marker(35, 7)
        for name, body in (('time_span_88', reply), ('time_span_ack_only', None)):
            self.device.handlers[ext.TIME_SPAN] = (lambda p, d, body=body: oracle.frame(1, 1, body)) if body else (lambda p, d: ACK)
            out = C.create_string_buffer(512)
            result = fn(self.uid, 3, buffer(struct.pack('<IB', 68, 2)), out)
            self.record(name, 'NET_DVR_InquiryRecordTimeSpan', {'channel': 3, 'record_type': 2, 'reply_hex': body.hex() if body else ''},
                        result, {'out_hex': out.raw[:88].hex()}, bool_api=True)

    # -- reverse playback and V50 openings ---------------------------------------------
    def openings(self):
        ok = lambda p, d: oracle.frame(0x29000000, 1)  # noqa: E731 (the measured positive OPEN reply)
        for command in (wire.OPEN_BY_NAME, wire.OPEN_BY_TIME, ext.REVERSE_BY_NAME, ext.REVERSE_BY_TIME):
            self.device.handlers[command] = ok
        stop = self.fn('NET_DVR_StopPlayBack', [I32])

        def run(name, api, call, inputs):
            handle = call()
            case = self.record(name, api, inputs, handle)
            if handle >= 0:
                stop(handle)
            time.sleep(.2); self.device.take()
            return case
        by_name_v50 = self.fn('NET_DVR_PlayBackByName_V50', [I32, VOID])
        run('playback_by_name_v50', 'NET_DVR_PlayBackByName_V50', lambda: by_name_v50(self.uid, buffer(b'ch01_0001.mp4'.ljust(100, b'\0'))), {'name': 'ch01_0001.mp4'})
        reverse = self.fn('NET_DVR_PlayBackReverseByName', [I32, C.c_char_p, VOID])
        run('reverse_by_name', 'NET_DVR_PlayBackReverseByName', lambda: reverse(self.uid, b'ch01_0002.mp4', None), {'name': 'ch01_0002.mp4'})
        # Reverse playback START: which request follows PLAYSTART and whether the SDK takes
        # the forward media blocks (header 19, data 20, end 21) on a reverse handle.
        system = b'IMKH' + bytes(range(1, 37)); media = bytes(range(256)) * 8
        self.device.handlers[wire.START] = lambda p, d: [oracle.block(19, struct.pack('!4I', 0, 0, 0, len(system)) + system),
                                                         oracle.block(20, media), oracle.block(21)]
        control = self.fn('NET_DVR_PlayBackControl_V40', [I32, U32, VOID, U32, VOID, C.POINTER(U32)])
        kinds = []
        callback_type = C.WINFUNCTYPE(None, I32, U32, C.POINTER(C.c_uint8), U32, VOID)
        self._callback = callback_type(lambda h, kind, data, size, user: kinds.append((kind, size)))
        set_cb = self.fn('NET_DVR_SetPlayDataCallBack_V40', [I32, callback_type, VOID])
        handle = reverse(self.uid, b'ch01_0002.mp4', None); self.device.take()
        started = False
        if handle >= 0:
            set_cb(handle, self._callback, None)
            started = bool(control(handle, wire.PLAYSTART, None, 0, None, None)); time.sleep(1.0)
        case = self.record('reverse_by_name_start', 'probe:reverse_start', {'name': 'ch01_0002.mp4'}, handle,
                           {'start_ok': started, 'callback': sorted({k for k, _ in kinds}),
                            'callback_bytes': {str(k): sum(s for kk, s in kinds if kk == k) for k in {k for k, _ in kinds}}})
        if handle >= 0:
            stop(handle)
        time.sleep(.2); self.device.take(); del case
        reverse_v50 = self.fn('NET_DVR_PlayBackReverseByName_V50', [I32, VOID])
        run('reverse_by_name_v50', 'NET_DVR_PlayBackReverseByName_V50', lambda: reverse_v50(self.uid, buffer(b'ch01_0003.mp4'.ljust(100, b'\0'))), {'name': 'ch01_0003.mp4'})
        reverse_time = self.fn('NET_DVR_PlayBackReverseByTime_V40', [I32, VOID, VOID])
        for stream in (0, 1):
            cond = struct.pack('<I', 2) + nt(START) + nt(END) + bytes([0, stream]) + bytes(62)
            run('reverse_by_time_v40_stream%d' % stream, 'NET_DVR_PlayBackReverseByTime_V40', lambda cond=cond: reverse_time(self.uid, None, buffer(cond)),
                {'channel': 2, 'stream_type': stream, 'start': t_list(START), 'end': t_list(END)})
        vod = self.fn('NET_DVR_PlayBackByTime_V50', [I32, VOID])
        for name, f in (('default', {}), ('fields', {'channel': 5, 'stream_type': 1, 'draw_frame': 1, 'volume_type': 2, 'volume_num': 3,
                                                       'file_index': 0x010203, 'audio_file': 1, 'course_file': 1})):
            abi = bytearray(struct.pack('<I', 0) + stream_abi(f.get('channel', 1)) + tsc(START) + tsc(END) + bytes(4) + bytes(8) + bytes(64))
            abi[112] = f.get('draw_frame', 0); abi[113] = f.get('volume_type', 0); abi[114] = f.get('volume_num', 0); abi[115] = f.get('stream_type', 0)
            struct.pack_into('<I', abi, 116, f.get('file_index', 0)); abi[120] = f.get('audio_file', 0); abi[121] = f.get('course_file', 0)
            run('playback_by_time_v50_' + name, 'NET_DVR_PlayBackByTime_V50', lambda abi=bytes(abi): vod(self.uid, buffer(abi)),
                dict(f, start=t_list(START), end=t_list(END)))
        new = self.fn('NET_DVR_PlayBackByTime_NEW', [I32, I32, VOID, VOID, VOID])
        self.device.handlers[0x3010c] = ok
        for index in range(2):
            run('playback_by_time_new_%d' % index, 'NET_DVR_PlayBackByTime_NEW', lambda: new(self.uid, 1, buffer(nt(START)), buffer(nt(END)), None),
                {'channel': 1, 'start': t_list(START), 'end': t_list(END)})


def capture(args):
    cases = []
    try:
        with tempfile.TemporaryDirectory(prefix='playback-ext-') as workdir, oracle.bench(args) as (sdk, device, uid):
            run = Capture(sdk, device, uid, workdir)
            for step in (run.file_v50, run.events, run.pictures, run.labels, run.legacy, run.smart, run.locks, run.time_span, run.openings):
                step()
            cases = run.cases; dll = sdk.dll_sha256
    except oracle.LoginUnavailable as error:
        return cio.login_failed(error)
    data = {'synthetic_only': True, 'loopback_peer_only': True, 'no_hardware_calls': True, 'DLL_sha256': dll,
            'bench_utc_offset_minutes': -time.timezone // 60,
            'compare_limits': 'header bytes 8:12 (auth word) and 24:30 (client MAC) are bench-specific and not recorded',
            'cases': cases}
    cio.write_json_atomic(args.out, data, indent=1)
    print('Written', args.out)
    return 0


# ---------------------------------------------------------------------------- compare
def _requests(case, skip=()):
    return [(int(r['command'], 16), r['tail_hex']) for r in case['requests'] if int(r['command'], 16) not in skip]


def _le_time(out, offset):
    return list(struct.unpack_from('<6I', out, offset))


def _tl(value):
    return [value.year, value.month, value.day, value.hour, value.minute, value.second]


def _successes(case):
    return [bytes.fromhex(r['out_hex']) for r in case['results'] if r['state'] == wire.FIND_SUCCESS]


def compare_search_results(case, bad):
    entries = [bytes.fromhex(e) for e in case['reply_entries_hex']]
    outs = _successes(case); api = case['api']
    if len(outs) != len(entries) or [r['state'] for r in case['results']][-1:] != [wire.FIND_NO_MORE]:
        bad.append((case['name'], 'SDK result sequence differs')); return
    for entry, out in zip(entries, outs):
        same = True
        if api == 'NET_DVR_FindFile_V50':
            native = wire.parse_entry(entry)
            year, month, day, hour, minute, second = struct.unpack_from('<H5B', out, 100)
            stop = struct.unpack_from('<H5B', out, 112)
            same = (out[:100].split(b'\0', 1)[0] == native['name'] and [year, month, day, hour, minute, second] == _tl(native['start'])
                    and list(stop) == _tl(native['end']) and struct.unpack_from('<I', out, 272)[0] == native['size']
                    and out[276] == native['locked'] and out[278] == native['quick_search'] and out[279] == native['stream_type']
                    and out[284:316] == native['card'])
        elif api.startswith('NET_DVR_FindFileByEvent'):
            native = ext.parse_event_entry(entry)
            major, minor = struct.unpack_from('<HH', out)
            if api == 'NET_DVR_FindFileByEvent_V50':
                start, end = list(struct.unpack_from('<H5B', out, 4)), list(struct.unpack_from('<H5B', out, 16))
                chans = list(struct.unpack_from('<512H', out, 176))
            else:
                start, end = _le_time(out, 4), _le_time(out, 28)
                chans = list(struct.unpack_from('<512H', out, 52)) if api == 'NET_DVR_FindFileByEvent_V40' else None
            same = (major, minor) == (native['major'], native['minor']) and start == _tl(native['start']) and end == _tl(native['end'])
            if chans is not None:
                same = same and chans == native['channels'] + [0xFFFF] * (512 - len(native['channels']))
            else:  # legacy: byChan[64] flags then the raw 32-byte mask
                flags = [index + 1 for index in range(64) if out[52 + index]]
                same = same and flags == [c for c in native['channels'] if c <= 64] and out[116:148] == native['channel_mask']
        elif api == 'NET_DVR_FindPicture':
            native = ext.parse_picture_entry(entry); nxt = case['inputs']['next_api']
            same = (out[:64].split(b'\0', 1)[0] == native['name'] and _le_time(out, 64) == _tl(native['time'])
                    and struct.unpack_from('<I', out, 88)[0] == native['size'] and out[92:132] == native['card']
                    and out[132] == native['plate_color'] and out[133] == native['vehicle_logo'])
            if nxt == 'NET_DVR_FindNextPicture':
                same = same and out[134] == native['file_type'] and out[135] == native['recognition'] and out[136:152] == native['license']
            else:
                same = same and out[152] == native['file_type'] and out[135] == native['recognition'] and out[136:152] == native['license']
        elif api == 'NET_DVR_FindRecordLabel':
            native = ext.parse_label_entry(entry)
            same = (out[:40].split(b'\0', 1)[0] == native['name'] and _le_time(out, 40) == _tl(native['time'])
                    and out[64:128] == native['identifier'])
        elif api == 'NET_DVR_SmartSearch':
            native = ext.parse_smart_entry(entry)
            same = _le_time(out, 0) == _tl(native['start']) and _le_time(out, 24) == _tl(native['end'])
        elif api == 'NET_DVR_FindFile':
            native = ext.parse_legacy_entry(entry)
            same = (out[:100].split(b'\0', 1)[0] == native['name'] and _le_time(out, 100) == _tl(native['start'])
                    and _le_time(out, 124) == _tl(native['end']) and struct.unpack_from('<I', out, 148)[0] == native['size'])
        if not same:
            bad.append((case['name'], 'reply decoding differs'))


def compare_data(data):
    bad = []; checked = 0
    for case in data['cases']:
        api, inputs, name = case['api'], case['inputs'], case['name']
        start = to_time(inputs['start']) if 'start' in inputs else None
        end = to_time(inputs['end']) if 'end' in inputs else None
        expected = None
        if api == 'NET_DVR_FindFile_V50':
            tail = bytearray(wire.search_tail(inputs.get('channel', 1), start, end, file_type=inputs.get('file_type', 0xFF),
                                              lock_state=inputs.get('lock_state', 0xFF),
                                              card_number=bytes.fromhex(inputs['card']) if inputs.get('card') else None,
                                              quick_search=inputs.get('quick_search', 0), stream_type=inputs.get('stream_type', 0),
                                              draw_frame=inputs.get('draw_frame', 0), find_type=inputs.get('find_type', 0),
                                              special_find_type=inputs.get('special_find_type', 0), volume_num=inputs.get('volume_num', 0),
                                              device_guid=bytes.fromhex(inputs.get('guid', '')), audio_file=inputs.get('audio_file', 0)))
            expected = [(wire.SEARCH, bytes(tail).hex())]
        elif api.startswith('NET_DVR_FindFileByEvent'):
            expected = [(ext.EVENT_SEARCH, ext.event_search_tail(inputs['major'], start, end, utc_offset_minutes=inputs['utc_offset_minutes'],
                                                                lock_type=inputs['lock_type'], channels=inputs.get('channels', ()),
                                                                alarm_inputs=inputs.get('alarm_inputs', ())).hex())]
        elif api == 'NET_DVR_FindPicture':
            expected = [(ext.PICTURE_SEARCH, ext.picture_search_tail(
                inputs.get('channel', 1), start, end, file_type=inputs.get('file_type', 0xFF), need_card=inputs.get('need_card', 0),
                province=inputs.get('province', 0xFF), card_number=bytes.fromhex(inputs.get('card', '')), traffic_type=inputs.get('traffic_type', 0),
                vehicle_type=inputs.get('vehicle_type', 0), illegal_type=inputs.get('illegal_type', 0), lane=inputs.get('lane', 0),
                sub_hvt_type=inputs.get('sub_hvt_type', 0), license=bytes.fromhex(inputs.get('license', '')), region=inputs.get('region', 0),
                country=inputs.get('country', 0)).hex())]
        elif api == 'NET_DVR_FindRecordLabel':
            expected = [(ext.LABEL_SEARCH, ext.label_search_tail(inputs.get('channel', 1), start, end, name=bytes.fromhex(inputs.get('name', '')),
                                                                draw_frame=inputs.get('draw_frame', 0)).hex())]
        elif api == 'NET_DVR_DelRecordLabel':
            expected = [(ext.LABEL_DELETE, ext.label_delete_tail([bytes.fromhex(i) for i in inputs['identifiers']], mode=inputs['mode']).hex())]
        elif api == 'NET_DVR_ModifyRecordLabel':
            expected = [(ext.LABEL_MODIFY, ext.label_modify_tail(bytes.fromhex(inputs['identifier']), bytes.fromhex(inputs['name'])).hex())]
        elif api == 'NET_DVR_FindFile':
            expected = [(wire.LEGACY_SEARCH, wire.legacy_search_tail(inputs['channel'], start, end, file_type=inputs['file_type']).hex())]
        elif api == 'NET_DVR_FindFileByCard':
            checked += 1
            if inputs['find_type'] != 0:
                # Only find type 0 is accepted (error 17 otherwise); the card bytes are not sent.
                if case['result'] != -1 or case['sdk_error'] != 17 or case['requests']:
                    bad.append((name, 'FindFileByCard type %d no longer refused locally' % inputs['find_type']))
                continue
            if _requests(case) != [(wire.LEGACY_SEARCH, wire.legacy_search_tail(inputs['channel'], start, end, file_type=inputs['file_type']).hex())]:
                bad.append((name, 'request differs'))
            compare_search_results(dict(case, api='NET_DVR_FindFile'), bad)
            continue
        elif api == 'NET_DVR_SmartSearch':
            expected = [(ext.SMART_SEARCH, ext.smart_search_tail(inputs['channel'], start, end, cond_type=inputs['cond_type'],
                                                                 wide_channel=inputs['wide_channel'],
                                                                 motion_cells=[tuple(c) for c in inputs['motion_cells']]).hex())]
        elif api in ('NET_DVR_LockFileByTime', 'NET_DVR_UnlockFileByTime'):
            unlock = to_time(inputs['unlock_time']) if inputs.get('unlock_time') else None
            command = ext.LOCK_BY_TIME if api == 'NET_DVR_LockFileByTime' else ext.UNLOCK_BY_TIME
            expected = [(command, ext.time_lock_tail(inputs['channel'], start, end, record_type=inputs['record_type'], duration=inputs['duration'],
                                                     unlock_time=unlock).hex())]
            try:
                native_ok = ext.parse_lock_reply(bytes.fromhex(inputs['reply_hex']))
            except wire.WriteRejected:
                native_ok = False
            if bool(case['result']) != native_ok:
                bad.append((name, 'lock ACK classification differs'))
        elif api in ('NET_DVR_LockStreamFileByTime', 'NET_DVR_UnlockStreamFileByTime'):
            command = ext.LOCK_STREAM_BY_TIME if api == 'NET_DVR_LockStreamFileByTime' else ext.UNLOCK_STREAM_BY_TIME
            expected = [(command, ext.stream_time_lock_tail(inputs['channel'], start, end, stream_id=bytes.fromhex(inputs['stream_id']),
                                                            record_type=inputs['record_type'], duration=inputs['duration'],
                                                            unlock_time=to_time(inputs['unlock_time'])).hex())]
        elif api == 'NET_DVR_LockFileByNameV40':
            raw = inputs['name'].encode(); command = wire.LOCK_BY_NAME if inputs['lock'] else wire.UNLOCK_BY_NAME
            if len(raw) > wire.LOCK_NAME_MAX:
                # The SDK truncates (as LockFileByName); the native serializer refuses instead.
                sent = _requests(case)
                if len(sent) != 1 or sent[0][0] != command or not raw.startswith(bytes.fromhex(sent[0][1]).rstrip(b'\0')):
                    bad.append((name, 'SDK truncation changed'))
                checked += 1
                continue
            expected = [(command, wire.lock_tail(raw).hex())]
        elif api == 'NET_DVR_InquiryRecordTimeSpan':
            expected = [(ext.TIME_SPAN, ext.time_span_tail(inputs['channel'], record_type=inputs['record_type']).hex())]
            if inputs['reply_hex']:
                body = bytes.fromhex(inputs['reply_hex'])
                if not case['result'] or ext.time_span_sdk_view(body).hex() != case['out_hex']:
                    bad.append((name, 'time-span reply decoding differs'))
            elif case['result'] or case['sdk_error'] != 6:
                bad.append((name, 'ACK-only time-span reply no longer refused with error 6'))
        elif api in ('NET_DVR_PlayBackByName_V50',):
            expected = [(wire.OPEN_BY_NAME, wire.open_by_name_tail(inputs['name'].encode()).hex())]
        elif api in ('NET_DVR_PlayBackReverseByName', 'NET_DVR_PlayBackReverseByName_V50'):
            expected = [(ext.REVERSE_BY_NAME, ext.reverse_by_name_tail(inputs['name'].encode()).hex())]
        elif api == 'NET_DVR_PlayBackReverseByTime_V40':
            expected = [(ext.REVERSE_BY_TIME, ext.reverse_by_time_tail(inputs['channel'], start, end, stream_type=inputs['stream_type']).hex())]
        elif api == 'NET_DVR_PlayBackByTime_V50':
            expected = [(wire.OPEN_BY_TIME, ext.vod_v50_tail(inputs.get('channel', 1), start, end, stream_type=inputs.get('stream_type', 0),
                                                            draw_frame=inputs.get('draw_frame', 0), volume_type=inputs.get('volume_type', 0),
                                                            volume_num=inputs.get('volume_num', 0), file_index=inputs.get('file_index', 0),
                                                            audio_file=inputs.get('audio_file', 0), course_file=inputs.get('course_file', 0)).hex())]
        elif api == 'NET_DVR_PlayBackByTime_NEW':
            continue  # documented only: its last four bytes vary between calls (not reproducible)
        if expected is None:
            continue
        checked += 1
        if _requests(case)[:1] != expected or len(_requests(case)) != 1:
            bad.append((name, 'request differs'))
        if 'results' in case:
            compare_search_results(case, bad)
    if not checked:
        bad.append(('fixture', 'no comparable case'))
    return bad


def compare(args):
    path = Path(args.fixtures)
    if not path.is_file():
        print('not captured: no fixture file'); return 0
    data = json.loads(path.read_text(encoding='utf-8')); bad = compare_data(data)
    for name, reason in bad:
        print('MISMATCH', name, reason)
    print('%d cases, %d mismatches' % (len(data['cases']), len(bad)))
    return 1 if bad else 0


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
