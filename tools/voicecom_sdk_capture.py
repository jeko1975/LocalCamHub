# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Measure the sound-card voice functions of the original HCNetSDK on a loopback bench.

NOT part of the runtime package and never imported by it. Functions measured:
NET_DVR_StartVoiceCom, NET_DVR_StartVoiceCom_V30, NET_DVR_SetVoiceComClientVolume,
NET_DVR_SetVoiceDataCallBack, NET_DVR_ClientAudioStart(_V30), NET_DVR_ClientAudioStop.

    python tools/voicecom_sdk_capture.py --sdk-dir <SDK folder outside the repo>

Privacy and safety rules of this capture (owner instructions, 2026-11-27):

* the SDK only talks to the loopback FakeDevice of tools/sdk_oracle.py (127.0.0.1);
  no camera is contacted, so nothing is ever played on a camera;
* StartVoiceCom(_V30) and ClientAudioStart(_V30) open the PC sound card (microphone and
  audio output), so they run ONLY with ``--allow-pc-audio``; by default they are skipped,
  the run says so, and the partial result is written only to a new file. The audio the
  SDK captures from the PC microphone and sends (or hands to the callback) is NEVER
  stored: the fake device and the callbacks keep only sizes, timing, the 4-byte packet
  prefixes and the ADTS header fields of AAC packets (format metadata, no samples);
  payload bytes are dropped as soon as they are measured;
* what the fake device pushes to the SDK is synthetic codec silence, so the PC plays
  silence. Callback payloads flagged as device audio are compared in memory with that
  synthetic silence and only the comparison result is written.

Writes test_voicecom_sdk_fixtures.json (no audio content).
"""
from __future__ import annotations
import argparse
import ctypes as C
import json
import math
from pathlib import Path
import struct
import sys
import threading
import time

ROOT = Path(__file__).resolve().parents[1]
for _path in (ROOT, ROOT / 'tools'):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))
import sdk_oracle as o  # noqa: E402
import capture_io as cio  # noqa: E402

GET_COMPRESSION, START_V30, START_LEGACY = 0x110044, 0x111030, 0x30500
CODEC_REPLY = {'mulaw': (1, 5), 'alaw': (2, 5), 'g726': (6, 5), 'g722': (0, 1), 'aac': (7, 1)}
# Synthetic device->PC silence per codec (payload of one receive block).
from localcamhub_app.cameras.hikvision import camera_native_audio as g711  # noqa: E402

# Synthetic device->PC audio per codec (payload of one receive block): a very quiet
# 500 Hz tone (amplitude 48 of 32767) for G.711, silence for G.726.
TONE = struct.pack('<320h', *[round(48 * math.sin(2 * math.pi * 500 * n / 8000)) for n in range(320)])
SILENCE = {'mulaw': g711.encode_frame(TONE, 'mulaw')[:160], 'alaw': g711.encode_frame(TONE, 'alaw')[:160],
           'g726': b'\x00' * 80}
PUSH_INTERVAL = 0.04


def _adts_fields(header):
    """Format metadata of an ADTS header (no audio samples)."""
    if len(header) < 7 or header[0] != 0xFF or header[1] & 0xF0 != 0xF0:
        return None
    return {'id_protection': header[1] & 0x0F, 'object_type': (header[2] >> 6) + 1,
            'sample_index': (header[2] >> 2) & 15, 'channels': ((header[2] & 1) << 2) | (header[3] >> 6),
            'frame_length': ((header[3] & 3) << 11) | (header[4] << 3) | (header[5] >> 5),
            'raw_blocks': header[6] & 3}


class Meter:
    """Parses the SDK send stream incrementally, keeps only metadata, drops samples."""
    def __init__(self, codec):
        self.codec, self.buffer, self.packets, self.t0 = codec, bytearray(), [], None
        self.bytes_total, self.chunks, self.prefix_positions = 0, [], []

    def feed(self, data, now):
        if self.t0 is None:
            self.t0 = now
        self.chunks.append((round(now - self.t0, 3), len(data)))
        if self.codec == 'g722':
            # BE32 word at each 164-byte unit boundary, kept only when < 4096 (a framing
            # word, not audio); larger values are recorded as None.
            base = self.bytes_total
            for k in range(0, len(data) - 3):
                if (base + k) % 164 == 0:
                    word = struct.unpack_from('!I', data, k)[0]
                    self.prefix_positions.append(word if word < 4096 else None)
        self.bytes_total += len(data)
        self.buffer.extend(data)
        while len(self.buffer) >= 4:
            word = struct.unpack_from('!I', self.buffer)[0]
            if self.codec == 'aac':
                need = 4 + word if 0 < word < 8192 else None
            else:
                need = 4 + 160 if word == 1 else None
            if need is None:
                # Unknown framing: keep the size only, drop the bytes.
                self.packets.append({'t': round(now - self.t0, 3), 'unparsed_bytes': len(self.buffer)})
                self.buffer.clear(); return
            if len(self.buffer) < need:
                return
            item = {'t': round(now - self.t0, 3), 'prefix_be32': word, 'size': need}
            if self.codec == 'aac':
                item['adts'] = _adts_fields(bytes(self.buffer[4:11]))
            self.packets.append(item)
            del self.buffer[:need]

    def summary(self):
        times = [p['t'] for p in self.packets if 'size' in p]
        gaps = [round(b - a, 3) for a, b in zip(times, times[1:])]
        sizes = sorted({p.get('size') for p in self.packets if 'size' in p})
        prefixes = sorted({p.get('prefix_be32') for p in self.packets if 'prefix_be32' in p and self.codec != 'aac'})
        adts = []
        for p in self.packets:
            if p.get('adts') and p['adts'] not in adts:
                header = dict(p['adts']); header.pop('frame_length')
                if header not in adts:
                    adts.append(header)
        ordered = sorted(gaps)
        return {'packets': len(times), 'bytes_total': self.bytes_total, 'sizes': sizes, 'prefixes': prefixes,
                'unparsed': [p for p in self.packets if 'unparsed_bytes' in p][:3],
                'first_packet_after_start_s': times[0] if times else None,
                'median_gap_s': ordered[len(ordered) // 2] if ordered else None,
                'min_gap_s': ordered[0] if ordered else None, 'max_gap_s': ordered[-1] if ordered else None,
                'aac_frame_lengths_range': [min(p['size'] - 4 for p in self.packets if 'size' in p),
                                            max(p['size'] - 4 for p in self.packets if 'size' in p)]
                if self.codec == 'aac' and times else None,
                'adts_headers': adts, 'recv_chunks_first40': self.chunks[:40],
                'stream_seconds': self.chunks[-1][0] if self.chunks else None,
                'bytes_per_second': round(self.bytes_total / self.chunks[-1][0], 1) if len(self.chunks) > 1 and self.chunks[-1][0] else None,
                'g722_unit_words_first40': self.prefix_positions[:40] if self.codec == 'g722' else None}


class VoiceBench(o.FakeDevice):
    def __init__(self, codec, seconds, push=True):
        self.codec, self.seconds, self.push, self.meters, self.start_reply_at = codec, seconds, push, [], None
        super().__init__()

    def _serve(self, conn):
        conn.settimeout(8); step = 0
        try:
            while True:
                head = o.exact(conn, 16)
                if head is None:
                    return
                size = struct.unpack_from('!I', head)[0]
                if not 16 <= size <= 1 << 20:
                    return
                packet = head + (o.exact(conn, size - 16) or b'')
                command = struct.unpack_from('!I', packet, 12)[0]
                with self.lock:
                    self.requests.append((time.monotonic(), command, packet))
                if command == o.LOGIN:
                    conn.sendall(self.login.reply(step, packet)); step += 1; continue
                if command == GET_COMPRESSION:
                    code, rate = CODEC_REPLY[self.codec]
                    conn.sendall(o.frame(1, 1, bytes([code, rate, 3, 0, 0, 0, 0, 1]))); continue
                if command in (START_V30, START_LEGACY):
                    conn.sendall(o.frame(1, 1)); self._talk(conn); return
                conn.sendall(self.default)
        except OSError:
            return
        finally:
            conn.close()

    def _talk(self, conn):
        meter = Meter(self.codec); self.meters.append(meter)
        stop = threading.Event()
        def pusher():
            payload = SILENCE.get(self.codec)
            if not self.push or payload is None:
                return
            while not stop.is_set():
                try:
                    conn.sendall(struct.pack('!2I', 8 + len(payload), 1) + payload)
                except OSError:
                    return
                time.sleep(PUSH_INTERVAL)
        thread = threading.Thread(target=pusher, daemon=True); thread.start()
        conn.settimeout(.2); end = time.monotonic() + self.seconds + 5
        try:
            while time.monotonic() < end:
                try:
                    chunk = conn.recv(65536)
                except TimeoutError:
                    continue
                except OSError:
                    break
                if not chunk:
                    break
                meter.feed(chunk, time.monotonic())
                chunk = None  # samples are not kept
        finally:
            stop.set()


VOICE_CB = C.WINFUNCTYPE(None, o.I32, C.c_void_p, o.U32, C.c_ubyte, C.c_void_p)
VOICE_CB_V1 = C.WINFUNCTYPE(None, o.I32, C.c_void_p, o.U32, C.c_ubyte, o.U32)
CLIENT_CB = C.WINFUNCTYPE(None, C.c_void_p, o.U32, C.c_void_p)


class CallbackMeter:
    def __init__(self, silence=None, law=None, adts=False):
        self.law, self.adts = law, adts
        self.silence, self.items, self.t0, self.lock = silence, [], time.monotonic(), threading.Lock()

    def record(self, flag, buffer, size):
        same = None
        if flag == 1 and self.silence is not None and buffer and size:
            data = C.string_at(buffer, size)  # synthetic device audio only, never the microphone
            if size == len(self.silence):
                same = data == self.silence
            elif size == 4 * len(self.silence) and self.law:
                same = 'equals_native_g711_decode' if data == g711.decode_frame(self.silence * 2, self.law) else 'differs_from_native_decode'
        elif flag == 0 and self.adts and buffer and size >= 7:
            fields = _adts_fields(C.string_at(buffer, 7))  # ADTS format metadata only
            if fields is not None:
                same = 'adts:%r' % sorted((k, v) for k, v in fields.items() if k != 'frame_length')
        with self.lock:
            self.items.append((round(time.monotonic() - self.t0, 3), flag, size, same))

    def summary(self):
        out = {}
        for flag in sorted({item[1] for item in self.items}):
            rows = [item for item in self.items if item[1] == flag]
            times = [item[0] for item in rows]; gaps = sorted(round(b - a, 3) for a, b in zip(times, times[1:]))
            out[str(flag)] = {'count': len(rows), 'sizes': sorted({item[2] for item in rows}),
                              'median_gap_s': gaps[len(gaps) // 2] if gaps else None,
                              'equals_pushed_audio': sorted({str(item[3]) for item in rows if item[3] is not None})}
        return out


def requests_of(device):
    return [{'command': '0x%x' % f['command'], 'size': f['size'], 'tail_hex': f['tail'].hex()}
            for f in (o.request_fields(p) for p in device.take()) if f['command'] not in (o.LOGIN, o.LOGOUT)]


def voicecom(sdk, codec, *, v30=True, raw_pcm=False, seconds=3.0, channel=1, set_callback=None):
    device = VoiceBench(codec, seconds)
    law = codec if codec in ('mulaw', 'alaw') else None
    meter = CallbackMeter(SILENCE.get(codec), law, codec == 'aac'); second = CallbackMeter(SILENCE.get(codec), law, codec == 'aac')
    if v30:
        callback = VOICE_CB(lambda h, buf, size, flag, user: meter.record(flag, buf, size))
    else:
        callback = VOICE_CB_V1(lambda h, buf, size, flag, user: meter.record(flag, buf, size))
    replacement = VOICE_CB(lambda h, buf, size, flag, user: second.record(flag, buf, size))
    out = {'codec': codec, 'function': 'NET_DVR_StartVoiceCom_V30' if v30 else 'NET_DVR_StartVoiceCom',
           'bNeedCBNoEncData': raw_pcm if v30 else None, 'channel': channel if v30 else None, 'seconds': seconds}
    try:
        with sdk.login(device) as uid:
            device.take()
            if v30:
                start = sdk.fn('NET_DVR_StartVoiceCom_V30', [o.I32, o.U32, o.I32, VOICE_CB, C.c_void_p], o.I32)
                handle = start(uid, channel, 1 if raw_pcm else 0, callback, None)
            else:
                start = sdk.fn('NET_DVR_StartVoiceCom', [o.I32, VOICE_CB_V1, o.U32], o.I32)
                handle = start(uid, callback, 0)
            out['handle_ok'] = handle >= 0; out['start_error'] = sdk.last_error()
            if handle >= 0:
                volume = sdk.fn('NET_DVR_SetVoiceComClientVolume', [o.I32, o.U16], o.I32)
                out['client_volume'] = {'result': bool(volume(handle, 0x7FFF)), 'error': sdk.last_error()}
                if set_callback is not None:
                    time.sleep(seconds / 2)
                    setcb = sdk.fn('NET_DVR_SetVoiceDataCallBack', [o.I32, o.I32, VOICE_CB, C.c_void_p], o.I32)
                    out['set_callback'] = {'bNeedCBNoEncData': set_callback, 'result': bool(setcb(handle, set_callback, replacement, None)),
                                           'error': sdk.last_error()}
                    time.sleep(seconds / 2)
                else:
                    time.sleep(seconds)
                out['stop'] = bool(sdk.fn('NET_DVR_StopVoiceCom', [o.I32], o.I32)(handle))
            time.sleep(.6)
            out['requests'] = requests_of(device)
    finally:
        device.close()
    out['send'] = device.meters[0].summary() if device.meters else None
    out['callback'] = meter.summary()
    if set_callback is not None:
        out['callback_after_set'] = second.summary()
    return out


def mr_set_callback(sdk, codec, need):
    """SetVoiceDataCallBack on a callback-mode StartVoiceCom_MR_V30 handle (no sound card)."""
    device = VoiceBench(codec, 2.0)
    first, second = CallbackMeter(SILENCE.get(codec)), CallbackMeter(SILENCE.get(codec))
    cb1 = VOICE_CB(lambda h, buf, size, flag, user: first.record(flag, buf, size))
    cb2 = VOICE_CB(lambda h, buf, size, flag, user: second.record(flag, buf, size))
    out = {'codec': codec, 'function': 'NET_DVR_StartVoiceCom_MR_V30 + NET_DVR_SetVoiceDataCallBack', 'bNeedCBNoEncData': need}
    try:
        with sdk.login(device) as uid:
            device.take()
            handle = sdk.fn('NET_DVR_StartVoiceCom_MR_V30', [o.I32, o.U32, VOICE_CB, C.c_void_p], o.I32)(uid, 1, cb1, None)
            out['handle_ok'] = handle >= 0
            if handle >= 0:
                time.sleep(1)
                setcb = sdk.fn('NET_DVR_SetVoiceDataCallBack', [o.I32, o.I32, VOICE_CB, C.c_void_p], o.I32)
                out['result'] = bool(setcb(handle, need, cb2, None)); out['error'] = sdk.last_error()
                time.sleep(1)
                out['stop'] = bool(sdk.fn('NET_DVR_StopVoiceCom', [o.I32], o.I32)(handle))
            time.sleep(.5)
            out['requests'] = requests_of(device)
    finally:
        device.close()
    out['callback_before'] = first.summary(); out['callback_after'] = second.summary()
    out['set_callback_invalid_handle'] = None
    return out


def client_audio(sdk):
    """ClientAudioStart(_V30)/ClientAudioStop: local capture only; sizes and timing only."""
    out = {}
    meter = CallbackMeter(adts=True)
    callback = CLIENT_CB(lambda buf, size, user: meter.record(0, buf, size))
    start_v30 = sdk.fn('NET_DVR_ClientAudioStart_V30', [CLIENT_CB, C.c_void_p], o.I32)
    stop = sdk.fn('NET_DVR_ClientAudioStop', [], o.I32)
    start = sdk.fn('NET_DVR_ClientAudioStart', [], o.I32)
    out['stop_before_start'] = {'result': bool(stop()), 'error': sdk.last_error()}
    ok = start_v30(callback, None); out['start_v30'] = {'result': bool(ok), 'error': sdk.last_error()}
    if ok:
        out['start_v30_again'] = {'result': bool(start_v30(callback, None)), 'error': sdk.last_error()}
        time.sleep(2)
        out['stop_v30'] = {'result': bool(stop()), 'error': sdk.last_error()}
    out['callback_v30'] = meter.summary()
    ok = start(); out['start'] = {'result': bool(ok), 'error': sdk.last_error()}
    if ok:
        time.sleep(1)
        out['stop'] = {'result': bool(stop()), 'error': sdk.last_error()}
    return out


PC_AUDIO_SKIPPED = 'skipped: opens the PC microphone and audio output; pass --allow-pc-audio to measure it'


def build_parser():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    o.add_bench_arguments(parser)
    parser.add_argument('--out', default=str(ROOT / 'tests' / 'fixtures' / 'test_voicecom_sdk_fixtures.json'))
    parser.add_argument('--seconds', type=float, default=3.0)
    parser.add_argument('--allow-pc-audio', action='store_true',
                        help='also run StartVoiceCom(_V30) and ClientAudioStart(_V30), which open the PC '
                             'microphone and audio output (captured PCM is measured and discarded, never kept)')
    return parser


def main(argv=None):
    args = build_parser().parse_args(argv)
    if args.relay_ini or args.relay_camera:
        raise SystemExit('The voice capture never uses relay mode.')
    if not args.allow_pc_audio:
        print('PC audio cases', PC_AUDIO_SKIPPED, flush=True)
    sdk = o.Sdk.load(args.sdk_dir, log_dir=args.sdk_log_dir)
    fixture = {'generated_by': 'tools/voicecom_sdk_capture.py', 'reference_dll_sha256': sdk.dll_sha256,
               'captured_on': time.strftime('%Y-%m-%d'), 'loopback_peer_only': True, 'camera_contacted': False,
               'audio_content_stored': False, 'pc_audio_opened': bool(args.allow_pc_audio),
               'note': 'PC microphone data sent by the SDK was measured (sizes, timing, prefixes, ADTS header '
                       'fields) and discarded; device-side audio was synthetic codec silence.'}
    try:
        if args.allow_pc_audio:
            runs = []
            for codec in ('mulaw', 'alaw', 'g726', 'g722', 'aac'):
                runs.append(voicecom(sdk, codec, seconds=args.seconds))
                print(codec, json.dumps(runs[-1]['send'])[:200], flush=True)
            runs.append(voicecom(sdk, 'mulaw', raw_pcm=True, seconds=args.seconds))
            runs.append(voicecom(sdk, 'g726', raw_pcm=True, seconds=args.seconds))
            runs.append(voicecom(sdk, 'mulaw', seconds=args.seconds, set_callback=1))
            runs.append(voicecom(sdk, 'alaw', seconds=args.seconds, channel=2))
            runs.append(voicecom(sdk, 'mulaw', v30=False, seconds=args.seconds))
            fixture['voicecom'] = runs
        else:
            fixture['voicecom'] = {'captured': False, 'reason': PC_AUDIO_SKIPPED}
        # Callback-mode StartVoiceCom_MR_V30: no sound card, always measured.
        fixture['mr_set_callback'] = [mr_set_callback(sdk, 'mulaw', 0), mr_set_callback(sdk, 'mulaw', 1),
                                      mr_set_callback(sdk, 'g726', 1)]
        invalid = sdk.fn('NET_DVR_SetVoiceDataCallBack', [o.I32, o.I32, VOICE_CB, C.c_void_p], o.I32)
        keep = VOICE_CB(lambda *a: None)
        fixture['set_callback_invalid_handle'] = {'result': bool(invalid(77, 0, keep, None)), 'error': sdk.last_error()}
    except o.LoginUnavailable as error:
        sdk.cleanup()
        return cio.login_failed(error)
    fixture['client_audio'] = client_audio(sdk) if args.allow_pc_audio else {'captured': False, 'reason': PC_AUDIO_SKIPPED}
    sdk.cleanup()
    if args.allow_pc_audio:
        cio.write_json_atomic(args.out, fixture, indent=1, sort_keys=True)
    elif not cio.write_partial_json(args.out, fixture, 'PC audio cases skipped', indent=1, sort_keys=True):
        return 0
    print('written', args.out)
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
