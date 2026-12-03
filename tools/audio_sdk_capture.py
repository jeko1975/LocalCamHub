# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Capture audio-family fixtures from the original HCNetSDK (codecs + voice talk wire).

NOT part of the runtime package. Codec functions are pure local DLL functions and
are called directly through ctypes; voice talk runs only against the loopback
FakeDevice of tools/sdk_oracle.py (127.0.0.1). No camera is contacted, no audio
device is opened (only the callback-mode StartVoiceCom_MR* functions are used,
never StartVoiceCom/_V30 or ClientAudioStart, which open the PC sound card).

    python tools/audio_sdk_capture.py --sdk-dir <SDK folder outside the repo>

Writes test_audio_codec_sdk_fixtures.json (synthetic inputs only, atomically, only after
a complete capture). If the bench login is refused nothing is written and the exit code
is 2; with --skip-voice the partial result is written only to a file that does not exist.
"""
from __future__ import annotations
import argparse
import ctypes as C
import json
from pathlib import Path
import struct
import sys
import time

ROOT = Path(__file__).resolve().parents[1]
for path in (ROOT, ROOT / 'tests', ROOT / 'tools'):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))
import sdk_oracle as o  # noqa: E402
import audio_codec_test_support as vectors  # noqa: E402
import capture_io as cio  # noqa: E402

GUARD = 16384


class EncInfo(C.Structure):
    _fields_ = [('in_frame_size', C.c_uint32), ('reserved', C.c_int * 16)]


class EncParam(C.Structure):
    _fields_ = [('in_buf', C.c_void_p), ('out_buf', C.c_void_p), ('out_frame_size', C.c_uint32),
                ('g726enc_reset', C.c_int), ('g711_type', C.c_int), ('enc_mode', C.c_int),
                ('reserved', C.c_int * 16)]


class DecInfo(C.Structure):
    _fields_ = [('nchans', C.c_int), ('sample_rate', C.c_int), ('aacdec_profile', C.c_int),
                ('reserved', C.c_int * 16)]


class DecParam(C.Structure):
    _fields_ = [('in_buf', C.c_void_p), ('out_buf', C.c_void_p), ('in_data_size', C.c_uint32),
                ('proc_data_size', C.c_uint32), ('out_frame_size', C.c_uint32), ('dec_info', DecInfo),
                ('g726dec_reset', C.c_int), ('g711_type', C.c_int), ('reserved', C.c_int * 16)]


def _buffer(data=b'', fill=0):
    buf = (C.c_ubyte * GUARD)(*([fill] * GUARD))
    buf[:len(data)] = list(data)
    return buf


def _written(buf, fill):
    raw = bytes(buf)
    end = len(raw)
    while end and raw[end - 1] == fill:
        end -= 1
    return end


class Codecs:
    def __init__(self, sdk):
        self.sdk = sdk
        f = sdk.fn
        self.g711_enc_init = f('NET_DVR_InitG711Encoder', [C.POINTER(EncInfo)], C.c_void_p)
        self.g711_enc = f('NET_DVR_EncodeG711Frame', [C.c_void_p, C.POINTER(EncParam)], C.c_int)
        self.g711_enc_rel = f('NET_DVR_ReleaseG711Encoder', [C.c_void_p], C.c_int)
        self.g711_dec_init = f('NET_DVR_InitG711Decoder', [], C.c_void_p)
        self.g711_dec = f('NET_DVR_DecodeG711Frame', [C.c_void_p, C.POINTER(DecParam)], C.c_int)
        self.g711_dec_rel = f('NET_DVR_ReleaseG711Decoder', [C.c_void_p], C.c_int)
        self.g722_enc_init = f('NET_DVR_InitG722Encoder', [C.POINTER(EncInfo)], C.c_void_p)
        self.g722_enc = f('NET_DVR_EncodeG722Frame', [C.c_void_p, C.POINTER(EncParam)], C.c_int)
        self.g722_enc_rel = f('NET_DVR_ReleaseG722Encoder', [C.c_void_p], None)
        self.g722_dec_init = f('NET_DVR_InitG722Decoder', [], C.c_void_p)
        self.g722_dec = f('NET_DVR_DecodeG722Frame', [C.c_void_p, C.POINTER(DecParam)], C.c_int)
        self.g722_dec_rel = f('NET_DVR_ReleaseG722Decoder', [C.c_void_p], None)
        self.g726_enc_init = f('NET_DVR_InitG726Encoder', [C.POINTER(C.c_void_p)], C.c_void_p)
        self.g726_enc = f('NET_DVR_EncodeG726Frame', [C.c_void_p, C.c_void_p, C.c_void_p, C.c_ubyte], C.c_int)
        self.g726_enc_rel = f('NET_DVR_ReleaseG726Encoder', [C.c_void_p], None)
        self.g726_dec_init = f('NET_DVR_InitG726Decoder', [C.POINTER(C.c_void_p)], C.c_void_p)
        self.g726_dec = f('NET_DVR_DecodeG726Frame', [C.c_void_p, C.c_void_p, C.c_void_p, C.c_ubyte], C.c_int)
        self.g726_dec_rel = f('NET_DVR_ReleaseG726Decoder', [C.c_void_p], None)

    # G.711 ---------------------------------------------------------------
    def g711(self):
        info = EncInfo(); info.in_frame_size = 0xDEADBEEF
        handle = self.g711_enc_init(C.byref(info))
        frame = info.in_frame_size
        result = {'encoder_in_frame_size': frame, 'encoder_handle_null': not handle,
                  'init_error': self.sdk.last_error(), 'laws': {}}
        all_pcm = struct.pack('<65536h', *range(-32768, 32768))
        for law, kind in (('mulaw', 0), ('alaw', 1)):
            encoded = bytearray(); sizes = set()
            for offset in range(0, len(all_pcm), frame):
                chunk = all_pcm[offset:offset + frame].ljust(frame, b'\0')
                inb, out = _buffer(chunk), _buffer()
                param = EncParam(); param.in_buf = C.addressof(inb); param.out_buf = C.addressof(out); param.g711_type = kind
                if not self.g711_enc(handle, C.byref(param)):
                    raise SystemExit('G.711 encode failed (%d)' % self.sdk.last_error())
                sizes.add(param.out_frame_size)
                encoded += bytes(out)[:param.out_frame_size]
            encoded = bytes(encoded[:65536])
            dhandle = self.g711_dec_init()
            codes = bytes(range(256)) * 2
            inb, out = _buffer(codes[:frame // 2]), _buffer()
            dparam = DecParam(); dparam.in_buf = C.addressof(inb); dparam.out_buf = C.addressof(out)
            dparam.in_data_size = frame // 2; dparam.g711_type = kind
            ok = self.g711_dec(dhandle, C.byref(dparam))
            decoded = bytes(out)[:dparam.out_frame_size]
            self.g711_dec_rel(dhandle)
            result['laws'][law] = {'encode_out_frame_sizes': sorted(sizes), 'encode_sha256': vectors.sha256(encoded),
                                   'decode_ok': bool(ok), 'decode_in_data_size': frame // 2,
                                   'decode_proc_data_size': dparam.proc_data_size,
                                   'decode_out_frame_size': dparam.out_frame_size,
                                   'decode_first_256_sha256': vectors.sha256(decoded[:512])}
        self.g711_enc_rel(handle)
        return result

    # G.726 ---------------------------------------------------------------
    def g726_overread(self):
        """Number of samples the SDK encoder converts per call (sentinel count in its handle)."""
        module = C.c_void_p(); handle = self.g726_enc_init(C.byref(module))
        C.memset(handle, 0, 4096)
        inb, out = _buffer(b'', 0x7F), _buffer()
        self.g726_enc(handle, inb, out, 1)
        memory = bytes((C.c_ubyte * 4096).from_address(handle))
        count = next((i for i, value in enumerate(memory) if value == 0), 4096)
        self.g726_enc_rel(handle)
        return count

    def g726(self):
        overread = self.g726_overread()
        result = {'pcm_frame_bytes': 640, 'encoded_frame_bytes': 80, 'overread_samples_this_process': overread,
                  'input_tail': 'zero bytes after each 640-byte frame', 'encoder': [], 'decoder': []}
        for case in vectors.G726_ENCODER_CASES:
            module = C.c_void_p(); handle = self.g726_enc_init(C.byref(module))
            pcm = vectors.pcm(case['spec'], case['frames'] * 320)
            frames = []
            for index in range(case['frames']):
                inb, out = _buffer(pcm[index * 640:(index + 1) * 640]), _buffer()
                if not self.g726_enc(handle, inb, out, 1 if index in case['resets'] else 0):
                    raise SystemExit('G.726 encode failed (%d)' % self.sdk.last_error())
                frames.append(bytes(out)[:80])
            self.g726_enc_rel(handle)
            result['encoder'].append({'name': case['name'], 'first_frame_hex': frames[0].hex(),
                                      'frames_sha256': vectors.sha256(b''.join(frames)),
                                      'frame_sha256': [vectors.sha256(item) for item in frames]})
        for case in vectors.G726_DECODER_CASES:
            module = C.c_void_p(); handle = self.g726_dec_init(C.byref(module))
            data = vectors.decoder_input(case, 80)
            frames = []
            for index in range(case['frames']):
                inb, out = _buffer(data[index * 80:(index + 1) * 80]), _buffer(fill=0xAA)
                if not self.g726_dec(handle, inb, out, 1 if index in case['resets'] else 0):
                    raise SystemExit('G.726 decode failed (%d)' % self.sdk.last_error())
                frames.append(bytes(out)[:640])
            self.g726_dec_rel(handle)
            result['decoder'].append({'name': case['name'], 'first_frame_head_hex': frames[0][:32].hex(),
                                      'frames_sha256': vectors.sha256(b''.join(frames))})
        return result

    # G.722 (SDK naming) ----------------------------------------------------
    def g722(self):
        info = EncInfo(); handle = self.g722_enc_init(C.byref(info))
        result = {'encoder_in_frame_size': info.in_frame_size, 'sample_rate_hz': 16000, 'encoder': [], 'decoder': []}
        self.g722_enc_rel(handle)
        for case in vectors.G722_ENCODER_CASES:
            info = EncInfo(); handle = self.g722_enc_init(C.byref(info)); frame = info.in_frame_size
            pcm = vectors.pcm(case['spec'], case['frames'] * frame // 2)
            frames, sizes = [], set()
            for index in range(case['frames']):
                inb, out = _buffer(pcm[index * frame:(index + 1) * frame]), _buffer(fill=0xAA)
                param = EncParam(); param.in_buf = C.addressof(inb); param.out_buf = C.addressof(out)
                if not self.g722_enc(handle, C.byref(param)):
                    raise SystemExit('G.722 encode failed (%d)' % self.sdk.last_error())
                sizes.add(param.out_frame_size)
                frames.append(bytes(out)[:param.out_frame_size])
            self.g722_enc_rel(handle)
            encoded = b''.join(frames)
            dhandle = self.g722_dec_init(); decoded = []; dsizes = set()
            for item in frames:
                inb, out = _buffer(item), _buffer(fill=0xAA)
                param = DecParam(); param.in_buf = C.addressof(inb); param.out_buf = C.addressof(out); param.in_data_size = len(item)
                if not self.g722_dec(dhandle, C.byref(param)):
                    raise SystemExit('G.722 decode failed (%d)' % self.sdk.last_error())
                dsizes.add((param.proc_data_size, param.out_frame_size))
                decoded.append(bytes(out)[:param.out_frame_size])
            self.g722_dec_rel(dhandle)
            result['encoder'].append({'name': case['name'], 'out_frame_sizes': sorted(sizes),
                                      'first_frame_hex': frames[0].hex(), 'frames_sha256': vectors.sha256(encoded)})
            result['decoder'].append({'name': case['name'], 'proc_and_out_sizes': sorted(dsizes),
                                      'frames_sha256': vectors.sha256(b''.join(decoded))})
        dhandle = self.g722_dec_init()
        inb, out = _buffer(bytes(40)), _buffer()
        param = DecParam(); param.in_buf = C.addressof(inb); param.out_buf = C.addressof(out); param.in_data_size = 40
        result['decode_short_input'] = {'in_data_size': 40, 'ok': bool(self.g722_dec(dhandle, C.byref(param))),
                                        'error': self.sdk.last_error()}
        self.g722_dec_rel(dhandle)
        return result


# Voice talk ------------------------------------------------------------------
CODEC_REPLY = {'mulaw': (1, 5), 'alaw': (2, 5), 'g726': (6, 5), 'g722': (0, 1), 'aac': (7, 1)}
VOICE_COMMANDS = (0x111030, 0x30500)


def _block(size, seed):
    return struct.pack('!2I', 8 + size, 1) + vectors.code_bytes(seed, size)


class VoiceDevice(o.FakeDevice):
    """Loopback fake: answers GET 0x110044 with a chosen codec, ACKs the voice start,
    pushes receive blocks and records the raw send stream until the SDK closes."""
    def __init__(self, codec, pushes):
        self.codec, self.pushes, self.streams = codec, pushes, []
        super().__init__()

    def _serve(self, conn):
        conn.settimeout(6)
        step = 0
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
                if command == 0x110044:
                    code, rate = CODEC_REPLY[self.codec]
                    conn.sendall(o.frame(1, 1, bytes([code, rate, 3, 0, 0, 0, 0, 1]))); continue
                if command in VOICE_COMMANDS:
                    conn.sendall(o.frame(1, 1))
                    time.sleep(.3)
                    for chunk in self.pushes:
                        conn.sendall(chunk); time.sleep(.05)
                    data = bytearray()
                    try:
                        while True:
                            chunk = conn.recv(65536)
                            if not chunk:
                                break
                            data.extend(chunk)
                    except OSError:
                        pass
                    self.streams.append(bytes(data))
                    return
                conn.sendall(self.default)
        except OSError:
            return
        finally:
            conn.close()


def voice_scenario(sdk, name, codec, sends, pushes, *, channel=1, legacy=False):
    device = VoiceDevice(codec, pushes)
    got = []
    callback_type = C.WINFUNCTYPE(None, C.c_int32, C.c_void_p, C.c_uint32, C.c_ubyte, C.c_void_p)
    legacy_type = C.WINFUNCTYPE(None, C.c_int32, C.c_void_p, C.c_uint32, C.c_ubyte, C.c_uint32)
    def receive(handle, buffer, size, flag, user):
        got.append((flag, C.string_at(buffer, size) if buffer and size else b''))
    callback = (legacy_type if legacy else callback_type)(receive)
    keep = []
    out = {'name': name, 'codec': codec, 'function': 'NET_DVR_StartVoiceCom_MR' if legacy else 'NET_DVR_StartVoiceCom_MR_V30',
           'voice_channel': None if legacy else channel}
    try:
        with sdk.login(device) as uid:
            device.take()
            if legacy:
                start = sdk.fn('NET_DVR_StartVoiceCom_MR', [o.I32, legacy_type, o.U32], o.I32)
                handle = start(uid, callback, 0)
            else:
                start = sdk.fn('NET_DVR_StartVoiceCom_MR_V30', [o.I32, o.U32, callback_type, C.c_void_p], o.I32)
                handle = start(uid, channel, callback, None)
            out['start_handle_ok'] = handle >= 0
            out['start_error'] = sdk.last_error()
            requests = []
            for packet in device.take():
                fields = o.request_fields(packet)
                requests.append({'command': '0x%x' % fields['command'], 'size': fields['size'], 'tail_hex': fields['tail'].hex()})
            out['requests'] = requests
            if handle >= 0:
                send = sdk.fn('NET_DVR_VoiceComSendData', [o.I32, C.c_void_p, o.U32], o.I32)
                volume = sdk.fn('NET_DVR_SetVoiceComClientVolume', [o.I32, o.U16], o.I32)
                stop = sdk.fn('NET_DVR_StopVoiceCom', [o.I32], o.I32)
                time.sleep(.8)
                results = []
                for index, size in enumerate(sends):
                    payload = vectors.code_bytes(1000 + index, size)
                    keep.append(C.create_string_buffer(payload, size))
                    time.sleep(.2)
                    results.append(bool(send(handle, keep[-1], size)))
                out['send_sizes'] = list(sends); out['send_results'] = results
                out['client_volume_result'] = bool(volume(handle, 0x7FFF)); out['client_volume_error'] = sdk.last_error()
                time.sleep(.5)
                out['stop_result'] = bool(stop(handle))
            time.sleep(1)
    finally:
        device.close()
    stream = device.streams[0] if device.streams else b''
    out['send_stream_hex'] = stream.hex()
    out['send_payload_seeds'] = [1000 + index for index in range(len(sends))]
    out['pushed_blocks_hex'] = [chunk.hex() for chunk in pushes]
    out['callbacks'] = [{'flag': flag, 'size': len(data), 'hex': data.hex()} for flag, data in got]
    return out


def voice(sdk):
    scenarios = [
        ('mulaw_160', 'mulaw', [160, 160, 160], [_block(160, 1), _block(160, 2)], {}),
        ('alaw_160_channel2', 'alaw', [160, 160], [_block(160, 3)], {'channel': 2}),
        ('g726_160', 'g726', [160, 160], [_block(160, 4), _block(80, 5)], {}),
        ('g722_80', 'g722', [80, 80, 80], [_block(80, 6)], {}),
        ('aac_lengths', 'aac', [80, 160, 40], [_block(200, 7)], {}),
        ('mulaw_receive_odd', 'mulaw', [], [_block(100, 8), struct.pack('!2I', 168, 2) + vectors.code_bytes(9, 160)], {}),
        ('legacy_mr_mulaw', 'mulaw', [160, 160], [_block(160, 10)], {'legacy': True}),
    ]
    return [voice_scenario(sdk, name, codec, sends, pushes, **options) for name, codec, sends, pushes, options in scenarios]


def compression(sdk):
    """GetCurrentAudioCompress (V1) and _V50 request tails on the loopback fake."""
    reply = bytes([6, 5, 3, 0, 0, 0, 0, 1])
    device = o.FakeDevice({0x110044: lambda packet, dev: o.frame(1, 1, reply)})
    out = {}
    try:
        with sdk.login(device) as uid:
            device.take()
            result = (C.c_ubyte * 8)()
            ok = sdk.fn('NET_DVR_GetCurrentAudioCompress', [o.I32, C.c_void_p], o.I32)(uid, result)
            out['v1'] = {'ok': bool(ok), 'returned_hex': bytes(result).hex(),
                         'requests': [{'command': '0x%x' % o.request_fields(p)['command'], 'tail_hex': o.request_fields(p)['tail'].hex()} for p in device.take()]}
            channel = (C.c_ubyte * 64)(); struct.pack_into('<I', channel, 0, 2)
            result = (C.c_ubyte * 64)(*([0xAA] * 64))
            ok = sdk.fn('NET_DVR_GetCurrentAudioCompress_V50', [o.I32, C.c_void_p, C.c_void_p], o.I32)(uid, channel, result)
            out['v50_channel_struct_first_dword_2'] = {
                'ok': bool(ok), 'error': sdk.last_error(), 'returned_hex': bytes(result)[:16].hex(),
                'requests': [{'command': '0x%x' % o.request_fields(p)['command'], 'tail_hex': o.request_fields(p)['tail'].hex()} for p in device.take()]}
    finally:
        device.close()
    return out


def audio_files(sdk):
    """AudioCtrl and upload/download start requests on the loopback fake (ACK replies).
    The synthetic WAV files live in a temporary folder outside the repository."""
    import os
    import tempfile
    import wave
    out = {'audio_ctrl': [], 'upload': [], 'download': []}
    scratch = tempfile.TemporaryDirectory(prefix='lch-audio-', ignore_cleanup_errors=True)
    folder = scratch.name
    device = o.FakeDevice()
    def tails():
        return [{'command': '0x%x' % o.request_fields(p)['command'], 'size': o.request_fields(p)['size'],
                 'tail_hex': o.request_fields(p)['tail'].hex()} for p in device.take()]
    try:
        with sdk.login(device) as uid:
            device.take()
            control = sdk.fn('NET_DVR_AudioCtrl', [o.I32, o.U32, o.U32], o.I32)
            for number, parameter in ((1, 1), (6, 2), (10, 1)):
                ok = control(uid, number, parameter)
                out['audio_ctrl'].append({'audio_num': number, 'ctrl_param': parameter, 'ok': bool(ok), 'requests': tails()})
            upload = sdk.fn('NET_DVR_StartUploadAudio', [o.I32, o.U32, o.U32, C.c_char_p], o.I32)
            download = sdk.fn('NET_DVR_StartDownloadAudio', [o.I32, o.U32, C.c_char_p], o.I32)
            stop = sdk.fn('NET_DVR_StopAudioOperate', [o.I32], o.I32)
            progress = sdk.fn('NET_DVR_GetAudioProgress', [o.I32], o.I32)
            for index, (number, channels, width, rate, frames) in enumerate(((6, 1, 2, 8000, 1024), (3, 2, 1, 16000, 384), (1, 1, 2, 44100, 128))):
                path = os.path.join(folder, 'synthetic%d.wav' % index)
                with wave.open(path, 'wb') as handle:
                    handle.setnchannels(channels); handle.setsampwidth(width); handle.setframerate(rate)
                    handle.writeframes(vectors.code_bytes(50 + index, frames * channels * width))
                wav = Path(path).read_bytes()
                handle_id = upload(uid, number, 0, path.encode('mbcs'))
                time.sleep(1)
                entry = {'audio_num': number, 'audio_type': 0, 'wav_hex': wav.hex(), 'handle_ok': handle_id >= 0}
                if handle_id >= 0:
                    entry['progress'] = progress(handle_id); entry['stop'] = bool(stop(handle_id))
                entry['requests'] = tails()
                out['upload'].append(entry)
            for number in (1, 6):
                handle_id = download(uid, number, os.path.join(folder, 'download%d.wav' % number).encode('mbcs'))
                time.sleep(1)
                entry = {'audio_num': number, 'handle_ok': handle_id >= 0}
                if handle_id >= 0:
                    entry['progress'] = progress(handle_id); entry['stop'] = bool(stop(handle_id))
                entry['requests'] = tails()
                out['download'].append(entry)
    finally:
        device.close(); scratch.cleanup()
    return out


def build_parser():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    o.add_bench_arguments(parser)
    parser.add_argument('--out', default=str(ROOT / 'tests' / 'fixtures' / 'test_audio_codec_sdk_fixtures.json'))
    parser.add_argument('--skip-voice', action='store_true')
    return parser


def main(argv=None):
    args = build_parser().parse_args(argv)
    if args.relay_ini or args.relay_camera:
        raise SystemExit('The audio capture never uses relay mode.')
    sdk = o.Sdk.load(args.sdk_dir, log_dir=args.sdk_log_dir)
    codecs = Codecs(sdk)
    fixture = {'generated_by': 'tools/audio_sdk_capture.py', 'reference_dll_sha256': sdk.dll_sha256,
               'captured_on': time.strftime('%Y-%m-%d'), 'synthetic_inputs_only': True, 'camera_contacted': False,
               'g711': codecs.g711(), 'g726': codecs.g726(), 'g722': codecs.g722()}
    if args.skip_voice:
        fixture['voice'] = {'captured': False, 'reason': 'skipped'}
    else:
        try:
            fixture['voice'] = {'captured': True, 'scenarios': voice(sdk), 'compression': compression(sdk),
                                'audio_files': audio_files(sdk)}
        except o.LoginUnavailable as error:
            sdk.cleanup()
            return cio.login_failed(error)
    sdk.cleanup()
    if args.skip_voice:
        if not cio.write_partial_json(args.out, fixture, 'voice skipped', indent=1, sort_keys=True):
            return 0
    else:
        cio.write_json_atomic(args.out, fixture, indent=1, sort_keys=True)
    print('written', args.out, 'voice captured:', fixture['voice']['captured'])
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
